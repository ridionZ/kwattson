"""Tariff boundaries and overnight energy to retain before selling battery power."""
from datetime import datetime, timedelta
from typing import NamedTuple

from .config import Settings, UTC, stamp
from .tariffs import plan_at


def split_points(settings: Settings, points: list[dict]) -> list[dict]:
    """Keep the real tariff at the edges and restrict battery actions separately."""
    start = datetime.fromisoformat(points[0]['ts']).astimezone(UTC)
    end = datetime.fromisoformat(points[-1]['ts']) + timedelta(hours=points[-1]['hours'])
    buffer = timedelta(minutes=settings.forecast.tariff_buffer_minutes)
    scan_start, scan_end = start - buffer, end + buffer
    boundary = scan_start.replace(minute=scan_start.minute // 5 * 5, second=0, microsecond=0)
    candidates = set()
    while boundary <= scan_end:
        candidates.add(boundary)
        boundary += timedelta(minutes=5)
    candidates.update(at for t in settings.tariffs if t.status == 'active'
                      and (at := t.start()) is not None and scan_start <= at <= scan_end)

    def tariff(at):
        plan = plan_at(settings.tariffs, at)
        return plan.id, plan.period_at(at.astimezone(settings.zone))

    edges = []
    charge_blocks, export_blocks = [], []
    for at in sorted(candidates):
        local = at.astimezone(settings.zone)
        if (local.hour, local.minute, local.second, local.microsecond) == (6, 0, 0, 0):
            edges.append(at)
        before, after = tariff(at - timedelta(microseconds=1)), tariff(at)
        if before == after:
            continue
        edges.append(at)
        for old, new, blocks in ((before[1].import_rate, after[1].import_rate, charge_blocks),
                                 (-before[1].export_rate, -after[1].export_rate, export_blocks)):
            if not buffer or old == new:
                continue
            block = (at, at + buffer) if new < old else (at - buffer, at)
            blocks.append(block)
            edges.extend(block)
    edges = sorted(set(edges))
    result = []
    energy_keys = ('house_kwh', 'house_p10', 'house_p90', 'ev_kwh', 'load_kwh', 'solar_kwh', 'solar_p10', 'solar_p90')
    for p in points:
        at = datetime.fromisoformat(p['ts'])
        stop = at + timedelta(hours=p['hours'])
        bounds = [at, *(edge for edge in edges if at < edge < stop), stop]
        for a, b in zip(bounds, bounds[1:]):
            h = (b - a).total_seconds() / 3600
            fraction = h / p['hours']
            point = {**p, **{key: p[key] * fraction for key in energy_keys},
                     'planned_ev_kwh': p.get('planned_ev_kwh', 0) * fraction,
                     'ts': stamp(a), 'hours': h, 'lead_minutes': int((a - start).total_seconds() // 60),
                     'solar_by_system': {k: v * fraction for k, v in p['solar_by_system'].items()},
                     'charge_allowed': not any(lo <= a < hi for lo, hi in charge_blocks),
                     'export_allowed': not any(lo <= a < hi for lo, hi in export_blocks)}
            result.append(point)
    return result


class OvernightNeed(NamedTuple):
    energy_kwh: float
    uncertainty_kwh: float
    planned_ev_kwh: float


def usable_solar(point, ac_limits):
    """Do not fund discretionary discharge with an optimistic PV uplift."""
    ac = sum(min(kwh, ac_limits[sid] * point['hours'])
             for sid, kwh in point['solar_by_system'].items() if sid in ac_limits)
    return min(ac, point['solar_kwh'])


def house_reserves(points, prices, settings):
    """House energy required from the start of each slot until free power returns."""
    limits = {s.id: s.ac_kw for s in settings.active_systems()}
    result = [None] * len(points)
    expected = uncertainty = 0.0
    has_free = any(p.import_rate <= 0 for t in settings.tariffs if t.status == 'active' for p in t.periods)
    covered = not has_free
    for i in reversed(range(len(points))):
        point = points[i]
        if prices[i]['buy'] <= 0:
            expected = uncertainty = 0.0
            covered = True
        else:
            pv = usable_solar(point, limits)
            demand = max(0, point['house_kwh'] - pv)
            expected += demand
            uncertainty += .5 * max(0, point['house_p90'] - pv - demand)
        if covered:
            result[i] = (expected, uncertainty)
    return result


def overnight_need(points, prices, settings: Settings) -> list[OvernightNeed | None]:
    """Reserve future demand up to the first economical refill for each sale price."""
    systems = settings.active_systems()
    efficiency = min((s.battery.round_trip_efficiency for s in systems if s.battery), default=.9)
    limits = {s.id: s.ac_kw for s in systems}
    # Track a running total for each distinct export rate. A cheap slot clears
    # that rate's total for all earlier sales. Count each slot's demand only once.
    zero = OvernightNeed(0., 0., 0.)
    future = dict.fromkeys((price['sell'] for price in prices), zero)
    result = [None] * len(points)
    for i in reversed(range(len(points))):
        point, price = points[i], prices[i]
        if i + 1 < len(points):
            result[i] = future[price['sell']]
        solar = usable_solar(point, limits)
        ev = max(point.get('planned_ev_kwh', 0), point['ev_kwh'])
        demand = max(0., point['house_kwh'] + ev - solar)
        margin = .5 * max(0., point['house_p90'] + ev - solar - demand)
        for sell, need in future.items():
            if price['buy'] <= sell * efficiency + 1e-9:
                future[sell] = zero
            else:
                future[sell] = OvernightNeed(need.energy_kwh + demand, need.uncertainty_kwh + margin,
                                             need.planned_ev_kwh + ev)
    return result
