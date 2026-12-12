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


def _rates(settings: Settings, at: datetime) -> tuple[float, float]:
    plan = plan_at(settings.tariffs, at)
    period = plan.period_at(at.astimezone(settings.zone))
    return period.import_rate, period.export_rate


def overnight_need(points: list[dict], settings: Settings) -> list[OvernightNeed | None]:
    """Net demand to keep before selling battery energy, until buying it back is cheaper.

    The horizon is not a fixed 6 am. It runs until the next interval whose import
    price, after round-trip loss, is no higher than the export price available now.
    Selling at 15c and buying the same energy back at 27c before the free window
    is not treated as spare.
    """
    batteries = [s.battery for s in settings.active_systems() if s.battery]
    eta = min(b.round_trip_efficiency for b in batteries) ** 0.5 if batteries else 0.9
    ac_limits = {s.id: s.ac_kw for s in settings.active_systems()}
    buys, sells = [], []
    for p in points:
        buy, sell = _rates(settings, datetime.fromisoformat(p['ts']))
        buys.append(buy)
        sells.append(sell)
    need: list[OvernightNeed | None] = [None] * len(points)
    for i in range(len(points)):
        if i + 1 >= len(points):
            continue
        # Replacement costs import/eta stored-kWh per exported kWh. Keep the
        # battery while that is more expensive than the sale.
        threshold = sells[i] * eta
        energy = uncertainty = planned_ev = 0.0
        for j in range(i + 1, len(points)):
            if buys[j] <= threshold + 1e-9:
                break
            pj = points[j]
            solar = sum(min(kwh, ac_limits[sid] * pj['hours']) for sid, kwh in pj['solar_by_system'].items() if sid in ac_limits)
            ev = pj.get('planned_ev_kwh', 0)
            central = max(0.0, pj['house_kwh'] + ev - solar)
            upper = max(0.0, pj['house_p90'] + ev - solar)
            energy += central
            uncertainty += 0.5 * max(0.0, upper - central)
            planned_ev += ev
        need[i] = OvernightNeed(energy, uncertainty, planned_ev)
    return need
