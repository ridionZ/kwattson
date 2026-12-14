"""Keep every candidate, but adopt only material changes to the day's plan."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

from . import forecast, optimizer, schedules
from .config import Settings, stamp
from .db import decode, encode
from .tariffs import plan_at


def latest(db):
    active = db.meta('active_plan', {})
    row = db.one('SELECT * FROM decisions WHERE id=?', (active['decision_id'],)) if active else None
    if row is None:
        row = db.one('SELECT * FROM decisions ORDER BY id DESC LIMIT 1')
    if row:
        row['summary'] = decode(row['summary'])
    return row


def invalidate_review(db):
    active = db.meta('active_plan', {})
    if active:
        db.set_meta('active_plan', {**active, 'valid': False})


def reviewed_at(db, decision):
    """Freshness of an adopted plan, including successful background reviews."""
    review = db.meta('active_plan', {})
    if review and decision and review.get('decision_id') == decision.get('id'):
        return review.get('reviewed_at') if review.get('valid') else None
    return decision.get('created_at') if decision else None


def review_due(review, now):
    return now - datetime.fromisoformat(review['reviewed_at']) >= timedelta(minutes=15)


def check_current(db, settings, now):
    """Renew control freshness only against a recent solve and verified device readings."""
    active = db.meta('active_plan', {})
    if (not active.get('valid') or not active.get('solved_at')
            or now - datetime.fromisoformat(active['solved_at']) >= timedelta(hours=1)
            or active.get('policy') != policy(db, settings, now)
            or active.get('day') != now.astimezone(settings.zone).date().isoformat()):
        return False
    step = db.one('SELECT ts,hours FROM decision_intervals WHERE decision_id=? AND ts<=? ORDER BY ts DESC LIMIT 1',
                  (active['decision_id'], stamp(now)))
    if not step or datetime.fromisoformat(step['ts']) + timedelta(hours=step['hours']) <= now:
        return False
    limit = timedelta(seconds=max(600, settings.site.poll_seconds * 2))
    for system in settings.active_systems():
        if not system.battery or not system.controllable:
            continue
        live = db.latest_system(system.id)
        if not live or not live['time_verified'] or live['fault'] or live['soc'] is None:
            return False
        if not timedelta(0) <= now - datetime.fromisoformat(live['ts']) <= limit:
            return False
        # Use the most recently solved trajectory at the reading time. A departed
        # trajectory warrants a new solve even if the adopted schedule is still current.
        row = db.one('SELECT ts,hours,systems FROM decision_intervals WHERE decision_id=? AND ts<=? ORDER BY ts DESC LIMIT 1',
                     (active['candidate_id'], live['ts']))
        if row:
            projection = decode(row['systems']).get(system.id, {})
            expected = projection.get('soc_pct')
            if projection.get('soc_kwh') is not None:
                eta = system.battery.round_trip_efficiency ** .5
                change = eta * (projection.get('pv_bat', 0) + projection.get('grid_bat', 0)) - projection.get('dis', 0) / eta
                elapsed = (datetime.fromisoformat(live['ts']) - datetime.fromisoformat(row['ts'])).total_seconds()
                fraction = min(1, max(0, elapsed / (row['hours'] * 3600)))
                expected = (projection['soc_kwh'] - (1 - fraction) * change) / system.battery.capacity_kwh * 100
            if expected is not None:
                shortfall = (expected - live['soc']) * system.battery.capacity_kwh / 100
                limit = max(settings.forecast.plan_change_kwh, system.battery.capacity_kwh * .08)
                free_now = plan_at(settings.tariffs, now).period_at(now.astimezone(settings.zone)).import_rate == 0
                if abs(shortfall) > limit or (free_now and shortfall >= settings.forecast.plan_change_kwh):
                    return False
    # A run of load misses should rebuild the near-term plan, not wait for the hourly solve.
    bias, demand_weather = forecast.recent_house_signal(db, settings, now)
    solved = db.one("SELECT json_extract(f.model, '$.house_bias_kw') AS bias, "
                    "json_extract(f.model, '$.demand_weather') AS demand_weather "
                    "FROM decisions d JOIN forecasts f ON f.id=d.forecast_id WHERE d.id=?",
                    (active['candidate_id'],))
    if demand_weather != (solved or {}).get('demand_weather') or abs(bias - ((solved or {}).get('bias') or 0)) >= .75:
        return False
    # Do not overwrite a concurrent invalidation or a newly adopted decision.
    with db.connect() as c:
        result = c.execute("UPDATE meta SET value=? WHERE key='active_plan' AND value=?",
                           (encode({**active, 'reviewed_at': stamp(now)}), encode(active)))
    return result.rowcount == 1


def policy(db, settings, now):
    overrides = db.rows('SELECT id, kind, data, starts, expires FROM overrides WHERE cancelled_at IS NULL '
                        'AND starts<=? AND expires>? ORDER BY id', (stamp(now), stamp(now)))
    for override in overrides:
        if override['kind'] == 'ev_free_only':
            data = decode(override['data'])
            override['data'] = {key:data[key] for key in ('vehicle_id','cancel_requested') if key in data}
        if override['kind'] == 'ev_charge_now':
            data = decode(override['data'])
            # Poll/command evidence is not an owner change to the energy plan.
            # Hash only fields that change the requested load or its control policy.
            override['data'] = {key: data[key] for key in (
                'vehicle_id', 'charge_mode', 'target_pct', 'starting_soc', 'charge_windows',
                'schedule_kw', 'auto_schedule', 'stop_at_limit', 'dispatch_policy',
                'cancel_requested', 'state') if key in data}
    relevant = dict(tariff_id=plan_at(settings.tariffs, now).id, site=settings.site.model_dump(), systems=[s.model_dump() for s in settings.systems],
                    vehicles=[v.model_dump() for v in settings.vehicles],
                    tariffs=[t.model_dump() for t in settings.tariffs], forecast=settings.forecast.model_dump(),
                    timezone=settings.site.timezone, overrides=overrides)
    return hashlib.sha256(encode(relevant).encode()).hexdigest()


def intervals(db, decision_id):
    rows = db.rows('SELECT * FROM decision_intervals WHERE decision_id=? ORDER BY ts', (decision_id,))
    for row in rows:
        row['systems'] = decode(row['systems'])
    return rows


def _segments(rows, start, end):
    out = []
    for row in rows:
        at = datetime.fromisoformat(row['ts'])
        stop = at + timedelta(hours=row['hours'])
        if at < end and stop > start:
            out.append((max(at, start), min(stop, end), row))
    return out


def compare(settings: Settings, old_rows, new_rows, now):
    end = (now.astimezone(settings.zone) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    old_stop = max((datetime.fromisoformat(r['ts']) + timedelta(hours=r['hours']) for r in old_rows), default=now)
    new_stop = max((datetime.fromisoformat(r['ts']) + timedelta(hours=r['hours']) for r in new_rows), default=now)
    if old_stop < now + timedelta(minutes=65) and new_stop > old_stop:
        return dict(significant=True, reason='Adopted plan is nearing its horizon', energy_kwh=None, cost_change_aud=None)
    end = min(end, old_stop, new_stop)
    if end <= now:
        return dict(significant=True, reason='No remaining plan coverage', energy_kwh=None, cost_change_aud=None)
    old, new = _segments(old_rows, now, end), _segments(new_rows, now, end)
    cuts = sorted({now, end, *(t for series in (old, new) for a, b, _ in series for t in (a, b))})
    energy = cost = 0.0
    target_energy = {}
    mode_minutes = 0.0
    for a, b in zip(cuts, cuts[1:]):
        previous = next((r for x, y, r in old if x <= a < y), None)
        proposed = next((r for x, y, r in new if x <= a < y), None)
        if proposed is None or previous is None:
            return dict(significant=True, reason='Plan coverage changed', energy_kwh=None, cost_change_aud=None)
        hours = (b - a).total_seconds() / 3600
        energy += hours * sum(abs(proposed[k] / proposed['hours'] - previous[k] / previous['hours'])
                              for k in ('grid_to_battery_kwh', 'discharge_kwh'))
        cost += hours * (proposed['cost'] / proposed['hours'] - previous['cost'] / previous['hours'])
        mode_changed = False
        for system in settings.active_systems():
            if not system.battery:
                continue
            before = (previous['systems'].get(system.id) or {}).get('command') or {}
            after = (proposed['systems'].get(system.id) or {}).get('command') or {}
            if before.get('mode') != after.get('mode'):
                mode_changed = True
            if before.get('mode') == after.get('mode') and after.get('mode') in ('force_charge', 'force_discharge', 'hold'):
                delta = abs((after.get('target_soc') or 0) - (before.get('target_soc') or 0))
                target_energy[system.id] = max(target_energy.get(system.id, 0), delta * system.battery.capacity_kwh / 100)
        if mode_changed:
            mode_minutes += hours * 60

    def boundaries(series, sid):
        blocks = []
        for a, b, row in series:
            mode = ((row['systems'].get(sid) or {}).get('command') or {}).get('mode', 'self_use')
            if blocks and blocks[-1][0] == mode:
                blocks[-1] = (mode, blocks[-1][1], b)
            else:
                blocks.append((mode, a, b))
        return blocks

    shift = 0.0
    for system in settings.active_systems():
        before, after = boundaries(old, system.id), boundaries(new, system.id)
        if [r[0] for r in before] == [r[0] for r in after]:
            shift = max(shift, max((abs((x[i] - y[i]).total_seconds()) / 60
                                    for x, y in zip(before, after) for i in (1, 2)), default=0))
    shift = max(shift, mode_minutes)
    energy = max(energy, sum(target_energy.values()))
    limits = settings.forecast
    reason = ('Schedule timing changed' if shift > limits.plan_change_minutes else
              'Battery or grid energy changed' if energy >= limits.plan_change_kwh else
              'Modelled cost changed' if abs(cost) >= limits.plan_change_aud else None)
    return dict(significant=reason is not None, reason=reason or 'Changes below adoption thresholds',
                energy_kwh=round(energy, 3), cost_change_aud=round(cost, 3), timing_minutes=round(shift, 1))


def economics(db, settings, previous, candidate, old_rows, new_rows, now):
    """Replay both control programs with identical PV, load, rates and initial battery energy."""
    inputs = decode(candidate['inputs'])
    initial = inputs['initial_kwh']
    systems = [s for s in settings.active_systems() if s.battery and (s.controllable or settings.mode == 'monitor')]
    end = (now.astimezone(settings.zone) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    end = min(end, *(datetime.fromisoformat(rows[-1]['ts']) + timedelta(hours=rows[-1]['hours'])
                     for rows in (old_rows, new_rows)))
    stored = db.meta('control_schedules', {})
    programs = []
    for rows in (old_rows, new_rows):
        program = {}
        for system in systems:
            record = stored.get(system.id, {})
            if rows is old_rows and record.get('decision_id') == previous['id'] and record.get('commands'):
                program[system.id] = schedules.decode_commands(record.get('plan_commands', record['commands']))
            else:
                soc = initial[system.id] * 100 / system.battery.capacity_kwh
                program[system.id], _ = schedules.build(settings, system, rows, now, soc, merge=bool(record))
        programs.append(program)
    cuts = {t for program in programs for commands in program.values() for cmd in commands
            for t in (cmd.start, cmd.end) if now < t < end}
    points, actions = [], [[], []]
    unsafe = False
    for a, b, row in _segments(new_rows, now, end):
        edges = [a, *sorted(t for t in cuts if a < t < b), b]
        for start, stop in zip(edges, edges[1:]):
            hours = (stop - start).total_seconds() / 3600
            fraction = hours / row['hours']
            pv = {sid: fraction * sum(d.get(k, 0) for k in ('pv_ac', 'pv_bat', 'curt'))
                  for sid, d in row['systems'].items()}
            points.append(dict(ts=stamp(start), hours=hours, load_kwh=fraction * row['load_kwh'], solar_by_system=pv))
            for index, program in enumerate(programs):
                step = {}
                for system in systems:
                    cmd = schedules.current(program[system.id], start)
                    if cmd:
                        step[system.id] = vars(cmd)
                        flow = row['systems'][system.id]
                        floor = flow.get('export_floor_pct')
                        if index == 0 and cmd.mode == 'export_priority':
                            # A stale feed-in block must not survive a reserve
                            # shortfall or newly forecast EV demand.
                            if (flow.get('command') or {}).get('mode') != 'export_priority' and (
                                    flow.get('soc_pct', 100) <= system.battery.reserve_pct + 2
                                    or flow.get('ev_charging')):
                                unsafe = True
                        if index == 0 and cmd.mode == 'force_discharge' and (
                                floor is None or (cmd.target_soc or 0) + .1 < floor):
                            unsafe = True
                actions[index].append(step)
    prices = optimizer.price_points(settings, points)
    allowance = {(u['day'], u['plan'], u['index']): u['used_kwh'] for u in candidate['summary'].get('allowance_used', [])}
    def objective(replay):
        cash = sum(r['cost'] for r in replay)
        wear = optimizer.discharge_wear(settings, replay)
        stored_value = sum(replay[-1]['soc'].values()) * candidate['summary']['terminal_value_per_kwh']
        return cash + wear - stored_value
    old, new = [optimizer.self_use(settings, points, prices, initial, programs=program, allowance=allowance)
                for program in actions]
    gain = objective(old) - objective(new)
    covered = optimizer.free_top_up_flags(settings, points, prices, allowance)
    uncovered_increase = False
    # A routine saving threshold can otherwise leave the battery short even
    # when the replacement recovers materially more energy before free power ends.
    for i, price in enumerate(prices):
        uncovered_increase |= not covered[i] and new[i]['import_kwh'] > old[i]['import_kwh'] + optimizer.EPS
        if price['buy'] != 0 or (i + 1 < len(prices) and prices[i + 1]['buy'] == 0):
            continue
        extra = sum(new[i]['soc'].values()) - sum(old[i]['soc'].values())
        # Giving up some feed-in credit is allowed to recover materially more
        # stored energy before free power ends. This must not authorise extra
        # imports in paid or allowance-constrained intervals before that cutoff.
        if extra >= settings.forecast.plan_change_kwh and (gain >= 0 or (covered[i] and not uncovered_increase)):
            unsafe = True
    return gain, unsafe


def consider(db, settings: Settings, previous, candidate, now):
    """Atomically publish a candidate or record that the current plan was reviewed."""
    signature = policy(db, settings, now)
    active = db.meta('active_plan', {})
    valid = candidate['summary'].get('solver') == 'HiGHS MILP' and bool(candidate['summary'].get('telemetry_fresh'))
    day = now.astimezone(settings.zone).date().isoformat()
    if not previous or not active or active.get('day') != day or active.get('policy') != signature or previous.get('version') != candidate.get('version'):
        comparison = dict(significant=True, reason='New day, settings, override or first plan')
    elif valid and (previous['summary'].get('solver') != 'HiGHS MILP' or not previous['summary'].get('telemetry_fresh')):
        comparison = dict(significant=True, reason='Recovered a plan with fresh telemetry and a verified solution')
    else:
        old_rows, new_rows = intervals(db, previous['id']), intervals(db, candidate['id'])
        comparison = compare(settings, old_rows, new_rows, now)
        if valid and comparison.get('timing_minutes') is not None:
            gain, unsafe = economics(db, settings, previous, candidate, old_rows, new_rows, now)
            adopt_economic = gain >= settings.forecast.plan_change_aud
            comparison.update(expected_gain_aud=round(gain, 4), significant=unsafe or adopt_economic,
                              reason=('Protect household reserve or recover free charging' if unsafe else 'Lower replayed schedule cost' if adopt_economic
                                      else 'Expected saving below adoption threshold'))
    adopt = (valid and comparison['significant']) or previous is None
    summary = {**candidate['summary'], 'adopted': adopt, 'adoption': comparison}
    chosen = candidate if adopt else previous
    record = dict(decision_id=chosen['id'], solved_at=stamp(now), reviewed_at=stamp(now), candidate_id=candidate['id'],
                  valid=valid, candidate_policy=signature, candidate_day=day,
                  policy=signature if adopt else active.get('policy'), day=day if adopt else active.get('day'))
    with db.connect() as c:
        c.execute('UPDATE decisions SET summary=? WHERE id=?', (encode(summary), candidate['id']))
        c.execute("INSERT OR REPLACE INTO meta VALUES('active_plan', ?)", (encode(record),))
    chosen['summary'] = summary if adopt else chosen['summary']
    return chosen


def checkpoint(db, forecast_id, settings, now):
    """Retain the first forecast in each local hour, including the 6 am baseline."""
    local = now.astimezone(settings.zone).replace(minute=0, second=0, microsecond=0)
    key = local.isoformat()
    existing = db.one("SELECT id FROM forecasts WHERE json_extract(model, '$.checkpoint')=? LIMIT 1", (key,))
    if not existing:
        row = db.one('SELECT model FROM forecasts WHERE id=?', (forecast_id,))
        model = {**decode(row['model']), 'checkpoint': key}
        db.execute('UPDATE forecasts SET model=? WHERE id=?', (encode(model), forecast_id))
