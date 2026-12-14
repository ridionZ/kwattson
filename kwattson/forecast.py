"""Explainable 48-hour forecast of household load, EV charging and solar.

Every forecast is stored (forecasts + forecast_points) before the optimiser
uses it, together with the fitted model parameters, so its accuracy can be
scored later against what actually happened (see evaluate()).

Load model  (version LOAD_VERSION)
    house(slot) = profile[daytype, half-hour] + b_cool*(CDD - CDD_ref) + b_heat*(HDD - HDD_ref)
                   + recent bias, faded over the next few hours
    - profile: recency-weighted, winsorised mean of observed house load (EV
      removed) for the same weekday, falling back to weekday/weekend, then any day.
    - CDD/HDD: degrees above cooling base / below heating base at that hour.
      Daytime (08:00–22:00) uses its own cooling coefficient so nights when the
      air-conditioner is off do not dilute a hot afternoon. Coefficients are
      least-squares fits on residuals, clipped to [0, 1.5] kW/°C.
    - The next few hours also add an exponentially faded bias from recent
      actual-minus-forecast errors, so a run of under-forecasts lifts the
      plan before the historical profile catches up.
    - p10/p90: empirical residual quantiles of matching slots.
    - Holidays replace the profile with a base load (or scale it).

Solar model (version SOLAR_VERSION), per system
    pv(hour) = ratio[local hour] * forecast shortwave radiation (W/m²), capped at
    the system's DC PV limit. ratio is the median observed PV/radiation over the
    last 45 days for that hour, excluding hours where output may have been
    limited by the inverter or site export cap. It implicitly learns orientation,
    shading and losses. Without history a declared default ratio is used.

Never trains on excluded periods, holidays or forecast values.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta
from statistics import median

import numpy as np

from .config import Settings, stamp, utcnow
from .ev_charging import charge_rate, planned_window, session_estimate, session_soc
from .weather import freshness_hours
from .db import Database, decode, encode
from .ingest import select_intervals, solar_limited

LOAD_VERSION = 'profile-temperature-v12'
SOLAR_VERSION = 'hourly-ratio-v5'
VERSION = f'{LOAD_VERSION}+{SOLAR_VERSION}+ev-session-v7'
WEATHER_PREFERRED_HOURS = 6
WEATHER_MAX_HOURS = 24
COLD_START_SHAPE = [.45, .35, .3, .3, .3, .35, .75, 1.15, .85, .65, .55, .6, .65, .65, .65, .7, .9, 1.25, 1.6, 1.5, 1.1, .85, .65, .5]


def _in(periods, at: str) -> bool:
    return any(p['start'] <= at < p['end'] for p in periods)


def _weather(db: Database, start: datetime, end: datetime) -> dict[str, dict]:
    rows = db.rows('SELECT * FROM weather_hours WHERE ts>=? AND ts<=?', (stamp(start - timedelta(hours=1)), stamp(end + timedelta(hours=1))))
    return {r['ts']: r for r in rows}


def _hour_key(at: datetime) -> str:
    """Open-Meteo values are averages over the hour *ending* at the timestamp."""
    ceiling = at.replace(minute=0, second=0, microsecond=0)
    if at > ceiling:
        ceiling += timedelta(hours=1)
    return stamp(ceiling)


def _degree(temp, settings: Settings):
    if temp is None:
        return None, None
    return max(0.0, temp - settings.forecast.cooling_base_c), max(0.0, settings.forecast.heating_base_c - temp)


# --------------------------------------------------------------------------- load
def fit_load(db: Database, settings: Settings, now: datetime) -> dict:
    zone = settings.zone
    start = now - timedelta(days=settings.forecast.history_days)
    rows = select_intervals(db, stamp(start), stamp(now))
    excluded = db.rows('SELECT start, end FROM exclusions') + db.rows('SELECT start, end FROM holidays')
    weather = _weather(db, start, now)
    samples = []
    for r in rows:
        if r['coverage_s'] < 1350 or _in(excluded, r['ts']):
            continue
        at = datetime.fromisoformat(r['ts'])
        hours = r['coverage_s'] / 3600
        house_kw = max(0.0, r['load_kwh'] - r['ev_kwh']) / hours
        local = at.astimezone(zone)
        w = weather.get(_hour_key(at + timedelta(minutes=15)))
        cdd, hdd = _degree(w['temperature'] if w else None, settings)
        age = (now - at).total_seconds() / 86400
        samples.append(dict(weekday=local.weekday(), slot=local.hour * 2 + local.minute // 30, kw=house_kw,
                            weight=0.5 ** (age / settings.forecast.half_life_days), cdd=cdd, hdd=hdd))

    def profile_for(items):
        values = np.array([s['kw'] for s in items])
        weights = np.array([s['weight'] for s in items])
        low, high = np.quantile(values, [0.1, 0.9]) if len(values) >= 5 else (values.min(), values.max())
        return float(np.average(np.clip(values, low, high), weights=weights))

    groups = {'weekday': defaultdict(list), 'daytype': defaultdict(list), 'any': defaultdict(list)}
    for s in samples:
        groups['weekday'][(s['weekday'], s['slot'])].append(s)
        groups['daytype'][(s['weekday'] >= 5, s['slot'])].append(s)
        groups['any'][s['slot']].append(s)
    profiles = {name: {k: profile_for(v) for k, v in g.items()} for name, g in groups.items()}
    counts = {name: {k: len(v) for k, v in g.items()} for name, g in groups.items()}

    # Temperature response on residuals from the same-daytype profile.
    residual, cool, heat = [], [], []
    day_residual, day_cool = [], []
    for s in samples:
        if s['cdd'] is None:
            continue
        gap = s['kw'] - profiles['daytype'][(s['weekday'] >= 5, s['slot'])]
        residual.append(gap)
        cool.append(s['cdd'])
        heat.append(s['hdd'])
        if 8 <= s['slot'] // 2 < 22:
            day_residual.append(gap)
            day_cool.append(s['cdd'])

    def slopes(errors, minimum, **features):
        # Keep the names attached when only heating or cooling has enough data.
        if len(errors) < minimum or not features:
            return {}
        x = np.column_stack(list(features.values()))
        y = np.asarray(errors)
        coef, *_ = np.linalg.lstsq(x - x.mean(axis=0), y - y.mean(), rcond=None)
        return dict(zip(features, np.clip(coef, 0, 1.5).tolist()))

    hot = sum(c > 2 for c in cool)
    cold = sum(h > 2 for h in heat)
    day_hot = sum(c > 2 for c in day_cool)
    features = {}
    if hot >= 40:
        features['cool'] = cool
    if cold >= 40:
        features['heat'] = heat
    fitted = slopes(residual, 14 * 48, **features)
    b_cool = fitted.get('cool', 0.)
    b_heat = fitted.get('heat', 0.)
    b_cool_day = slopes(day_residual, 200, cool=day_cool).get('cool', 0.) if day_hot >= 30 else 0.
    ref_cool = float(np.mean(cool)) if cool else 0.0
    ref_heat = float(np.mean(heat)) if heat else 0.0
    ref_cool_day = float(np.mean(day_cool)) if day_cool else ref_cool

    # Residual spread per slot (for p10/p90 bands).
    spread = defaultdict(list)
    for s in samples:
        spread[s['slot']].append(s['kw'] - profiles['daytype'][(s['weekday'] >= 5, s['slot'])])
    bands = {slot: (float(np.quantile(v, 0.1)), float(np.quantile(v, 0.9))) for slot, v in spread.items() if len(v) >= 6}

    daily = [decode(r['data']).get('house_kwh') for r in db.rows("SELECT data FROM daily_history WHERE quality='observed'")]
    daily = [d for d in daily if d]
    params = dict(version=LOAD_VERSION, samples=len(samples), days=len(samples) / 48, b_cool=b_cool, b_heat=b_heat,
                  b_cool_day=b_cool_day, ref_cdd=ref_cool, ref_cdd_day=ref_cool_day, ref_hdd=ref_heat,
                  hot_samples=hot, cold_samples=cold, day_hot_samples=day_hot,
                  cold_start_daily_kwh=float(median(daily)) if daily else None,
                  profiles={name: {str(k): v for k, v in p.items()} for name, p in profiles.items()},
                  counts={name: {str(k): v for k, v in c.items()} for name, c in counts.items()},
                  bands={str(k): v for k, v in bands.items()})
    db.execute('INSERT OR REPLACE INTO model_params VALUES(?,?,?,?)', ('load', LOAD_VERSION, stamp(now), encode(params)))
    return params


def predict_house(params, settings: Settings, local: datetime, temperature) -> tuple[float, float, float, str, int]:
    """Returns kW (centre, p10, p90), basis text and sample count."""
    slot = local.hour * 2 + local.minute // 30
    keys = [('weekday', str((local.weekday(), slot)), 3, 'same weekday'),
            ('daytype', str((local.weekday() >= 5, slot)), 4, 'weekend' if local.weekday() >= 5 else 'weekdays'),
            ('any', str(slot), 4, 'all days')]
    for name, key, minimum, label in keys:
        count = params['counts'][name].get(key, 0)
        if count >= minimum:
            centre = params['profiles'][name][key]
            basis, samples = f'{label} profile ({count} samples)', count
            break
    else:
        daily = params.get('cold_start_daily_kwh') or (26 if local.month in (11, 12, 1, 2) else 20)
        centre = daily * COLD_START_SHAPE[local.hour] / sum(COLD_START_SHAPE)
        low, high = centre * 0.6, centre * 1.6
        return centre, low, high, 'cold start: typical daily shape (no history yet)', 0
    cdd, hdd = _degree(temperature, settings)
    cool_coef, cool_ref = params.get('b_cool') or 0, params.get('ref_cdd') or 0
    if cdd is not None and 8 <= local.hour < 22 and params.get('b_cool_day'):
        cool_coef, cool_ref = params['b_cool_day'], params.get('ref_cdd_day', cool_ref)
    if cdd is not None and (cool_coef or params.get('b_heat')):
        adjust = cool_coef * (cdd - cool_ref) + (params.get('b_heat') or 0) * (hdd - (params.get('ref_hdd') or 0))
        centre = max(0.05, centre + adjust)
        if abs(adjust) > 0.05:
            basis += f'; weather {adjust:+.2f} kW'
    low_r, high_r = params['bands'].get(str(slot), (-0.4 * centre, 0.6 * centre))
    return centre, max(0.0, centre + low_r), centre + high_r, basis, samples


# -------------------------------------------------------------------------- solar
def default_ratio(system) -> float:
    # kW per W/m²: nameplate × ~0.85 performance at 1000 W/m² horizontal.
    return system.pv_kwp * 0.85 / 1000


def fit_solar(db: Database, settings: Settings, now: datetime) -> dict:
    zone = settings.zone
    start = now - timedelta(days=45)
    weather = _weather(db, start, now)
    excluded = db.rows('SELECT start, end FROM exclusions')
    site = db.rows('SELECT ts,export_kw,output_limited FROM site_readings WHERE ts>=? AND ts<? ORDER BY ts', (stamp(start),stamp(now)))
    site_times = [datetime.fromisoformat(r['ts']) for r in site]
    limited_hours = {_hour_key(at) for at,r in zip(site_times,site) if r['output_limited']}
    out = {}
    for system in settings.active_systems():
        if system.pv_kwp <= 0:
            continue
        hourly = defaultdict(list)
        for r in db.rows('SELECT ts,pv_kw,soc,charge_kw,discharge_kw,ac_output_kw,export_kw,fault FROM system_readings '
                         'WHERE system_id=? AND ts>=? AND ts<? AND pv_kw IS NOT NULL ORDER BY ts',
                         (system.id, stamp(start), stamp(now))):
            at = datetime.fromisoformat(r['ts'])
            if _in(excluded, r['ts']):
                continue
            if r['fault']:
                continue
            position = bisect_right(site_times, at) - 1
            export = r['export_kw']
            if export is None and position >= 0 and at - site_times[position] <= timedelta(minutes=15):
                export = site[position]['export_kw']
            full = system.battery and (r['soc'] is None or r['soc'] >= system.battery.max_soc_pct - 1)
            limited = solar_limited(system, r, settings.site.export_kw, export) or (full and export is None)
            hourly[_hour_key(at)].append((at, r['pv_kw'], limited))
        ratios = defaultdict(list)
        for key, values in hourly.items():
            w = weather.get(key)
            if (not w or w['radiation'] is None or w['radiation'] < 50 or len(values) < 6
                    or datetime.fromisoformat(key) > now):
                continue
            limited = key in limited_hours or any(flag for _,_,flag in values)
            if limited:
                continue  # Delivered PV does not identify potential generation when constrained.
            pairs = [(a, b, (b[0] - a[0]).total_seconds()) for a,b in zip(values,values[1:])
                     if timedelta(0) < b[0] - a[0] <= timedelta(minutes=15)]
            coverage = sum(seconds for _,_,seconds in pairs)
            if coverage < 1800:
                continue  # A partial burst cannot stand in for an hour's solar shape.
            mean_kw = sum((a[1] + b[1]) / 2 * seconds for a,b,seconds in pairs) / coverage
            local_hour = (datetime.fromisoformat(key) - timedelta(minutes=30)).astimezone(zone).hour
            ratios[local_hour].append(mean_kw / w['radiation'])
        all_ratios = [value for observations in ratios.values() for value in observations]
        fallback = float(np.median(all_ratios)) if len(all_ratios) >= 20 else default_ratio(system)
        # West/east arrays can have a large PV/horizontal-radiation ratio at low
        # sun angles. Cap the predicted kW at pv_limit_kw, not the learned angle.
        upper = system.pv_limit_kw / 50
        hours = {}
        for hour in range(24):
            values = ratios.get(hour, [])
            if len(values) >= 2:
                q10,q50,q90 = np.quantile(values,[.1,.5,.9])
                q10,q50,q90 = (float(np.clip(value,0,upper)) for value in (q10,q50,q90))
                hours[str(hour)] = dict(ratio=q50, p10=q10, p90=q90, samples=len(values),
                    basis='learned' if len(values) >= 5 else 'learned (limited history)')
            else:
                nearby = [(1 / abs(other-hour), float(np.median(samples))) for other,samples in ratios.items()
                          if 0 < abs(other-hour) <= 2 and len(samples) >= 2]
                prior = sum(weight*value for weight,value in nearby) / sum(weight for weight,_ in nearby) if nearby else fallback
                ratio = (sum(values) + 2*prior) / (len(values)+2) if values else prior
                basis = 'nearby learned hours' if nearby else 'learned (all hours)' if len(all_ratios) >= 20 else 'default'
                hours[str(hour)] = dict(ratio=ratio, p10=ratio * .7, p90=min(upper, ratio * 1.3), samples=len(values), basis=basis)
        out[system.id] = dict(hours=hours, samples=len(all_ratios), fallback=fallback)
    params = dict(version=SOLAR_VERSION, systems=out)
    db.execute('INSERT OR REPLACE INTO model_params VALUES(?,?,?,?)', ('solar', SOLAR_VERSION, stamp(now), encode(params)))
    return params


def clear_sky_shape(local: datetime) -> float:
    hour = local.hour + local.minute / 60
    return max(0.0, math.sin(math.pi * (hour - 6) / 12)) if 6 <= hour <= 18 else 0.0


# ---------------------------------------------------------------------------- EV
def ev_plan(db: Database, settings: Settings, now: datetime, slots: list[tuple[datetime, float]],
            holidays: list[dict], overrides: list[dict]) -> tuple[list[float], list[float], dict]:
    """Expected EV wall energy, explicit planned energy, and per-vehicle evidence."""
    zone = settings.zone
    total = [0.0] * len(slots)
    planned = [0.0] * len(slots)
    info = {}
    for vehicle in settings.active_vehicles():
        latest = db.latest_vehicle(vehicle.id)
        fresh = (latest and latest['plugin'] == vehicle.plugin
                 and timedelta(0) <= now - datetime.fromisoformat(latest['ts']) < timedelta(hours=6))
        soc = latest['soc'] if fresh and latest['soc'] is not None else vehicle.manual_soc
        initial_soc = soc
        from . import home_charging
        home = home_charging.status(db, vehicle, now)
        away_now = home['source'] == 'power_mismatch'
        # A fresh report with unknown location can pause discretionary sales,
        # but only confirmed home charging can add kWh to the house forecast.
        possible = bool(fresh and latest['charging'] and home['source'] not in ('power_mismatch', 'disconnected')
                        and now - datetime.fromisoformat(latest['ts']) <= timedelta(minutes=25))
        charging = possible and home['confirmed']
        mine = [o for o in overrides if o['data'].get('vehicle_id') in (None, vehicle.id)]
        session = max((o for o in mine if o['kind'] == 'ev_charge_now'), key=lambda o: o.get('id', 0), default=None)
        policy = max((o for o in mine if o['kind'] == 'ev_free_only'), key=lambda o:o.get('id',0), default=None)
        if policy:
            from .ev_policy import forecast_session
            session = forecast_session(db, settings, vehicle, now, policy)
        force = bool(session and session['data'].get('state') not in ('finished', 'confirmed') and not away_now)
        rate = charge_rate(db, vehicle, now)[0]
        saved = [o for o in mine if o['kind'] == 'ev_charge_planned']
        booked = [planned_window(vehicle, rate, o) for o in saved]
        booked_days = set()
        for start, end in booked:
            first = start.astimezone(zone).date()
            last = (end - timedelta(microseconds=1)).astimezone(zone).date()
            booked_days.update(first + timedelta(days=i) for i in range((last - first).days + 1))
        away_until = max((o['expires'] for o in mine if o['kind'] == 'ev_away'), default=None)
        need = lambda: max(0.0, (vehicle.target_pct - soc) / 100 * vehicle.capacity_kwh / vehicle.charger_efficiency) if soc is not None else None
        per_session = vehicle.km_per_week * vehicle.kwh_per_100km / 100 / vehicle.charger_efficiency / max(1, len(vehicle.schedule.days))
        remaining = (max(0, (100 - soc) / 100 * vehicle.capacity_kwh / vehicle.charger_efficiency)
                     if soc is not None else per_session) if charging else 0.0
        first_session = True
        started = set(booked_days)
        if charging:
            started.add(now.astimezone(zone).date())
        windows = None
        if session:
            start = datetime.fromisoformat(session['starts'])
            until = datetime.fromisoformat(session['expires'])
            started.add(start.astimezone(zone).date())
            if session['data'].get('charge_mode') == 'ready_by':
                windows = [(datetime.fromisoformat(w['start']), datetime.fromisoformat(w['end']))
                           for w in session['data']['charge_windows']]
                windows = windows if force and not session['data'].get('cancel_requested') else []
            target = session['data'].get('target_pct')
            current = session_soc(db, vehicle, now, session['data'], session['starts'], rate)
            estimate = session_estimate(vehicle, rate, now, until, target, current)
            remaining = estimate['energy_kwh'] if force else 0.0
            first_session = False
        # A forecast-only goal does not stop the physical car. Model the observed
        # load until full rather than hiding it outside the suggested windows.
        uncontrolled = bool(charging and session and (
            not (session['data'].get('auto_schedule') or session['data'].get('stop_at_limit'))
            or session['data'].get('state') in ('finished', 'unconfirmed')))
        if uncontrolled:
            windows = None
            remaining = max(0, (100 - soc) / 100 * vehicle.capacity_kwh / vehicle.charger_efficiency) if soc is not None else per_session
            force = False
        for i, (at, hours) in enumerate(slots):
            local = at.astimezone(zone)
            iso = stamp(at)
            marked_away = (away_until and iso < away_until) or any(
                h['ev_away'] and h['start'] <= iso < h['end'] for h in holidays)
            away = marked_away or (away_now and i < 4)
            day = local.date()
            session_slot = bool(session and at < until and not uncontrolled)
            if session_slot:
                started.add(day)
            if session and not session_slot and force:
                remaining = 0.0
                force = False
            if (not session_slot and not remaining and local.weekday() in vehicle.schedule.days and local.hour == vehicle.schedule.start_hour
                    and day not in started and not away
                    and (soc is None or soc <= vehicle.forecast_charge_below_pct)):
                started.add(day)
                gap = need() if first_session else None
                remaining = gap if gap is not None else per_session
                first_session = False
            if marked_away:
                continue
            stop = at + timedelta(hours=hours)
            booked_hours = sum(max(0, (min(stop, end) - max(at, start)).total_seconds())
                               for start, end in booked) / 3600
            if away:
                planned[i] += booked_hours * rate
                total[i] += booked_hours * rate
                continue
            if session_slot and windows is not None:
                overlap = sum(max(0, (min(stop, end) - max(at, start)).total_seconds()) for start, end in windows)
                # Forecast physical demand at the observed/configured wall rate.
                # The slower schedule rate is a planning margin, not measured load.
                energy = min(remaining, overlap * min(vehicle.charger_kw, rate) / 3600)
                remaining -= energy
            else:
                duration = min(hours, (until - at).total_seconds() / 3600) if session_slot else hours
                energy = min(rate * duration, remaining)
                remaining -= energy
            # Two plans for the same car describe the same load if their intervals overlap.
            total[i] += max(energy, booked_hours * rate)
            if soc is not None:
                soc = min(100, soc + max(energy, booked_hours * rate) * vehicle.charger_efficiency / vehicle.capacity_kwh * 100)
            # Routine charging habits predict demand; owner-requested sessions
            # additionally protect their selected charging time from battery sales.
            explicit = energy if session_slot and force else 0.0
            planned[i] += max(explicit, booked_hours * rate)
        info[vehicle.id] = dict(soc=initial_soc, soc_source='live' if fresh and latest['soc'] is not None else 'manual' if initial_soc is not None else 'unknown',
                                charging=charging, possibly_charging=possible, forced=bool(session), per_session_kwh=round(per_session, 2),
                                planned_charges=[o['id'] for o in saved])
    return total, planned, info


# ----------------------------------------------------------------------- forecast
def recent_solar_ratio(db, settings, now):
    start = max(now - timedelta(hours=3), now.astimezone(settings.zone).replace(hour=0, minute=0, second=0, microsecond=0))
    observed = select_intervals(db, stamp(start), stamp(now - timedelta(minutes=35) + timedelta(seconds=1)))
    excluded = db.rows('SELECT start,end FROM exclusions WHERE end>=?', (stamp(start),))
    actual = predicted = 0.0
    samples = 0
    for row in observed:
        if row['coverage_s'] < 1500 or row['limited_s'] >= 60 or _in(excluded, row['ts']):
            continue
        point = db.one('SELECT p.solar_kwh, f.model FROM forecast_points p JOIN forecasts f ON f.id=p.forecast_id '
                       'WHERE p.ts=? AND p.hours=0.5 AND f.created_at<=p.ts ORDER BY f.created_at DESC,f.id DESC LIMIT 1',
                       (row['ts'],))
        if point:
            model = decode(point['model'])
            origin = model.get('correction_trial', {}).get(row['ts'])
            base = origin[1] if origin and model.get('corrections_applied') else point['solar_kwh']
            if base > .2:
                predicted += base
                actual += row['solar_kwh']
                samples += 1
    return max(.67, min(1.5, actual / predicted)) if samples >= 2 else 1.0


def recent_house_bias_kw(db: Database, settings: Settings, now: datetime) -> float:
    return recent_house_signal(db, settings, now)[0]


def recent_house_signal(db: Database, settings: Settings, now: datetime) -> tuple[float, str | None]:
    """Return the house load correction and any sustained hot/cold demand.

    Each half-hour is otherwise forecast from the historical profile alone, so a
    run of misses (air-conditioning on a hotter afternoon than the profile)
    never moved the next interval. Recent errors count more: weight halves
    about every hour. At least two completed slots are required.
    """
    start = now - timedelta(hours=5)
    excluded = db.rows('SELECT start, end FROM exclusions') + db.rows('SELECT start, end FROM holidays')
    forecasts = {r['ts']: r for r in db.rows(
        "SELECT * FROM (SELECT p.ts, p.house_kwh, p.hours, json_extract(f.model, '$.bias_kwh') AS bias_kwh, "
        'ROW_NUMBER() OVER (PARTITION BY p.ts ORDER BY f.created_at DESC, f.id DESC) AS recency '
        'FROM forecast_points p JOIN forecasts f ON f.id=p.forecast_id '
        'WHERE p.ts>=? AND p.ts<? AND p.hours=0.5 AND f.created_at<=p.ts) WHERE recency=1',
        (stamp(start), stamp(now)))}
    weighted = total = 0.0
    errors = {}
    for row in select_intervals(db, stamp(start), stamp(now)):
        if (row['coverage_s'] < 1500 or _in(excluded, row['ts'])
                or datetime.fromisoformat(row['ts']) + timedelta(minutes=30) > now):
            continue
        forecast = forecasts.get(row['ts'])
        if not forecast or forecast['hours'] <= 0:
            continue
        actual_kw = max(0.0, row['load_kwh'] - row['ev_kwh']) * 3600 / row['coverage_s']
        # Reusing corrected forecasts would make a persistent miss cancel its own correction.
        applied = decode(forecast['bias_kwh']).get(row['ts'], 0) if forecast['bias_kwh'] else 0
        forecast_kw = (forecast['house_kwh'] - applied) / forecast['hours']
        age_h = max(0.0, (now - datetime.fromisoformat(row['ts'])).total_seconds() / 3600)
        weight = 0.5 ** age_h
        weighted += weight * (actual_kw - forecast_kw)
        total += weight
        errors[datetime.fromisoformat(row['ts'])] = actual_kw - forecast_kw
    if len(errors) < 2 or total <= 0:
        return 0.0, None
    bias = float(np.clip(weighted / total, -4.0, 4.0))
    latest = max(errors)
    previous = latest - timedelta(minutes=30)
    if (now - latest > timedelta(minutes=75) or min(errors[latest], errors.get(previous, 0)) < .5
            or not (settings.site.weather_enabled or db.meta('demo_mode', False))):
        return bias, None
    # Include recent extremes because a house takes time to cool or warm back up.
    temps = [r['temperature'] for r in db.rows(
        'SELECT temperature FROM weather_hours WHERE ts>=? AND ts<=? AND fetched_at>=? AND fetched_at<=? '
        'AND temperature IS NOT NULL',
        (stamp(now - timedelta(hours=8)), stamp(now + timedelta(hours=3)),
         stamp(now - timedelta(hours=WEATHER_MAX_HOURS)), stamp(now)))]
    if temps and max(temps) >= settings.forecast.cooling_base_c + 8:
        mode = 'hot'
    elif temps and min(temps) <= settings.forecast.heating_base_c - 7:
        mode = 'cold'
    else:
        return bias, None
    return min(4.0, max(bias, min(errors[latest], errors[previous]))), mode


def build(db: Database, settings: Settings, now: datetime | None = None) -> tuple[int, list[dict], dict]:
    now = (now or utcnow()).replace(microsecond=0)
    zone = settings.zone
    horizon = now + timedelta(hours=settings.forecast.horizon_hours)
    load_params = fit_load(db, settings, now)
    solar_params = fit_solar(db, settings, now)
    weather = _weather(db, now, horizon)
    weather_age = freshness_hours(db, now)
    use_weather = settings.site.weather_enabled or db.meta('demo_mode', False)
    weather_ok = use_weather and weather_age is not None and 0 <= weather_age <= WEATHER_MAX_HOURS
    holidays = db.rows('SELECT * FROM holidays WHERE end>? AND start<?', (stamp(now), stamp(horizon)))
    overrides = [{**o, 'data': decode(o['data'])} for o in
                 db.rows("SELECT * FROM overrides WHERE cancelled_at IS NULL AND expires>? "
                         "AND starts<? AND (starts<=? OR kind='ev_charge_planned')",
                         (stamp(now), stamp(horizon), stamp(now)))]

    slots = []
    cursor = now
    while cursor < horizon:
        boundary = cursor.replace(minute=0 if cursor.minute < 30 else 30, second=0) + timedelta(minutes=30)
        stop = min(boundary, horizon)
        slots.append((cursor, (stop - cursor).total_seconds() / 3600))
        cursor = stop
    ev, planned_ev, ev_info = ev_plan(db, settings, now, slots, holidays, overrides)

    possible_charge = any(v['possibly_charging'] for v in ev_info.values())
    solar_factor = recent_solar_ratio(db, settings, now)
    house_bias_kw, demand_weather = recent_house_signal(db, settings, now)
    bias_kwh = {}
    trial = {}
    apply = settings.forecast.apply_observed_corrections
    risk = settings.forecast.risk
    points = []
    for i, (at, hours) in enumerate(slots):
        local = at.astimezone(zone)
        w = weather.get(_hour_key(at + timedelta(minutes=15))) if use_weather else None
        age = (now - datetime.fromisoformat(w['fetched_at'])).total_seconds() / 3600 if w else None
        if age is None or not 0 <= age <= WEATHER_MAX_HOURS:
            w = None
        cautious_weather = use_weather and (not w or age > WEATHER_PREFERRED_HOURS)
        temperature = w['temperature'] if w else None
        radiation = w['radiation'] if w else None
        centre, low, high, load_basis, samples = predict_house(load_params, settings, local, temperature)
        holiday = next((h for h in holidays if h['start'] <= stamp(at) < h['end']), None)
        if holiday:
            if holiday['load_factor'] is not None:
                centre, low, high = (x * holiday['load_factor'] for x in (centre, low, high))
            else:
                centre = settings.forecast.holiday_base_load_kw
                low, high = centre * 0.7, centre * 1.8
            load_basis = f'holiday "{holiday["name"]}"'
        original_house = centre
        adjusted_house = centre
        if not holiday and samples == 0:
            slots_this_hour = [str(local.hour * 2 + n) for n in (0, 1)]
            counts = load_params['counts']['any']
            count = sum(counts.get(k, 0) for k in slots_this_hour)
            if count:
                observed = sum(load_params['profiles']['any'].get(k, 0) * counts.get(k, 0) for k in slots_this_hour)
                adjusted_house = (2 * centre + observed) / (2 + count)
                if apply:
                    centre = adjusted_house
                    low, high = centre * .6, centre * 1.6
                    load_basis = f'Cold start blended with {count} observed half-hours'
        lead_h = max(0.0, (at - now).total_seconds() / 3600)
        cautious_load = demand_weather and not holiday and lead_h < 6
        if cautious_load:
            # Carry the miss into the evening, tapering to zero by hour six.
            bias_kw = house_bias_kw * (1 - lead_h / 6)
            load_basis += f'; sustained high load in {demand_weather} weather, conservative planning'
        else:
            bias_kw = house_bias_kw * math.exp(-lead_h / 2.0) if lead_h < 6 else 0.0
        if not holiday and abs(bias_kw) >= 0.05:
            change = max(.05 - centre, bias_kw)
            bias_kwh[stamp(at)] = change * hours
            centre += change
            original_house += change
            adjusted_house += change
            low = max(0.0, min(centre, low + change))
            high = max(centre, high + change)
            load_basis += f'; recent error {change:+.2f} kW'
        original_solar = adjusted_solar = 0.0
        by_system, solar_low, solar_high, solar_basis = {}, 0.0, 0.0, []
        for system in settings.active_systems():
            if system.pv_kwp <= 0:
                continue
            model = solar_params['systems'][system.id]['hours'][str(local.hour)]
            if radiation is not None:
                kw = min(system.pv_limit_kw, model['ratio'] * radiation)
                lo = min(system.pv_limit_kw, model['p10'] * radiation) * (1 - 0.3 * (w['cloud_cover'] or 0) / 100)
                hi = min(system.pv_limit_kw, model['p90'] * radiation)
                solar_basis.append(f'{system.name}: {model["basis"]} ratio × {radiation:.0f} W/m²')
            else:
                kw = system.pv_kwp * 0.45 * clear_sky_shape(local)
                lo, hi = kw * 0.3, system.pv_kwp * 0.9 * clear_sky_shape(local)
                solar_basis.append(f'{system.name}: no fresh weather; cautious clear-sky shape')
            factor = solar_factor if (radiation is not None and at < now + timedelta(hours=3)
                                      and local.date() == now.astimezone(zone).date()) else 1.0
            adjusted = min(system.pv_limit_kw, kw * factor)
            original_solar += kw * hours
            adjusted_solar += adjusted * hours
            if apply and factor != 1:
                kw = adjusted
                lo, hi = min(system.pv_limit_kw, lo * factor), min(system.pv_limit_kw, hi * factor)
                solar_basis.append(f'recent output factor {factor:.2f}')
            by_system[system.id] = kw * hours
            solar_low += lo * hours
            solar_high += hi * hours
        if hours == .5 and at < now + timedelta(hours=24) and (original_house != adjusted_house or original_solar != adjusted_solar):
            trial[stamp(at)] = [round((original_house if apply else adjusted_house) * hours, 5),
                                round(original_solar if apply else adjusted_solar, 5)]
        solar = sum(by_system.values())
        if risk == 'conservative' or cautious_weather or cautious_load:
            planned_house = centre + 0.5 * (high - centre)
            scale = 1 - 0.5 * (1 - solar_low / solar) if solar > 0 else 1
        elif risk == 'optimistic':
            planned_house = centre - 0.5 * (centre - low)
            scale = 1 + 0.5 * (solar_high / solar - 1) if solar > 0 else 1
        else:
            planned_house, scale = centre, 1.0
        if cautious_weather and w:
            solar_basis.append(f'weather fetched {age:.0f} h ago; cautious planning')
        points.append(dict(
            ts=stamp(at), hours=hours, lead_minutes=int((at - now).total_seconds() // 60),
            house_kwh=centre * hours, house_p10=low * hours, house_p90=high * hours, ev_kwh=ev[i], planned_ev_kwh=planned_ev[i],
            ev_charging=possible_charge and at < now + timedelta(hours=1),
            load_kwh=planned_house * hours + ev[i],
            solar_kwh=solar, solar_p10=solar_low, solar_p90=solar_high,
            solar_by_system={k: v * scale for k, v in by_system.items()},
            temperature=temperature, radiation=radiation, load_basis=load_basis,
            solar_basis='; '.join(solar_basis) or 'no PV', samples=samples, holiday=holiday['name'] if holiday else None))

    # The scored centre forecast differs from the risk-adjusted load used by
    # the planner. Preserve both, including deliberate EV demand, for exact
    # offline decision replay without guessing old settings or schedules.
    planning_inputs = {p['ts']: dict(load_kwh=p['load_kwh'], planned_ev_kwh=p['planned_ev_kwh'],
                                     ev_charging=p['ev_charging']) for p in points}
    model = dict(version=VERSION, created_at=stamp(now), risk=risk, planning_inputs_version=1,
                 planning_inputs=planning_inputs, demand_weather=demand_weather,
                 corrections_applied=apply, recent_solar_factor=solar_factor, house_bias_kw=round(house_bias_kw, 3), bias_kwh=bias_kwh,
                 weather_fresh=weather_ok and weather_age <= WEATHER_PREFERRED_HOURS, weather_usable=weather_ok,
                 weather_age_hours=None if weather_age is None else round(weather_age, 2),
                 load=dict((k, v) for k, v in load_params.items() if k not in ('profiles', 'counts', 'bands')),
                 solar={k: dict(samples=v['samples'], fallback=v['fallback']) for k, v in solar_params['systems'].items()},
                 vehicles=ev_info, holidays=[h['name'] for h in holidays], overrides=[o['kind'] for o in overrides],
                 confidence='learning' if load_params['days'] < 14 else 'established',
                 note='p10/p90 are empirical ranges from recent history, not calibrated probabilities.')
    with db.connect() as c:
        forecast_id = c.execute('INSERT INTO forecasts(created_at, version, model) VALUES(?,?,?)', (stamp(now), VERSION, encode({**model, 'correction_trial': trial}))).lastrowid
        c.executemany('INSERT INTO forecast_points VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', [
            (forecast_id, p['ts'], p['lead_minutes'], p['hours'], p['house_kwh'], p['house_p10'], p['house_p90'], p['ev_kwh'],
             p['solar_kwh'], p['solar_p10'], p['solar_p90'], p['temperature'], p['radiation'], p['load_basis'],
             p['solar_basis'], p['samples'], encode(p['solar_by_system'])) for p in points])
    return forecast_id, points, model


def planning_points(db: Database, forecast_id: int) -> list[dict]:
    """Restore exact unsplit planner inputs; old runs cannot be reconstructed exactly."""
    run = db.one('SELECT model FROM forecasts WHERE id=?', (forecast_id,))
    model = decode(run['model']) if run else {}
    if model.get('planning_inputs_version') != 1:
        raise ValueError('This older forecast does not contain exact planner inputs')
    points = db.rows('SELECT * FROM forecast_points WHERE forecast_id=? ORDER BY ts', (forecast_id,))
    for p in points:
        p['solar_by_system'] = decode(p['solar_by_system'])
        p.update(model['planning_inputs'][p['ts']])
    return points


def _elapsed_slots(db: Database, forecast_id: int, now: datetime):
    """Pair each completed, aligned half-hour with its best available observation."""
    points = db.rows('SELECT * FROM forecast_points WHERE forecast_id=? AND lead_minutes<1440 ORDER BY ts', (forecast_id,))
    if points:
        end = min(now, datetime.fromisoformat(points[-1]['ts']) + timedelta(hours=points[-1]['hours']))
        actual = {r['ts']: r for r in select_intervals(db, points[0]['ts'], stamp(end))}
    else:
        actual = {}
    for p in points:
        start = datetime.fromisoformat(p['ts'])
        end = start + timedelta(hours=p['hours'])
        if end <= now and p['hours'] == 0.5:
            observation = actual.get(p['ts'])
            yield p, end, observation if observation and observation['coverage_s'] >= 1500 else None


def comparison(db: Database, forecast_id: int, now: datetime) -> dict:
    decision = db.one('SELECT id, mode, summary FROM decisions WHERE forecast_id=? ORDER BY id LIMIT 1', (forecast_id,))
    planned = {}
    if decision and decode(decision['summary']).get('initial_soc_pct') is not None:
        planned = {stamp(datetime.fromisoformat(r['ts']) + timedelta(hours=r['hours'])): r['soc_pct'] for r in db.rows(
            'SELECT ts, hours, soc_pct FROM decision_intervals WHERE decision_id=?', (decision['id'],))}
    points = []
    for p, end, actual in _elapsed_slots(db, forecast_id, now):
        points.append(dict(end=stamp(end), forecast_solar=p['solar_kwh'], actual_solar=actual['solar_kwh'] if actual else None,
                           forecast_load=p['house_kwh'] + p['ev_kwh'], actual_load=actual['load_kwh'] if actual else None,
                           planned_soc=planned.get(stamp(end)), actual_soc=actual['soc_end'] if actual else None))
    return dict(forecast_id=forecast_id, mode=decision['mode'] if decision else None, points=points)


def today_comparison(db: Database, settings: Settings, now: datetime) -> dict:
    """Use the latest forecast actually available before each completed slot."""
    local_start = now.astimezone(settings.zone).replace(hour=0, minute=0, second=0, microsecond=0)
    start = datetime.fromisoformat(stamp(local_start))
    stop = now.replace(minute=0 if now.minute < 30 else 30, second=0, microsecond=0)
    args = (stamp(start), stamp(stop))
    forecasts = {r['ts']: r for r in db.rows(
        'SELECT * FROM (SELECT p.ts, p.forecast_id, p.solar_kwh, p.house_kwh, p.ev_kwh, '
        'ROW_NUMBER() OVER (PARTITION BY p.ts ORDER BY f.created_at DESC, f.id DESC) AS recency '
        'FROM forecast_points p JOIN forecasts f ON f.id=p.forecast_id '
        'WHERE p.ts>=? AND p.ts<? AND p.hours=0.5 AND f.created_at<=p.ts) WHERE recency=1', args)}
    observations = {r['ts']: r for r in select_intervals(db, *args) if r['coverage_s'] >= 1500}
    points = []
    for i in range(max(0, int((stop - start) / timedelta(minutes=30)))):
        slot = start + timedelta(minutes=30 * i)
        p, actual = forecasts.get(stamp(slot)), observations.get(stamp(slot))
        points.append(dict(end=stamp(slot + timedelta(minutes=30)),
                           forecast_solar=p['solar_kwh'] if p else None, actual_solar=actual['solar_kwh'] if actual else None,
                           forecast_load=p['house_kwh'] + p['ev_kwh'] if p else None, actual_load=actual['load_kwh'] if actual else None,
                           planned_soc=None, actual_soc=actual['soc_end'] if actual else None))
    return dict(forecast_id=None, points=points)


def score_run(db: Database, forecast_id: int, now: datetime) -> dict:
    house, solar = [], []
    run = db.one('SELECT model FROM forecasts WHERE id=?', (forecast_id,))
    model = decode(run['model']) if run else {}
    trial = model.get('correction_trial', {})
    alternate_house, alternate_solar = [], []
    for p, _, a in _elapsed_slots(db, forecast_id, now):
        if not a:
            continue
        house.append(((a['load_kwh'] - a['ev_kwh']), p['house_kwh'], p['house_p10'], p['house_p90']))
        alt = trial.get(p['ts'], [p['house_kwh'], p['solar_kwh']])
        alternate_house.append(abs(alt[0] - house[-1][0]))
        if a['limited_s'] < 60:
            alternate_solar.append(abs(alt[1] - a['solar_kwh']))
            solar.append((a['solar_kwh'], p['solar_kwh']))
    metrics = dict(samples=len(house), solar_samples=len(solar))
    if house:
        err = np.array([a - f for a, f, _, _ in house])
        metrics.update(house_mae_kwh=float(np.abs(err).mean()), house_bias_kwh=float(err.mean()),
                       house_actual_kwh=float(sum(a for a, *_ in house)), house_forecast_kwh=float(sum(f for _, f, *_ in house)),
                       band_coverage=float(np.mean([lo <= a <= hi for a, _, lo, hi in house])))
    if solar:
        err = np.array([a - f for a, f in solar])
        metrics.update(solar_mae_kwh=float(np.abs(err).mean()), solar_bias_kwh=float(err.mean()),
                       solar_actual_kwh=float(sum(a for a, _ in solar)), solar_forecast_kwh=float(sum(f for _, f in solar)))
    if 'correction_trial' in model and house:
        metrics['alternate_model'] = 'original' if model.get('corrections_applied') else 'observed corrections'
        metrics['alternate_house_mae_kwh'] = float(np.mean(alternate_house))
        if alternate_solar:
            metrics['alternate_solar_mae_kwh'] = float(np.mean(alternate_solar))
    return metrics


def evaluate(db: Database, now: datetime | None = None) -> int:
    """Score forecasts whose first 24 hours have passed against observed intervals."""
    now = now or utcnow()
    pending = db.rows('SELECT f.id, f.created_at FROM forecasts f LEFT JOIN evaluations e ON e.forecast_id=f.id '
                      'WHERE e.forecast_id IS NULL AND f.created_at<? ORDER BY f.id LIMIT 50', (stamp(now - timedelta(hours=25)),))
    done = 0
    for f in pending:
        metrics = score_run(db, f['id'], now)
        db.execute('INSERT OR REPLACE INTO evaluations VALUES(?,?,?)', (f['id'], stamp(now), encode(metrics)))
        done += 1
    return done


def solar_snapshot(db: Database, settings: Settings, now: datetime) -> dict:
    run = db.one('SELECT id, created_at FROM forecasts ORDER BY id DESC LIMIT 1')
    if not run or run['created_at'] < db.meta('location_changed_at', ''):
        return {}
    if datetime.fromisoformat(run['created_at']) < now - timedelta(hours=1):
        return {}
    points = db.rows('SELECT ts, hours, solar_kwh FROM forecast_points WHERE forecast_id=? ORDER BY ts', (run['id'],))
    midnight = (now.astimezone(settings.zone) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    def estimate(until):
        seconds = energy = 0.0
        for point in points:
            start = datetime.fromisoformat(point['ts'])
            duration = timedelta(hours=point['hours'])
            overlap = (min(start + duration, until) - max(start, now)).total_seconds()
            if overlap > 0:
                energy += point['solar_kwh'] * overlap / duration.total_seconds()
                seconds += overlap
        return round(energy, 2) if abs(seconds - (until - now).total_seconds()) < 1 else None
    return dict(created_at=run['created_at'], next_hour=estimate(now + timedelta(hours=1)), rest_today=estimate(midnight))
