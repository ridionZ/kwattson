"""An explicit, temporary home-only free-energy restriction; no default EV control."""
from datetime import datetime, timedelta

from .config import stamp
from .db import decode, encode
from .ev_charging import can_schedule, recent_reading, request_control

KIND = 'ev_free_only'


def latest(db, vehicle_id):
    row = db.one("SELECT * FROM overrides WHERE kind=? AND cancelled_at IS NULL "
                 "AND json_extract(data,'$.vehicle_id')=? ORDER BY id DESC LIMIT 1", (KIND, vehicle_id))
    return {**row, 'data': decode(row['data'])} if row else None


def status(db, vehicle_id, now):
    row = latest(db, vehicle_id)
    if not row:
        from .ev_charging import sessions
        scheduled = next((s for s in sessions(db, now) if s['data'].get('vehicle_id') == vehicle_id
                          and (s['data'].get('auto_schedule') or s['data'].get('stop_at_limit'))
                          and s['data'].get('state') not in ('finished','confirmed','unconfirmed')), None)
        if scheduled:
            return dict(mode='scheduled', expires=scheduled['expires'])
        return {'mode': 'unrestricted'}
    data = row['data']
    ending = now >= datetime.fromisoformat(row['expires']) or bool(data.get('cancel_requested'))
    return dict(mode='free_only', expires=row['expires'], ending=ending,
                state=data.get('state', 'waiting'), reason=data.get('reason', 'Checking home energy.'),
                requires_online=True)


def enable(db, vehicle, now):
    """Replace automatic car plans, without changing its own SOC target or requesting power."""
    if not can_schedule(vehicle):
        raise ValueError('Enable charging start and stop permission in the vehicle connection first.')
    old = latest(db, vehicle.id)
    if old and now < datetime.fromisoformat(old['expires']) and not old['data'].get('cancel_requested'):
        return old['id']  # Repeated clicks must not extend the deadline.
    if old:
        raise ValueError('Wait for the previous restriction to return to normal charging first.')
    until = now + timedelta(hours=24)
    with db.connect() as c:
        c.execute("UPDATE overrides SET cancelled_at=? WHERE cancelled_at IS NULL AND kind IN ('ev_charge_now','ev_free_only') "
                  "AND json_extract(data,'$.vehicle_id')=?", (stamp(now), vehicle.id))
        return c.execute('INSERT INTO overrides(created_at,starts,expires,kind,data) VALUES(?,?,?,?,?)',
                         (stamp(now), stamp(now), stamp(until), KIND, encode(dict(vehicle_id=vehicle.id)))).lastrowid


def disable(db, vehicle_id, now, *, resume=True):
    row = latest(db, vehicle_id)
    if not row:
        return
    if resume:
        row['data']['cancel_requested'] = True
        db.execute('UPDATE overrides SET data=? WHERE id=?', (encode(row['data']), row['id']))
    else:
        db.execute('UPDATE overrides SET cancelled_at=? WHERE id=?', (stamp(now), row['id']))


def forecast_session(db, settings, vehicle, now, row):
    """A conservative forecast for an opted-in restriction, not a hardware timer."""
    from . import home_charging
    from .optimizer import allowance_used, free_top_up_flags, price_points
    live = recent_reading(db, vehicle, now)
    if not live or not home_charging.status(db, vehicle, now)['confirmed'] or (live['charging'] != 1 and not row['data'].get('paused_by_policy')):
        return None
    until = datetime.fromisoformat(row['expires'])
    points = []
    at = now
    while at < until:
        end = min(until, at.replace(second=0, microsecond=0) + timedelta(minutes=5 - at.minute % 5))
        points.append(dict(ts=stamp(at), hours=(end-at).total_seconds()/3600))
        at = end
    if not points:
        return None
    prices = price_points(settings, points)
    covered = free_top_up_flags(settings, points, prices, allowance_used(db, settings, now))
    buffer = timedelta(minutes=settings.forecast.tariff_buffer_minutes)
    from .tariffs import rate_at
    windows = []
    for point, free in zip(points, covered):
        at = datetime.fromisoformat(point['ts']); end = at + timedelta(hours=point['hours'])
        free &= rate_at(settings.tariffs, at-buffer, settings.zone)['buy'] == 0
        free &= rate_at(settings.tariffs, end+buffer-timedelta(microseconds=1), settings.zone)['buy'] == 0
        near_home = row['data'].get('state') == 'allowed' and at < now+timedelta(hours=1)
        if not free and not near_home:
            continue
        if windows and windows[-1]['end'] == stamp(at):
            windows[-1]['end'] = stamp(end)
        else:
            windows.append(dict(start=stamp(at), end=stamp(end)))
    return {**row, 'kind':'ev_charge_now', 'data':dict(vehicle_id=vehicle.id, charge_mode='ready_by',
            target_pct=100, auto_schedule=True, charge_windows=windows)}


async def monitor(db, settings, devices, notify, now):
    from . import home_charging, vehicle_timer
    from .ev_schedule import grid_allowed_now, surplus_permission
    changed = False
    for vehicle in settings.active_vehicles():
        row = latest(db, vehicle.id)
        if not row:
            continue
        data = row['data']
        before = encode(data)
        before_state = data.get('state')
        end = now >= datetime.fromisoformat(row['expires']) or data.get('cancel_requested')
        live = recent_reading(db, vehicle, now, timedelta(minutes=5))
        home = home_charging.status(db, vehicle, now)
        away = db.one('SELECT 1 FROM holidays WHERE ev_away AND start<=? AND end>?', (stamp(now), stamp(now)))
        away = away or db.one("SELECT 1 FROM overrides WHERE kind='ev_away' AND cancelled_at IS NULL AND starts<=? AND expires>? "
                             "AND (json_extract(data,'$.vehicle_id') IS NULL OR json_extract(data,'$.vehicle_id')=?)",
                             (stamp(now), stamp(now), vehicle.id))
        if away:
            home = dict(confirmed=False, source='away', reason='The car is marked away from home.')
        record = db.meta(home_charging.KEY, {}).get(vehicle.id, {})
        connection = record.get('connection')
        if connection and data.get('connection') != connection:
            data.update(connection=connection, paused_by_policy=False)
            data.pop('command', None)

        def save():
            db.execute('UPDATE overrides SET data=? WHERE id=?', (encode(data), row['id']))

        def finish():
            db.execute('UPDATE overrides SET cancelled_at=? WHERE id=?', (stamp(now), row['id']))

        pending = db.meta('ev_charge_pending', {}).get(vehicle.id)
        if pending and pending.get('source') != f'free_only:{row["id"]}':
            if pending.get('source', 'manual') == 'manual' and pending['requested_at'] >= row['starts']:
                finish()  # A newer manual action always wins.
                changed = True
            elif end and not data.get('paused_by_policy'):
                finish(); changed = True
            else:
                data.update(state='waiting', reason='Waiting for the previous charging request to settle.')
                if encode(data) != before:
                    save(); changed |= data.get('state') != before_state
            continue
        # Never manipulate an away charge, including after a home disconnection.
        connected = live and (live['plugged_in'] == 1 or live['charging'] == 1 or record.get('plugged') is True)
        if not connected or not home['confirmed']:
            data.update(state='suspended', reason=home['reason'] if live else 'Waiting for a fresh car reading.')
            if end:
                finish()
                changed = True
                continue
            if encode(data) != before:
                save(); changed |= data.get('state') != before_state
            continue
        if not can_schedule(vehicle):
            data.update(state='needs_attention', reason='Charging control permission is disabled.')
            if end:
                if data.get('paused_by_policy'):
                    notify.emit('ev_charge_session', {'vehicle':vehicle.name, 'reason':'Free-only charging ended, but control permission was revoked. Resume charging in the car or charger.'},
                                key=f'ev-free-only:{row["id"]}:permission', now=now)
                finish(); changed = True
                continue
            if encode(data) != before:
                save(); changed |= data.get('state') != before_state
            continue
        if db.meta(vehicle_timer.KEY, {}).get(vehicle.id):
            if not await vehicle_timer.clear(db, vehicle, devices.vehicle(settings, vehicle.id), notify, now,
                                            'Free-only mode replaces the previous automatic charge plan'):
                data.update(state='needs_attention', reason='Waiting for the previous car timer to clear.')
                if encode(data) != before:
                    save(); changed |= data.get('state') != before_state
                continue
        if end:
            allowed = True
            reason = 'Returning to normal charging.'
        elif grid_allowed_now(db, settings, now, [0]):
            allowed = True
            reason = 'Free grid power is available within the remaining allowance.'
        else:
            window = {'start': row['starts'], 'end': row['expires'], 'surplus_only': True}
            allowed, _, reason = surplus_permission(db, settings, vehicle, data, window, live, now)
            reason = 'Solar or home battery energy is available above the household reserve.' if allowed else reason
        charging = live['charging']
        if live['soc'] is not None and live['soc'] >= 100:
            data['paused_by_policy'] = False
        desired = None
        if end:
            if (charging == 1 and not (pending and pending['action'] == 'stop')) or not data.get('paused_by_policy'):
                finish(); changed = True
                continue
            desired = 'start'
        elif allowed and charging == 0 and data.get('paused_by_policy'):
            desired = 'start'
        elif not allowed and charging == 1:
            desired = 'stop'
        data.update(state='ending' if end else 'allowed' if allowed else 'paused', reason=reason)
        # A subsequent physical reading confirms a command. Repeated polls are
        # not permission to resend, and retries are bounded within this decision.
        command = data.get('command')
        if command and live['ts'] > command['at'] and charging is not None and bool(charging) == (command['action'] == 'start'):
            if command['action'] == 'start':
                data['paused_by_policy'] = False
            data.pop('command', None)
            command = None
        if desired and not pending:
            same = command and command['action'] == desired
            if same and (now - datetime.fromisoformat(command['at']) < timedelta(minutes=5) or command['attempts'] >= 2):
                if command['attempts'] >= 2:
                    data.update(state='needs_attention', reason='The car has not confirmed the charging request. Check the car or charger.')
                    if not data.get('warned'):
                        notify.emit('ev_charge_session', {'vehicle':vehicle.name, 'reason':data['reason']},
                                    key=f'ev-free-only:{row["id"]}:{desired}', now=now)
                        data['warned'] = True
                    if end:
                        finish()
            else:
                data['command'] = dict(action=desired, at=stamp(now), attempts=command['attempts']+1 if same else 1)
                if desired == 'stop':
                    data['paused_by_policy'] = True
                save()
                try:
                    await request_control(db, settings, devices, vehicle, now, stop=desired == 'stop', source=f'free_only:{row["id"]}')
                except Exception:
                    data['reason'] = 'Charging request sent; waiting for the car to confirm.'
                changed = True
        if encode(data) != before:
            save(); changed |= data.get('state') != before_state
    return changed
