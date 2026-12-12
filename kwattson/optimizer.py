"""Receding-horizon battery planner (mixed-integer linear program, HiGHS).

Physical model per interval i and system s (all energies kWh in the interval):

    pv_ac + pv_bat + curtailed = pv_forecast             DC PV split
    pv_ac + discharge (+ pv_bat if AC-coupled) <= ac_kw*h   PV-to-AC conversion limit
    pv_bat + grid_bat <= charge_kw*h * y_charge           shared DC charge limit
    discharge <= discharge_kw*h * (1 - y_charge)          no simultaneous charge/discharge
    soc_i = soc_(i-1) + eta*(pv_bat + grid_bat) - discharge/eta

Site:
    sum_s(pv_ac + discharge - grid_bat) + import = load + export
    import <= grid_import_kw*h * y_import ; export <= export_kw*h * (1 - y_import)

On a DC-coupled hybrid the AC figure (about 9.9 kW here) limits only PV converted
to AC for the house or export. PV charges the battery on the DC bus up to
charge_kw (10.9 kW) without using that AC limit, and the house can import at the
same time. Grid power tops the battery up only within the same 10.9 kW:
PV 11 kW and a 4 kW house means 10.9 kW from PV into the battery, about 0.1 kW
of PV to AC, and the house on the free grid. The inverter does that in
ForceCharge; SelfUse spends the PV on the house first and imports nothing.

Objective: import cost - export credit + wear*discharge - value of energy left
at the horizon end. A second solve prefers earlier stored energy without
increasing that financial objective. Daily allowances (e.g. 50 kWh free,
30 kWh premium export) are modelled as two price tiers with the cheaper/better
tier capped by what is left of today's allowance (measured, gaps counted
conservatively).

Results are *modelled* outcomes against a simulated self-use baseline on the
same forecast; they are not measured savings.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import lil_matrix

from .config import Settings, stamp, utcnow
from .db import Database, encode
from .dispatch import house_reserves, overnight_need, split_points
from .ingest import select_intervals
from .tariffs import plan_at

VERSION = 'milp-dc-coupled-v1.17'
EPS = 1e-6
ECONOMIC_TOLERANCE_AUD = 1e-5


def dispatch_policy(settings: Settings) -> str:
    """Identify the tariff and reserve settings used to schedule live commands."""
    dispatch = (settings.site.timezone, settings.forecast.tariff_buffer_minutes,
                settings.forecast.overnight_buffer_pct, [t.model_dump() for t in settings.tariffs])
    return hashlib.sha256(encode(dispatch).encode()).hexdigest()


# ------------------------------------------------------------------ prices
def price_points(settings: Settings, points: list[dict]) -> list[dict]:
    """Per-interval import/export price tiers and allowance group keys."""
    zone = settings.zone
    out = []
    for p in points:
        at = datetime.fromisoformat(p['ts'])
        local = at.astimezone(zone)
        plan = plan_at(settings.tariffs, at)
        period = plan.period_at(local)
        imports = [dict(rate=period.import_rate, group=None)]
        exports = [dict(rate=period.export_rate, group=None)]
        for index, allowance in enumerate(plan.allowances):
            if period.name not in allowance.periods:
                continue
            group = (local.date().isoformat(), plan.id, index)
            tiers = imports if allowance.kind == 'import' else exports
            tiers[0]['group'] = group
            tiers[0]['limit'] = allowance.kwh_per_day  # plan() lowers this to what is left today
            tiers.append(dict(rate=allowance.rate_after, group=None))
        out.append(dict(plan=plan.id, plan_name=plan.name, period=period.name, label=period.label or period.name,
                        imports=imports, exports=exports, buy=period.import_rate, sell=period.export_rate))
    return out


def allowance_used(db: Database, settings: Settings, now: datetime) -> dict[tuple, float]:
    """kWh of each of today's allowances already used, from measured intervals.

    Unmeasured time inside an allowance window counts as used at the connection
    limit, so missing data can only make the planner more cautious.
    """
    zone = settings.zone
    local_midnight = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = {r['ts']: r for r in select_intervals(db, stamp(local_midnight), stamp(now))}
    used: dict[tuple, float] = defaultdict(float)
    cursor = local_midnight
    while cursor < now:
        at = cursor
        plan = plan_at(settings.tariffs, at)
        local = at.astimezone(zone)
        period = plan.period_at(local)
        row = rows.get(stamp(at))
        for index, allowance in enumerate(plan.allowances):
            if period.name not in allowance.periods:
                continue
            key = (local.date().isoformat(), plan.id, index)
            measured = (row['import_kwh'] if allowance.kind == 'import' else row['export_kwh']) if row else 0.0
            elapsed_s = min(1800, (now - cursor).total_seconds())
            missing_h = max(0, elapsed_s - (row['coverage_s'] if row else 0)) / 3600
            limit = settings.site.grid_import_kw if allowance.kind == 'import' else settings.site.export_kw
            used[key] += measured + max(0.0, missing_h) * limit
        cursor += timedelta(minutes=30)
    return dict(used)


# --------------------------------------------------------------- builder
@dataclass
class Model:
    cost: list = field(default_factory=list)
    lo: list = field(default_factory=list)
    hi: list = field(default_factory=list)
    integer: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    row_lo: list = field(default_factory=list)
    row_hi: list = field(default_factory=list)

    def var(self, cost=0.0, lo=0.0, hi=math.inf, integer=False) -> int:
        self.cost.append(cost)
        self.lo.append(lo)
        self.hi.append(max(lo, hi))
        self.integer.append(1 if integer else 0)
        return len(self.cost) - 1

    def add(self, terms: dict[int, float], lo=-math.inf, hi=math.inf):
        self.rows.append(terms)
        self.row_lo.append(lo)
        self.row_hi.append(hi)

    def solve(self, seconds=10.0, *, relative_gap=0.005):
        n = len(self.cost)
        matrix = lil_matrix((len(self.rows), n))
        for j, terms in enumerate(self.rows):
            for k, value in terms.items():
                matrix[j, k] += value
        matrix = matrix.tocsr()
        lo, hi = np.array(self.lo), np.array(self.hi)
        integer = np.array(self.integer)
        result = milp(np.array(self.cost), integrality=integer, bounds=Bounds(lo, hi),
                      constraints=LinearConstraint(matrix, self.row_lo, self.row_hi),
                      options={'time_limit': seconds, 'mip_rel_gap': relative_gap})
        if result.x is None:
            return None, result
        x = result.x
        ax = matrix @ x
        tol = 1e-5
        ok = (np.all(x >= lo - tol) and np.all(x <= hi + tol) and np.all(ax >= np.array(self.row_lo) - tol)
              and np.all(ax <= np.array(self.row_hi) + tol) and np.all(np.abs(x[integer == 1] - np.round(x[integer == 1])) < tol))
        return (x if ok else None), result


# ------------------------------------------------------------- baseline
def self_use(settings: Settings, points, prices, initial: dict[str, float], *, programs=None, allowance=None) -> list[dict]:
    """Replay measured/forecast flows, optionally under per-system battery commands."""
    systems = settings.active_systems()
    soc = dict(initial)
    used: dict[tuple, float] = defaultdict(float, allowance or {})
    out = []
    for index, (p, price) in enumerate(zip(points, prices)):
        actions = programs(index, soc) if callable(programs) else programs[index] if programs else {}
        h = p['hours']
        load = p['load_kwh']
        per = {}
        imp = exp = 0.0
        for s in systems:
            pv = p['solar_by_system'].get(s.id, 0.0)
            action = actions.get(s.id, {})
            # Force charge feeds the house from the grid, so PV stays available for the battery.
            # Self-use would spend that PV on the house and the planned import would not happen.
            to_load = 0.0 if action.get('mode') == 'force_charge' else min(pv, load, s.ac_kw * h)
            load -= to_load
            per[s.id] = dict(pv=pv, pv_ac=to_load, pv_bat=0.0, dis=0.0, curt=0.0)
        for s in systems:
            d = per[s.id]
            surplus = d['pv'] - d['pv_ac']
            action = actions.get(s.id, {})
            if action.get('mode') == 'export_priority':
                priority = min(surplus, max(0, s.ac_kw * h - d['pv_ac']), max(0, settings.site.export_kw * h - exp))
                exp += priority
                d['pv_ac'] += priority
                surplus -= priority
            if s.battery:
                b = s.battery
                eta = math.sqrt(b.round_trip_efficiency)
                room = max(0.0, (b.max_soc_pct / 100 * b.capacity_kwh - soc[s.id]) / eta)
                d['pv_bat'] = min(surplus, b.charge_kw * h, room,
                                  max(0, s.ac_kw * h - d['pv_ac']) if s.coupling == 'ac' else surplus)
                soc[s.id] += d['pv_bat'] * eta
                surplus -= d['pv_bat']
            ac_room = s.ac_kw * h - d['pv_ac'] - (d['pv_bat'] if s.coupling == 'ac' else 0)
            out_kwh = min(surplus, max(0.0, ac_room), max(0.0, settings.site.export_kw * h - exp))
            exp += out_kwh
            d['pv_ac'] += out_kwh
            d['curt'] = surplus - out_kwh
        for s in systems:
            action = actions.get(s.id, {})
            mode = action.get('mode', 'self_use')
            if not s.battery or mode in ('hold', 'force_charge'):
                continue
            b = s.battery
            eta = math.sqrt(b.round_trip_efficiency)
            d = per[s.id]
            floor = b.inverter_floor_pct()
            if mode == 'force_discharge':
                floor = max(b.reserve_pct, action.get('target_soc') or floor, action.get('min_soc') or floor)
            available = max(0.0, (soc[s.id] - floor / 100 * b.capacity_kwh) * eta)
            demand = load
            if mode == 'force_discharge':
                demand = min(action['power_kw'] * h, load + max(0, settings.site.export_kw * h - exp))
            ac_room = s.ac_kw * h - d['pv_ac'] - (d['pv_bat'] if s.coupling == 'ac' else 0)
            d['dis'] = min(demand, b.discharge_kw * h, available, max(0.0, ac_room)) if not d['pv_bat'] else 0
            soc[s.id] -= d['dis'] / eta
            exp += max(0, d['dis'] - load)
            load = max(0, load - d['dis'])
        imp = load
        for s in systems:
            action = actions.get(s.id, {})
            if action.get('mode') != 'force_charge' or not s.battery:
                continue
            d, b = per[s.id], s.battery
            eta = math.sqrt(b.round_trip_efficiency)
            target = min(b.max_soc_pct, action.get('target_soc') or b.max_soc_pct)
            charge = max(0, min((target / 100 * b.capacity_kwh - soc[s.id]) / eta,
                                b.charge_kw * h - d['pv_bat'], action['power_kw'] * h,
                                settings.site.grid_import_kw * h - imp + exp))
            soc[s.id] += charge * eta
            imp += charge
        offset = min(imp, exp)
        imp -= offset
        exp -= offset
        cost = _tiered(price['imports'], imp, used) - _tiered(price['exports'], exp, used, export=True)
        out.append(dict(import_kwh=imp, export_kwh=exp, cost=cost, curtailed=sum(d['curt'] for d in per.values()),
                        soc=dict(soc), systems=per))
    return out


def discharge_wear(settings, flows):
    return sum(row['systems'][s.id]['dis'] * s.battery.wear_cents_per_kwh / 100
               for s in settings.active_systems() if s.battery for row in flows)


def _tiered(tiers, amount, used, export=False):
    """Cost of an amount through allowance tiers, consuming the allowance (baseline only)."""
    total = 0.0
    for tier in tiers:
        take = amount
        if tier['group'] is not None:
            take = min(amount, max(0.0, tier.get('limit', math.inf) - used[tier['group']]))
            used[tier['group']] += take
        total += take * tier['rate']
        amount -= take
        if amount <= EPS:
            break
    return total


# --------------------------------------------------------------- planner
def free_charge_limits(settings, points, prices, baseline):
    """Mark zero-price blocks covered even at full site import, including cloudy hours."""
    maximum_import = defaultdict(float)
    for point, price in zip(points, prices):
        tier = price['imports'][0]
        if tier['group']:
            maximum_import[tier['group']] += settings.site.grid_import_kw * point['hours']
    for price in prices:
        tier = price['imports'][0]
        price['free_top_up'] = price['buy'] == 0 and (
            not tier['group'] or maximum_import[tier['group']] <= tier['limit'] + EPS)

    # For a single DC hybrid, work backwards from each buffered cutoff. Only
    # defer charging if the remaining free slots can recover the energy.
    systems = settings.active_systems()
    if len(systems) != 1 or systems[0].coupling != 'dc' or not systems[0].battery:
        return
    system = systems[0]
    battery = system.battery
    remaining = 0.0
    short = None
    for point, price, ordinary in reversed(list(zip(points, prices, baseline))):
        if not price['free_top_up'] or not point['charge_allowed']:
            remaining = 0.0
            short = None
            continue
        if short is None:
            short = ordinary['soc'][system.id] < battery.capacity_kwh * (battery.max_soc_pct - 1) / 100
        if not short:
            continue
        h = point['hours']
        pv = point['solar_by_system'].get(system.id, 0)
        available = max(0, pv + settings.site.grid_import_kw * h - point['load_kwh'])
        limit = min(battery.charge_kw * h, available)
        price['free_charge_limit'] = limit
        price['free_charge_later'] = remaining
        remaining += limit * math.sqrt(battery.round_trip_efficiency)


def plan(db: Database, settings: Settings, forecast_id: int, points: list[dict], forecast_model: dict,
         now: datetime | None = None, initial: dict[str, float] | None = None, overrides: list[dict] | None = None,
         store: bool = True) -> dict:
    now = now or utcnow()
    systems = settings.active_systems()
    points = split_points(settings, points)
    prices = price_points(settings, points)
    overnight = overnight_need(points, settings)
    house = house_reserves(points, prices, settings)
    battery_capacity = settings.battery_kwh()
    capacity = battery_capacity or 1
    used = allowance_used(db, settings, now)
    if overrides is None:
        overrides = db.rows('SELECT * FROM overrides WHERE cancelled_at IS NULL AND starts<=? AND expires>?', (stamp(now), stamp(now)))
    hold = any(o['kind'] == 'hold' for o in overrides)
    no_battery_export = any(o['kind'] == 'no_battery_export' for o in overrides)
    data = lambda o: o['data'] if isinstance(o['data'], dict) else json.loads(o['data'] or '{}')
    reserve_boost = max((float(data(o).get('pct', 0)) for o in overrides if o['kind'] == 'reserve'), default=0.0)

    # Initial stored energy (kWh) per battery from fresh telemetry; never invented.
    telemetry_fresh = True
    if initial is None:
        initial = {}
        for s in systems:
            if not s.battery:
                continue
            latest = db.latest_system(s.id)
            fresh = bool(latest and latest['soc'] is not None and now - datetime.fromisoformat(latest['ts']) < timedelta(minutes=20))
            telemetry_fresh &= fresh
            # Unknown state: assume only the reserve is stored (cautious, never invents energy).
            initial[s.id] = s.battery.capacity_kwh * (latest['soc'] if fresh else s.battery.reserve_pct) / 100

    allowance_limits = {}
    for price in prices:
        for tier in price['imports'] + price['exports']:
            if tier['group'] is not None:
                day, plan_id, index = tier['group']
                tariff = next(t for t in settings.tariffs if t.id == plan_id)
                limit = max(0.0, tariff.allowances[index].kwh_per_day - used.get(tier['group'], 0.0))
                allowance_limits[tier['group']] = limit
                tier['limit'] = limit

    baseline = self_use(settings, points, prices, initial, allowance=used)
    free_charge_limits(settings, points, prices, baseline)
    final = [p['buy'] for p, pt in zip(prices, points) if pt['lead_minutes'] >= max(0, (points[-1]['lead_minutes'] - 24 * 60))]
    terminal_value = settings.forecast.terminal_value_factor * float(np.quantile(final, 0.2)) if final else 0.0

    m = Model()
    early_storage = {}
    idx: list[dict] = []
    groups: dict[tuple, list[int]] = defaultdict(list)
    previous_soc: dict[str, int | None] = {s.id: None for s in systems}
    for i, (p, price) in enumerate(zip(points, prices)):
        h = p['hours']
        v: dict = {'imp': [], 'exp': [], 'sys': {}}
        for tier in price['imports']:
            j = m.var(cost=tier['rate'], hi=settings.site.grid_import_kw * h)
            v['imp'].append(j)
            if tier['group'] is not None:
                groups[('imp',) + tier['group']].append(j)
        for tier in price['exports']:
            j = m.var(cost=-tier['rate'], hi=settings.site.export_kw * h)
            v['exp'].append(j)
            if tier['group'] is not None:
                groups[('exp',) + tier['group']].append(j)
        y_import = m.var(lo=0, hi=1, integer=True)
        night = overnight[i]
        sale = None
        if (battery_capacity and p['export_allowed'] and night is not None and not no_battery_export
                and not p.get('ev_charging') and p['ev_kwh'] <= .1 * h):
            sale = m.var(integer=True, hi=1)
        m.add({**{j: 1 for j in v['imp']}, y_import: -settings.site.grid_import_kw * h}, hi=0)
        m.add({**{j: 1 for j in v['exp']}, y_import: settings.site.export_kw * h}, hi=settings.site.export_kw * h)
        balance = {**{j: 1 for j in v['imp']}, **{j: -1 for j in v['exp']}}
        pv_ac_all = []
        for s in systems:
            pv = max(0.0, p['solar_by_system'].get(s.id, 0.0))
            sv = {}
            sv['pv_ac'] = m.var(hi=pv)
            # Clipped solar has no artificial monetary cost. Its value comes
            # only from useful storage, avoided imports or actual export credit.
            sv['curt'] = m.var(hi=pv)
            pv_ac_all.append(sv['pv_ac'])
            balance[sv['pv_ac']] = 1
            output = {sv['pv_ac']: 1}
            if s.battery:
                b = s.battery
                eta = math.sqrt(b.round_trip_efficiency)
                floor = b.capacity_kwh * max(b.reserve_pct, reserve_boost) / 100
                ceiling = b.capacity_kwh * b.max_soc_pct / 100
                start = initial.get(s.id, floor)
                sv['pv_bat'] = m.var(hi=pv)
                # Grid top-up shares the DC charge limit with PV. It is not capped
                # by the PV-to-AC rating; the house import is a separate flow.
                grid_limit = min(b.charge_kw, s.ac_kw) if s.coupling == 'ac' else b.charge_kw
                sv['grid_bat'] = m.var(hi=grid_limit * h if p['charge_allowed'] else 0)
                if house[i] is not None:
                    demand, uncertainty = house[i]
                    margin = min(settings.forecast.overnight_buffer_pct / 100, uncertainty / (capacity * eta))
                    sv['house_floor_pct'] = max(b.reserve_pct, reserve_boost) + 100 * (demand / (capacity * eta) + margin)
                sv['dis'] = m.var(cost=b.wear_cents_per_kwh / 100, hi=0 if hold else min(b.discharge_kw, s.ac_kw) * h)
                # Never plan below the current level if already under the floor (no invented energy).
                sv['soc'] = m.var(lo=min(floor, start), hi=max(ceiling, start))
                if 'free_charge_limit' in price:
                    # Allow one percentage point for whole-percent device resolution.
                    required = ceiling - .01 * b.capacity_kwh - price['free_charge_later']
                    if required > 0:
                        full_rate = m.var(integer=True, hi=1)
                        m.add({sv['soc']: 1, full_rate: required}, lo=required)
                        m.add({sv['pv_bat']: 1, sv['grid_bat']: 1,
                               full_rate: -price['free_charge_limit']}, lo=0)
                # Weight elapsed hours, not the number of tariff-split intervals.
                early_storage[sv['soc']] = -h * math.exp(-p['lead_minutes'] / (24 * 60))
                y = m.var(lo=0, hi=1, integer=True)
                m.add({sv['pv_bat']: 1, sv['grid_bat']: 1, y: -b.charge_kw * h}, hi=0)
                m.add({sv['dis']: 1, y: b.discharge_kw * h}, hi=b.discharge_kw * h)
                max_discharge = min(s.ac_kw, b.discharge_kw) * h
                with_export = {sv['dis']: 1, y_import: -max_discharge}
                if sale is not None:
                    with_export[sale] = -max_discharge
                    expected, uncertainty, _ = night
                    # Share the net household load by battery capacity and convert it to stored energy.
                    extra = expected / (capacity * eta)
                    extra += min(settings.forecast.overnight_buffer_pct / 100, uncertainty / (capacity * eta))
                    export_floor = floor + extra * b.capacity_kwh
                    sv['export_floor_pct'] = export_floor / b.capacity_kwh * 100
                    m.add({sv['soc']: 1, sale: -export_floor}, lo=0)
                m.add(with_export, hi=0)
                balance[sv['dis']] = 1
                balance[sv['grid_bat']] = -1
                output[sv['dis']] = 1
                if s.coupling == 'ac':
                    output[sv['pv_bat']] = 1
                soc_terms = {sv['soc']: 1, sv['pv_bat']: -eta, sv['grid_bat']: -eta, sv['dis']: 1 / eta}
                if previous_soc[s.id] is None:
                    m.add(soc_terms, start, start)
                else:
                    soc_terms[previous_soc[s.id]] = -1
                    m.add(soc_terms, 0, 0)
                previous_soc[s.id] = sv['soc']
                m.add({sv['pv_ac']: 1, sv['pv_bat']: 1, sv['curt']: 1}, pv, pv)
            else:
                m.add({sv['pv_ac']: 1, sv['curt']: 1}, pv, pv)
            m.add(output, hi=s.ac_kw * h)
            v['sys'][s.id] = sv
        m.add(balance, p['load_kwh'], p['load_kwh'])
        if no_battery_export:
            m.add({**{j: 1 for j in v['exp']}, **{j: -1 for j in pv_ac_all}}, hi=0)
        idx.append(v)

    for key, members in groups.items():
        m.add({j: 1 for j in members}, hi=allowance_limits[key[1:]])
    for s in systems:
        if s.battery and previous_soc[s.id] is not None:
            eta = math.sqrt(s.battery.round_trip_efficiency)
            m.cost[previous_soc[s.id]] -= terminal_value * eta

    began = time.monotonic()
    x, result = m.solve()
    financial_cost = np.array(m.cost)
    primary_value = float(financial_cost @ x) if x is not None else None
    early_fill_applied = False
    if x is not None and early_storage:
        # Preserve the best verified monetary result. A clipped kWh must never
        # outweigh a real cent, nor may an early-fill preference spend export income.
        m.add({i: value for i, value in enumerate(financial_cost) if value},
              hi=primary_value + ECONOMIC_TOLERANCE_AUD)
        m.cost = [early_storage.get(i, 0.0) for i in range(len(m.cost))]
        remaining = 10 - (time.monotonic() - began)
        if remaining > .1:
            earlier, _ = m.solve(seconds=remaining, relative_gap=1e-6)
            if earlier is not None and float(financial_cost @ earlier) <= primary_value + ECONOMIC_TOLERANCE_AUD + 1e-7:
                x = earlier
                early_fill_applied = True
        m.cost = financial_cost.tolist()
    solve_seconds = round(time.monotonic() - began, 3)
    intervals = []
    if x is not None:
        x = np.maximum(x, 0)
        # The AC bus permits an equivalent PV -> AC -> battery circulation.
        # Canonicalise it to direct PV charging before deriving hardware commands.
        # SOC, net meter flows and every monetary term remain unchanged.
        for v in idx:
            for sv in v['sys'].values():
                if 'grid_bat' in sv:
                    transfer = min(x[sv['pv_ac']], x[sv['grid_bat']])
                    x[sv['pv_ac']] -= transfer
                    x[sv['grid_bat']] -= transfer
                    x[sv['pv_bat']] += transfer
        for p, price, v, base, night in zip(points, prices, idx, baseline, overnight):
            imp = float(sum(x[j] for j in v['imp']))
            exp = float(sum(x[j] for j in v['exp']))
            cost = float(sum(x[j] * m.cost[j] for j in v['imp'] + v['exp']))
            per = {}
            for s in systems:
                sv = v['sys'][s.id]
                g = lambda k: float(x[sv[k]]) if k in sv else 0.0
                per[s.id] = dict(pv_ac=g('pv_ac'), pv_bat=g('pv_bat'), grid_bat=g('grid_bat'), dis=g('dis'), curt=g('curt'),
                                 soc_kwh=g('soc'), soc_pct=g('soc') / s.battery.capacity_kwh * 100 if s.battery else None,
                                 export_floor_pct=sv.get('export_floor_pct'), house_floor_pct=sv.get('house_floor_pct'))
            intervals.append(dict(p=p, price=price, imp=imp, exp=exp, cost=cost, systems=per, base=base,
                                  overnight_ev_kwh=night.planned_ev_kwh if night else 0.0))
        solver = 'HiGHS MILP'
    else:
        for p, price, base in zip(points, prices, baseline):
            per = {sid: dict(pv_ac=d['pv_ac'], pv_bat=d['pv_bat'], grid_bat=0.0, dis=d['dis'], curt=d['curt'],
                             soc_kwh=base['soc'].get(sid, 0.0),
                             soc_pct=base['soc'][sid] / next(s for s in systems if s.id == sid).battery.capacity_kwh * 100 if sid in base['soc'] else None)
                   for sid, d in base['systems'].items()}
            intervals.append(dict(p=p, price=price, imp=base['import_kwh'], exp=base['export_kwh'], cost=base['cost'], systems=per, base=base))
        solver = 'self-use fallback'

    label_actions(settings, intervals, owner_hold=hold)
    end_plan = sum(intervals[-1]['systems'][s.id]['soc_kwh'] for s in systems if s.battery) if intervals else 0
    end_base = sum(baseline[-1]['soc'].values()) if baseline else 0
    plan_cash = sum(r['cost'] for r in intervals)
    base_cash = sum(b['cost'] for b in baseline)
    wear = sum(r['systems'][s.id]['dis'] * s.battery.wear_cents_per_kwh / 100
               for r in intervals for s in systems if s.battery)
    stored_value = terminal_value * (end_plan - end_base)
    first_day = [r for r in intervals if r['p']['lead_minutes'] < 24 * 60]
    # Credit (or charge) the difference in stored energy at the 24 h mark, as for the full horizon,
    # so a plan that ends the day fuller than self-use isn't shown as a loss.
    day_end_gap = 0.0
    if first_day:
        last = first_day[-1]
        day_end_gap = (sum(last['systems'][s.id]['soc_kwh'] for s in systems if s.battery) - sum(last['base']['soc'].values()))
    summary = dict(
        solver=solver, solver_status=int(result.status), solver_message=str(result.message)[:200], solve_seconds=solve_seconds,
        objective='import cost − export credit + battery wear − value of energy left at horizon end',
        early_fill_applied=early_fill_applied, economic_tolerance_aud=ECONOMIC_TOLERANCE_AUD,
        financial_objective_aud=float(financial_cost @ x) if x is not None else None,
        plan_cash_aud=plan_cash, baseline_cash_aud=base_cash, wear_aud=float(wear),
        end_stored_kwh=end_plan, baseline_end_stored_kwh=end_base, terminal_value_per_kwh=terminal_value,
        modelled_saving_aud=base_cash - plan_cash + stored_value,
        modelled_saving_24h_aud=sum(b['base']['cost'] for b in first_day) - sum(r['cost'] for r in first_day) + terminal_value * day_end_gap,
        curtailed_kwh=sum(sum(d['curt'] for d in r['systems'].values()) for r in intervals),
        baseline_curtailed_kwh=sum(b['curtailed'] for b in baseline),
        import_kwh=sum(r['imp'] for r in intervals), export_kwh=sum(r['exp'] for r in intervals),
        allowance_used=[dict(day=k[0], plan=k[1], index=k[2], used_kwh=v) for k, v in used.items()],
        allowance_remaining=[dict(day=k[0], plan=k[1], index=k[2], kwh=v) for k, v in allowance_limits.items()],
        dispatch_policy=dispatch_policy(settings), telemetry_fresh=telemetry_fresh, initial_soc_pct=sum(initial.values()) / capacity * 100 if initial else None,
        action=intervals[0]['action'] if intervals else 'self_use', reason=intervals[0]['reason'] if intervals else '',
        overrides=[o['kind'] for o in overrides], confidence=forecast_model.get('confidence'),
        limitations=['Savings are modelled against a simulated self-use baseline on the same forecast, not measured.',
                     'Forecast error, device behaviour and tariff interpretation can all differ from reality.'])
    inputs = dict(settings=settings.model_dump(), initial_kwh=initial, forecast_id=forecast_id, forecast=forecast_model,
                  overrides=[{k: o.get(k) for k in ('id', 'kind', 'data', 'expires')} for o in overrides], used=summary['allowance_used'])
    digest = hashlib.sha256(encode(inputs).encode()).hexdigest()
    plan_id = plan_at(settings.tariffs, now).id
    if not store:  # backtests and what-if runs
        return dict(id=None, created_at=stamp(now), summary=summary, intervals=[flatten(r) for r in intervals])
    with db.connect() as c:
        decision_id = c.execute('INSERT INTO decisions(created_at, version, forecast_id, mode, tariff_id, input_hash, inputs, summary) '
                                'VALUES(?,?,?,?,?,?,?,?)', (stamp(now), VERSION, forecast_id, settings.mode, plan_id, digest,
                                                            encode(inputs), encode(summary))).lastrowid
        c.executemany('INSERT INTO decision_intervals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', [
            (decision_id, r['p']['ts'], r['p']['hours'], r['action'], r['fox_mode'], r['p']['load_kwh'], r['p']['solar_kwh'],
             sum(d['pv_ac'] for d in r['systems'].values()), sum(d['pv_bat'] for d in r['systems'].values()),
             sum(d['grid_bat'] for d in r['systems'].values()), sum(d['dis'] for d in r['systems'].values()),
             r['imp'], r['exp'], sum(d['curt'] for d in r['systems'].values()), r['soc_pct'],
             r['price']['buy'], r['price']['sell'], r['cost'], sum(r['base']['soc'].values()) / capacity * 100,
             r['base']['cost'], r['base']['curtailed'], r['reason'], encode(r['systems']))
            for r in intervals])
    return dict(id=decision_id, created_at=stamp(now), summary=summary, intervals=[flatten(r) for r in intervals])


def flatten(r: dict) -> dict:
    p = r['p']
    return dict(ts=p['ts'], hours=p['hours'], action=r['action'], commands=r['commands'], reason=r['reason'],
                load_kwh=p['load_kwh'], house_kwh=p['house_kwh'], ev_kwh=p['ev_kwh'], solar_kwh=p['solar_kwh'],
                solar_p10=p['solar_p10'], solar_p90=p['solar_p90'], house_p10=p['house_p10'], house_p90=p['house_p90'],
                temperature=p['temperature'], import_kwh=r['imp'], export_kwh=r['exp'], cost=r['cost'],
                buy=r['price']['buy'], sell=r['price']['sell'], period=r['price']['label'], plan=r['price']['plan_name'],
                soc_pct=r['soc_pct'], baseline_soc_pct=r.get('baseline_soc_pct'), baseline_cost=r['base']['cost'],
                curtailed_kwh=sum(d['curt'] for d in r['systems'].values()), baseline_curtailed_kwh=r['base']['curtailed'],
                charge_kwh=sum(d['pv_bat'] + d['grid_bat'] for d in r['systems'].values()),
                grid_charge_kwh=sum(d['grid_bat'] for d in r['systems'].values()),
                discharge_kwh=sum(d['dis'] for d in r['systems'].values()), systems=r['systems'])


# ------------------------------------------------------------ explanations
def label_actions(settings: Settings, intervals: list[dict], *, owner_hold=False):
    """Turn each interval's solution into vendor-neutral commands and a plain reason."""
    systems = settings.active_systems()
    capacity = settings.battery_kwh() or 1
    for i, r in enumerate(intervals):
        unlimited_free = r['price'].get('free_top_up', r['price']['buy'] == 0)
        h = r['p']['hours']
        commands = {}
        ac_charge = sum(d['grid_bat'] for d in r['systems'].values())
        grid_share = min(1.0, max(0.0, r['imp']) / ac_charge) if ac_charge > EPS else 0.0
        pv_to_grid = sum(d['pv_ac'] for d in r['systems'].values())
        battery_export = r['exp'] > 0.05 * h and r['exp'] > pv_to_grid - r['p']['load_kwh'] + 0.05 * h
        for s in systems:
            d = r['systems'][s.id]
            if not s.battery:
                continue
            b = s.battery
            room = b.capacity_kwh * b.max_soc_pct / 100 - d['soc_kwh']
            grid_charge = d['grid_bat'] * grid_share
            # House on the grid while PV charges the battery. Hold/self-use cannot do this:
            # the inverter would serve the house from PV and leave the import unused.
            solar_for_battery = (r['p'].get('charge_allowed', True) and r['imp'] > 0.1 * h and d['dis'] < 0.02 * h
                                 and d['pv_bat'] > 0.1 * h and d['pv_ac'] + 0.05 * h < r['p']['load_kwh'])
            # The planning reserve is a target, not a level to sell through. Near it,
            # cover the house and keep the margin for a forecast that was too low.
            start_kwh = d['soc_kwh'] - (d['pv_bat'] + d['grid_bat']) * math.sqrt(b.round_trip_efficiency)
            near_reserve = min(d['soc_pct'], start_kwh * 100 / b.capacity_kwh) <= max(b.reserve_pct + 2, b.inverter_floor_pct() + 3)
            car_charging = r['p'].get('ev_charging', False) or r['p'].get('ev_kwh', 0) > .1 * h
            d['ev_charging'] = car_charging
            if grid_charge > 0.1 * h or solar_for_battery:
                mode = 'force_charge'
            elif (not near_reserve and not car_charging and d['dis'] > 0.1 * h and battery_export and d.get('export_floor_pct') is not None):
                mode = 'force_discharge'
            elif (not near_reserve and not car_charging and r['exp'] > 0.1 * h and room > 0.5
                  and d['pv_bat'] < min(b.charge_kw * h, room) - 0.1 * h):
                mode = 'export_priority'
            elif owner_hold:
                mode = 'hold'
            else:
                mode = 'self_use'
            power = d['dis'] / h if mode == 'force_discharge' else 0.0
            target = round(d['soc_pct'], 1)
            if mode == 'force_charge':
                power = min(grid_charge / h, b.charge_kw)
                if unlimited_free:
                    power = min(b.charge_kw, s.ac_kw) if s.coupling == 'ac' else b.charge_kw
                    target = b.max_soc_pct
                power = math.floor(power * 100 + EPS) / 100
            elif mode == 'hold':
                target = None  # Only a measured level can authorise an owner hold.
            if mode == 'force_discharge':
                target = max(target, math.ceil(d['export_floor_pct'] * 10 - EPS) / 10)
            commands[s.id] = dict(mode=mode, power_kw=round(power, 2), target_soc=target)
            d['command'] = commands[s.id]  # stored with the decision; control.py executes exactly this
        # The command limits grid top-up. PV adds to it on the DC bus.
        # Share remaining connection capacity after house and EV demand.
        if unlimited_free:
            charging = [c for c in commands.values() if c['mode'] == 'force_charge']
            total = sum(c['power_kw'] for c in charging)
            high_load = r['p'].get('house_p90', 0) + r['p'].get('ev_kwh', 0)
            headroom = max(0, settings.site.grid_import_kw - max(r['p']['load_kwh'], high_load) / h)
            if total > headroom:
                for command in charging:
                    command['power_kw'] = math.floor(command['power_kw'] * headroom / total * 100 + EPS) / 100
        order = ['force_charge', 'force_discharge', 'export_priority', 'hold', 'self_use']
        action = min((c['mode'] for c in commands.values()), key=order.index, default='self_use')
        r['action'] = action
        r['commands'] = commands
        r['fox_mode'] = {'force_charge': 'ForceCharge', 'force_discharge': 'ForceDischarge', 'export_priority': 'Feedin',
                         'hold': 'SelfUse(min SoC)', 'self_use': 'SelfUse'}[action]
        stored = sum(d['soc_kwh'] for d in r['systems'].values())
        r['soc_pct'] = stored / capacity * 100
        r['baseline_soc_pct'] = sum(r['base']['soc'].values()) / capacity * 100
        r['reason'] = explain(settings, intervals, i, action)


def _cents(rate):
    return f'{rate * 100:.1f}c'


def explain(settings: Settings, intervals: list[dict], i: int, action: str) -> str:
    r = intervals[i]
    price = r['price']
    later = intervals[i + 1:i + 49]
    if action == 'force_charge':
        uses = [x for x in later if sum(d['dis'] for d in x['systems'].values()) > 0.05]
        target = max(uses, key=lambda x: max(x['price']['buy'], x['price']['sell']), default=None)
        tail = (f" Stored energy is worth about {_cents(max(target['price']['buy'], target['price']['sell']))} "
                f"in the {target['price']['label'].lower()} period.") if target else ''
        free = ' (free allowance)' if r['price']['imports'][0]['group'] and r['price']['buy'] == 0 else ''
        grid_kwh = sum(d.get('grid_bat', 0.0) for d in r['systems'].values())
        if grid_kwh <= 0.1 * r['p']['hours']:
            return (f"Run the house from the grid at {_cents(price['buy'])}{free} during {price['label'].lower()} "
                    f"so solar stays in the battery.{tail}")
        return f"Charge from the grid at {_cents(price['buy'])}{free} during {price['label'].lower()}.{tail}"
    if action == 'force_discharge':
        refill = min((x['price']['buy'] for x in later), default=price['buy'])
        floors = [d['export_floor_pct'] for sid, d in r['systems'].items()
                  if r['commands'].get(sid, {}).get('mode') == 'force_discharge']
        reserve = ' / '.join(f'{floor:.1f}%' for floor in floors)
        demand = 'household use and planned EV charging' if r.get('overnight_ev_kwh', 0) > EPS else 'household use'
        return (f"Export battery energy at {_cents(price['sell'])}. Keep at least {reserve} for the minimum "
                f"reserve and forecast {demand} until buying power is cheaper than this export. "
                f"Cheapest refill ahead is {_cents(refill)}.")
    if action == 'export_priority':
        return (f"Export solar at {_cents(price['sell'])} instead of storing it now; "
                'the financial plan accounts for later charging, export limits and battery wear. '
                'Battery headroom is retained only when it improves that result.')
    if action == 'hold':
        return 'Keep the current battery level for the requested hold.'
    if r['p'].get('planned_ev_kwh', 0) > EPS:
        return 'Normal self-use includes the EV charge you have planned for this time.'
    if r['exp'] > 0.05 and sum(d['curt'] for d in r['systems'].values()) > 0.05:
        return 'Battery full and inverter at its AC limit: some solar is unavoidably curtailed.'
    return 'Normal self-use: solar to the home first, then the battery, then the grid.'
