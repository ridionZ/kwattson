"""Vendor-neutral daily battery schedules built from the adopted plan."""
import math
from dataclasses import replace
from datetime import datetime, timedelta

from .config import stamp
from .plugins.base import BatteryCommand


def bounded_action(row, system_id):
    """Automatic grid-charge power cannot exceed the interval's net import budget.

    A force-charge step whose only grid flow is the house (no extra battery
    charging) must stay force-charge. Self-use would spend the solar on the
    house and the planned import would never happen. Zero-import steps are
    still rewritten, so a circulation artefact cannot authorise grid charging.
    """
    systems = row.get('systems') or {}
    action = (systems.get(system_id) or {}).get('command') or {'mode': 'self_use', 'power_kw': 0}
    if action['mode'] != 'force_charge':
        return action
    # Free top-up may use spare site capacity when actual PV falls short.
    if (row.get('buy_rate') == 0 and (action.get('power_kw') or 0) > .1
            and (row.get('import_kwh') or 0) > .1 * row['hours']):
        return action
    budget = max(0, row.get('import_kwh') or 0) / row['hours']
    requested = action.get('power_kw') or 0
    total = sum(max(0, (data.get('command') or {}).get('power_kw') or 0) for data in systems.values()
                if (data.get('command') or {}).get('mode') == 'force_charge')
    power = requested * min(1, budget / total) if total > 0 else 0
    if power > .1:
        return {**action, 'power_kw': power}
    if budget > .1 and requested <= .1:
        return {**action, 'power_kw': 0.0}
    return {'mode': 'self_use', 'power_kw': 0, 'target_soc': None}


def build(settings, system, rows, now, live_soc=None, *, merge=True):
    end = (now.astimezone(settings.zone) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    # Recurring schedulers express midnight as 23:59; leave that final minute to self-use.
    limit = end - timedelta(minutes=1)
    commands = []
    last_price = None
    for row in rows:
        at = datetime.fromisoformat(row['ts'])
        start = max(at, now.replace(second=0, microsecond=0))
        stop = min(at + timedelta(hours=row['hours']), limit)
        if stop <= start:
            continue
        data = row['systems'].get(system.id) or {}
        action = bounded_action(row, system.id)
        target = action.get('target_soc')
        minimum = target if action['mode'] == 'hold' else data.get('export_floor_pct') if action['mode'] == 'force_discharge' else None
        if action['mode'] == 'hold' and live_soc is not None and (target is None or start <= now < stop):
            minimum = max(minimum or 0, live_soc)
        command = BatteryCommand(action['mode'], start, stop, action.get('power_kw', 0), target,
                                 minimum, row.get('reason', '')[:200])
        price = (row['buy_rate'], row['sell_rate'])
        compatible = commands and commands[-1].mode == command.mode and commands[-1].end == start and price == last_price
        if compatible and command.mode == 'force_charge':
            # A larger paid command must never spill into a cheaper or lower-power step.
            compatible = (commands[-1].power_kw == command.power_kw or
                          price[0] == 0 and command.target_soc == commands[-1].target_soc == system.battery.max_soc_pct)
        if merge and compatible:
            previous = commands[-1]
            # Use the final cutoff for a continuous charge/discharge window. The
            # planner's overnight reserve remains a hard floor for the whole block.
            target = command.target_soc
            if command.mode == 'force_discharge':
                floor = max(previous.min_soc or 0, command.min_soc or 0, system.battery.reserve_pct)
                target = max(target or floor, floor)
                minimum = max(previous.min_soc or 0, command.min_soc or 0) or None
            elif command.mode == 'hold':
                # End-of-interval targets rise while PV charges. That higher
                # number is not a discharge floor for the whole block: using it
                # told the inverter to hold 81% while the battery was still near empty.
                minimum = previous.min_soc
            else:
                minimum = max(previous.min_soc or 0, command.min_soc or 0) or None
            power = min if command.mode == 'force_charge' else max
            commands[-1] = BatteryCommand(command.mode, previous.start, stop,
                                          power(previous.power_kw, command.power_kw), target,
                                          minimum, previous.reason)
        else:
            commands.append(command)
        last_price = price
    return commands, end


def encode_commands(commands):
    return [{**c.__dict__, 'start': stamp(c.start), 'end': stamp(c.end)} for c in commands]


def decode_commands(commands):
    return [BatteryCommand(**{**c, 'start': datetime.fromisoformat(c['start']), 'end': datetime.fromisoformat(c['end'])}) for c in commands]


def current(commands, now):
    return next((c for c in commands if c.start <= now < c.end), None)


def export_deadline(system, live, now, target, power_kw):
    """Limit unattended exports by time, without raising the inverter discharge floor."""
    if not live or not live.get('time_verified') or live.get('fault') or live['soc'] is None or target is None or power_kw <= 0:
        return now
    measured = datetime.fromisoformat(live['ts'])
    if not timedelta(0) <= now - measured <= timedelta(minutes=10):
        return now
    battery = system.battery
    remaining = (live['soc'] - max(target, battery.reserve_pct)) * battery.capacity_kwh / 100
    if remaining <= 0:
        return now
    # Allow one five-minute sample beyond expected crossing. Anchor to the
    # actual reading so repeated polls of old data cannot prolong the export.
    minutes = min(20, 5 + 60 * remaining * math.sqrt(battery.round_trip_efficiency) / power_kw)
    return (measured + timedelta(minutes=minutes)).replace(second=0, microsecond=0)


def supervised_program(commands, system, live, now, previous=None):
    """Arm only the current automatic export, preserving all other daily modes."""
    planned = current(commands, now)
    running = current(previous or [], now)
    exporting = planned and planned.mode == 'force_discharge' and not planned.owner_requested
    if previous and not exporting and (not running or running.mode != 'force_discharge'):
        return previous
    result = []
    for cmd in commands:
        if cmd.end <= now:
            continue
        if cmd.mode != 'force_discharge' or cmd.owner_requested:
            result.append(cmd)
            continue
        start = max(cmd.start, now.replace(second=0, microsecond=0))
        if cmd is planned:
            stop = min(cmd.end, export_deadline(system, live, now, cmd.target_soc, cmd.power_kw))
            if running and running.mode == 'force_discharge' and stop > now:
                # Avoid rewriting the scheduler at every poll.
                if running.end <= stop and (running.end == stop or running.end > now + timedelta(minutes=5)):
                    return previous
            if stop > now:
                result.append(replace(cmd, start=start, end=stop))
                start = stop
            elif previous and running and running.mode == 'self_use':
                return previous
        if start < cmd.end:
            result.append(BatteryCommand('self_use', start, cmd.end, reason='Awaiting a supervised battery export.'))
    return result
