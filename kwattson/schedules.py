"""Vendor-neutral daily battery schedules built from the adopted plan."""
from datetime import datetime, timedelta

from .config import stamp
from .plugins.base import BatteryCommand


def bounded_action(row, system_id):
    """Share the paid import budget across all charging systems."""
    systems = row.get('systems') or {}
    idle = {'mode': 'self_use', 'power_kw': 0, 'target_soc': None}
    action = (systems.get(system_id) or {}).get('command') or idle
    if action['mode'] != 'force_charge':
        return action

    hours = row.get('hours') or 0
    imported = row.get('import_kwh') or 0
    if hours <= 0 or imported <= .1 * hours:
        return idle
    requested = action.get('power_kw') or 0
    if requested <= .1:
        # The house imports while the battery takes solar alone.
        return {**action, 'power_kw': 0.}
    if row.get('buy_rate') == 0:
        return action

    commands = (data.get('command') or {} for data in systems.values())
    total = sum(max(0, cmd.get('power_kw') or 0) for cmd in commands if cmd.get('mode') == 'force_charge')
    budget = imported / hours
    if total <= budget:
        return action
    share = budget * requested / total
    return {**action, 'power_kw': share} if share > .1 else idle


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
        if action['mode'] == 'hold' and minimum is not None and start <= now < stop and live_soc is not None:
            minimum = max(minimum, live_soc)
        command = BatteryCommand(action['mode'], start, stop, action.get('power_kw', 0), target,
                                 minimum, row.get('reason', '')[:200])
        price = (row['buy_rate'], row['sell_rate'])
        if merge and commands and commands[-1].mode == command.mode and commands[-1].end == start and price == last_price:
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
            commands[-1] = BatteryCommand(command.mode, previous.start, stop,
                                          max(previous.power_kw, command.power_kw), target,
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
