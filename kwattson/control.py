"""Guarded execution of the plan on controllable systems.

Nothing is ever sent to a device unless *every* guard passes. When guards fail
while a command is active, the device is released back to its own normal mode
(fail-safe). Automatic mode remains selected while checks fail. Command failures
trigger a cooldown and a verified release before the controller can try again.

Schedule-capable devices receive a confirmed program for the rest of the day.
Other devices receive short commands (<=30 min). Both paths are released on
stop/failure; recurring schedules can repeat if the controller is offline.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import uuid4

from .config import Settings, stamp, utcnow
from .db import Database, decode, encode
from .optimizer import VERSION, dispatch_policy
from .plugins.base import BatteryCommand
from . import battery_manual, plans, schedules
from .tariffs import pending_plans

COMMAND_MINUTES = 20
RELEASE_RETRY = timedelta(seconds=30)
CONTROL_RETRY = timedelta(minutes=1)
READ_BACK_GRACE = timedelta(minutes=10)
SCHEDULE_FORMAT = 5


def commissioning_hash(settings: Settings) -> str:
    """Physical and plugin settings that, if changed, require re-commissioning."""
    relevant = [s.model_dump() for s in settings.systems if s.controllable]
    return hashlib.sha256(encode(relevant).encode()).hexdigest()


def current_status(db, settings, decision, now, guards, recovery=None):
    """Separate current command evidence, the current plan step and measured behaviour."""
    step = None
    if decision:
        step = db.one('SELECT ts,hours,action,reason,import_kwh,buy_rate FROM decision_intervals '
                      'WHERE decision_id=? AND ts<=? ORDER BY ts DESC LIMIT 1', (decision['id'], stamp(now)))
        if step and datetime.fromisoformat(step['ts']) + timedelta(hours=step['hours']) <= now:
            step = None
    active = [value for value in db.meta('control_active', {}).values()
              if datetime.fromisoformat(value['start']) <= now < datetime.fromisoformat(value['end'])]
    manual = any(datetime.fromisoformat(value['start']) <= now < datetime.fromisoformat(value['end'])
                 for value in db.meta(battery_manual.KEY, {}).values())
    blocked = recovery or guards or db.meta('control_release_pending')
    modes = {value['mode'] for value in active}
    mode = (next(iter(modes)) if len(modes) == 1 else 'mixed') if modes and not blocked else None
    if blocked and (settings.mode == 'automatic' or manual):
        phase, reason = 'paused', (recovery or {}).get('reason') or (guards[0] if guards else 'Waiting for confirmed inverter release.')
    elif active and mode and (settings.mode == 'automatic' or manual):
        phase, reason = 'confirmed', 'Following the last confirmed battery command.'
    elif settings.mode != 'automatic' and not manual:
        phase, reason = 'monitor', 'Automatic battery control is off. Readings continue; the inverter mode is not confirmed by kWattson.'
    else:
        phase, reason = 'pending', 'Waiting for a confirmed current battery command.'
    site = db.latest_site()
    measured_grid_charge = None
    evidence_complete = bool(site)
    freshness = timedelta(seconds=max(600, settings.site.poll_seconds * 2))
    for system in settings.active_systems():
        keys = (['pv_kw'] if system.pv_kwp > 0 else []) + (['charge_kw', 'discharge_kw'] if system.battery else [])
        reading = (site.get('systems', {}) if site else {}).get(system.id) or {}
        if keys and (not reading.get('ts') or not reading.get('time_verified')
                     or not timedelta(0) <= now - datetime.fromisoformat(reading['ts']) <= freshness
                     or any(reading.get(key) is None for key in keys)):
            evidence_complete = False
    if (evidence_complete and site['time_verified'] and not site['fault']
            and timedelta(0) <= now - datetime.fromisoformat(site['ts']) <= freshness
            and all(site.get(key) is not None for key in ('import_kw', 'charge_kw', 'solar_kw', 'discharge_kw'))):
        # A conservative lower bound: charging above all PV and battery discharge
        # must include grid energy. Do not infer inverter mode from an unknown reading.
        measured_grid_charge = min(site['import_kw'], max(0, site['charge_kw'] - site['solar_kw'] - site['discharge_kw']))
    return dict(phase=phase, mode=mode if phase == 'confirmed' else None, reason=reason,
                plan_action=step['action'] if step else None, plan_reason=step['reason'] if step else None,
                planned_import_kw=step['import_kwh'] / step['hours'] if step else None,
                measured_grid_charge_kw=measured_grid_charge, measured_at=site['ts'] if site else None)


class Controller:
    def __init__(self, db: Database, devices, notifications, runtime):
        self.db, self.devices, self.notifications, self.runtime = db, devices, notifications, runtime
        self.applying: set[str] = set()

    def latest_decision(self):
        return plans.latest(self.db)

    def guards(self, settings: Settings, now: datetime | None = None, *, commissioning=False, check_plan=True) -> list[str]:
        """Reasons automatic control may not act right now (empty list = clear)."""
        now = now or utcnow()
        reasons = []
        if settings.mode != 'automatic':
            reasons.append('Automatic control is off (monitor mode)')
        controllable = [s for s in settings.active_systems() if s.controllable and s.battery]
        if not controllable:
            reasons.append('No system is marked controllable')
        if not commissioning and not self.commissioned(settings):
            reasons.append('Control has not been commissioned for the current system settings')
        if pending_plans(settings.tariffs):
            reasons.append('A tariff is waiting for its confirmed start date')
        if self.runtime.demo and any(s.plugin != 'simulator' for s in controllable):
            reasons.append('Demo mode cannot control real devices')
        limit = timedelta(seconds=max(2 * settings.site.poll_seconds, 600))
        for s in controllable:
            latest = self.db.latest_system(s.id)
            if not latest or now - datetime.fromisoformat(latest['ts']) > limit:
                reasons.append(f'{s.name}: readings missing or stale')
            elif not latest['time_verified']:
                reasons.append(f'{s.name}: reading timestamps are not device-verified')
            elif latest['fault']:
                reasons.append(f'{s.name}: device reports a fault')
            elif latest['soc'] is None:
                reasons.append(f'{s.name}: battery level unknown')
        if check_plan:
            decision = self.latest_decision()
            review = self.db.meta('active_plan', {})
            checked_at = review.get('reviewed_at') if decision and review.get('decision_id') == decision['id'] else None
            if review and not review.get('valid', True):
                reasons.append('Latest background plan was not verified with fresh readings')
            if review and review.get('policy') != plans.policy(self.db, settings, now):
                reasons.append('Waiting for a plan with the current settings and manual overrides')
            if review and review.get('day') != now.astimezone(settings.zone).date().isoformat():
                reasons.append('Waiting for an adopted plan for the new local day')
            if not decision or now - datetime.fromisoformat(checked_at or decision['created_at']) > timedelta(minutes=35):
                reasons.append('Plan missing or older than 35 minutes')
            elif decision['version'] != VERSION or decision['summary'].get('dispatch_policy') != dispatch_policy(settings):
                reasons.append('Waiting for a plan with the current tariff and battery buffers')
            elif decision['summary']['solver'] != 'HiGHS MILP':
                reasons.append('Latest plan is a fallback, not a verified optimisation')
            elif not decision['summary'].get('telemetry_fresh'):
                reasons.append('Latest plan was made without fresh battery readings')
        if (settings.site.weather_enabled and any(s.pv_kwp > 0 for s in settings.active_systems())
                and (settings.site.latitude is None or settings.site.longitude is None)):
            reasons.append('Set your home location (Settings › Home & tariff) so weather forecasts can be fetched')
        return reasons

    def commissioned(self, settings: Settings) -> bool:
        record = self.db.meta('control_commissioned') or {}
        return record.get('hash') == commissioning_hash(settings)

    def recovery_status(self) -> dict | None:
        pending = self.db.meta('control_release_pending', {})
        releases = [p['retry_at'] for sid, p in pending.items() if sid not in self.applying]
        if releases:
            return dict(phase='release', retry_at=min(releases), reason='Waiting for the inverter to confirm release to self-use.')
        recovery = self.db.meta('control_recovery')
        if not recovery:
            return None
        at = datetime.fromisoformat(recovery['retry_at'])
        if 'failures' in recovery:
            # Shorten cooldowns already persisted by the old exponential retry policy.
            at -= timedelta(minutes=min(30, 2 ** recovery['failures'])) - CONTROL_RETRY
        return dict(phase='command', retry_at=stamp(at), reason=recovery['reason'])

    def recovery_reasons(self, now: datetime, *, retry_now=False) -> list[str]:
        recovery = self.recovery_status()
        if recovery and (recovery['phase'] == 'release' or (not retry_now and stamp(now) < recovery['retry_at'])):
            return [recovery['reason']]
        return []

    async def retry_releases(self, settings: Settings, now: datetime, *, retry_now=False):
        pending = self.db.meta('control_release_pending', {})
        for system in settings.systems:
            retry = pending.get(system.id)
            if retry and (retry_now or now >= datetime.fromisoformat(retry['retry_at'])):
                await self.release(settings, system, retry['reason'])

    async def pause(self, settings: Settings, system, why: str, now: datetime):
        retry = now + CONTROL_RETRY
        self.db.set_meta('control_recovery', {'retry_at': stamp(retry), 'reason': why})
        incident = self.db.meta('control_incident') or {'id': uuid4().hex, 'started_at': stamp(now)}
        incident.update(last_failure_at=stamp(now), reason=why, healthy_since=None)
        self.db.set_meta('control_incident', incident)
        active = self.db.meta('control_active', {})
        problems = []
        for target in settings.systems:
            if target.id == system.id or target.id in active:
                result = await self.release(settings, target, why)
                if result['status'] != 'released':
                    problems.append(target.name + ': ' + result['status'])
        message = f'{why} Automatic control is paused and will retry.'
        if problems:
            message += ' Release still needs confirmation: ' + ', '.join(problems) + '.'
        self.db.audit('control_paused', {'why': why, 'retry_at': stamp(retry), 'release_problems': problems})
        self.notifications.emit('command_failed', {'reason': message}, key='control-incident:' + incident['id'])

    def current_commands(self, decision_id: int, now: datetime) -> tuple[dict, dict] | None:
        row = self.db.one('SELECT * FROM decision_intervals WHERE decision_id=? AND ts<=? ORDER BY ts DESC LIMIT 1', (decision_id, stamp(now)))
        if not row or now >= datetime.fromisoformat(row['ts']) + timedelta(hours=row['hours']):
            return None
        return decode(row['systems']), row

    async def cycle(self, settings: Settings, now: datetime | None = None, *, retry_now=False) -> dict:
        pinned_time = now
        await self.retry_releases(settings, now or utcnow(), retry_now=retry_now)
        now = pinned_time or utcnow()
        manual = self.db.meta(battery_manual.KEY, {})
        for sid, record in list(manual.items()):
            if record['end'] <= stamp(now):
                battery_manual.cancel(self.db, sid)
                manual.pop(sid)
                self.db.audit('battery_manual_expired', {'system': sid, 'mode': record['mode']})
        checked_settings = settings.model_copy(update={'mode': 'automatic'}) if manual else settings
        reasons = self.guards(checked_settings, now) + self.recovery_reasons(now, retry_now=retry_now)
        active = self.db.meta('control_active', {})
        if reasons:
            incident = self.db.meta('control_incident')
            if incident and incident.get('healthy_since'):
                self.db.set_meta('control_incident', {**incident, 'healthy_since': None})
            pending = self.db.meta('control_release_pending', {})
            for system in settings.systems:
                if system.id in active and system.id not in pending:
                    await self.release(settings, system, 'Control paused: ' + reasons[0])
            return {'executed': False, 'reasons': reasons}
        # A fresh pause created by telemetry verification must still block this cycle.
        if await self.check_response(settings, now):
            return {'executed': False, 'reasons': self.recovery_reasons(now)}
        reasons = self.recovery_reasons(now, retry_now=retry_now)
        if reasons:
            return {'executed': False, 'reasons': reasons}
        decision = self.latest_decision()
        found = self.current_commands(decision['id'], now)
        if not found:
            if active:
                await self.release_all(settings, 'Current plan interval ended')
            return {'executed': False, 'reasons': ['No plan step for now']}
        systems, row = found
        step_start = datetime.fromisoformat(row['ts'])
        step_end = step_start + timedelta(hours=row['hours'])
        results = {}
        for system in [s for s in settings.active_systems() if s.controllable and s.battery]:
            device = self.devices.system(settings, system.id)
            if system.id in manual:
                results[system.id] = await self.send_manual(settings, system, device, decision, manual[system.id], now)
                if results[system.id]['status'] in ('failed', 'unverified'):
                    break
                continue
            if settings.mode != 'automatic':
                continue
            if getattr(device, 'supports_battery_schedule', False):
                results[system.id] = await self.send_schedule(settings, system, device, decision, now)
                if results[system.id]['status'] in ('failed', 'unverified'):
                    break
                continue
            command = schedules.bounded_action({**row, 'systems': systems}, system.id)
            results[system.id] = await self.send(settings, system, command, decision['id'], now, row['reason'], step_start, step_end, retry_now=retry_now)
            if results[system.id]['status'] in ('failed', 'unverified') or self.db.meta('control_release_pending'):
                break
        failed = any(result['status'] in ('failed', 'unverified') for result in results.values())
        reasons = self.recovery_reasons(now, retry_now=retry_now and not failed)
        deferred = any(r['status'] in ('duplicate suppressed', 'skipped at end of plan interval') for r in results.values())
        if not reasons and not deferred and self.db.meta('control_recovery'):
            self.db.set_meta('control_recovery', None)
        incident = self.db.meta('control_incident')
        if incident:
            healthy = not reasons and not deferred and results and all(r['status'] != 'confirmation pending' for r in results.values())
            since = incident.get('healthy_since') if healthy else None
            if since and now - datetime.fromisoformat(since) >= timedelta(minutes=30):
                self.db.set_meta('control_incident', None)
            else:
                self.db.set_meta('control_incident', {**incident, 'healthy_since': since or stamp(now) if healthy else None})
        return {'executed': not reasons and not deferred, 'results': results, 'reasons': reasons}

    async def send_manual(self, settings, system, device, decision, record, now):
        active = self.db.meta('control_active', {})
        current = active.get(system.id) or {}
        if record['mode'] in ('force_charge', 'force_discharge'):
            charge, export = battery_manual.power_limits(self.db, settings, system, now)
            maximum = charge if record['mode'] == 'force_charge' else export
            if maximum is None or maximum <= 0:
                battery_manual.cancel(self.db, system.id)
                await self.pause(settings, system, 'Temporary battery mode ended because site power headroom is unavailable.', now)
                return {'status': 'unverified'}
            if maximum < record['power_kw'] - .1:
                record['power_kw'] = maximum
                record.pop('command_id', None)
        if record['mode'] == 'force_discharge':
            try:
                floor = battery_manual.export_floor(self.db, settings, system, now, datetime.fromisoformat(record['end']))
            except Exception:
                battery_manual.cancel(self.db, system.id)
                await self.pause(settings, system, 'Manual export has no verified overnight reserve forecast.', now)
                return {'status': 'unverified'}
            if floor > record['target_soc']:
                live = self.db.latest_system(system.id)
                if floor >= system.battery.max_soc_pct or not live or live['soc'] is None or live['soc'] <= floor:
                    battery_manual.cancel(self.db, system.id)
                    await self.pause(settings, system, 'The protected reserve increased; temporary battery export ended.', now)
                    return {'status': 'unverified'}
                record.update(target_soc=floor, min_soc=floor)
                record.pop('command_id', None)
        program_until = datetime.fromisoformat(record.get('program_expires', record['end']))
        refresh_at = program_until if record.get('program') else program_until - timedelta(minutes=8)
        format_current = not record.get('program') or record.get('program_version') == SCHEDULE_FORMAT
        if record.get('command_id') and current.get('command_id') == record['command_id'] and now < refresh_at and format_current:
            if record.get('program') and now - datetime.fromisoformat(record['checked_at']) >= timedelta(minutes=5):
                try:
                    verified = await device.verify_schedule(schedules.decode_commands(record['program']))
                except Exception:
                    verified = None
                if not verified or not verified.verified:
                    if self.read_back_pending(verified, record, now):
                        return {'status': 'confirmation pending', 'command_id': record['command_id']}
                    await self.pause(settings, system, f'{system.name}: temporary mode no longer confirmed.', now)
                    return {'status': 'unverified'}
                record['checked_at'] = stamp(now)
                record['verified_at'] = stamp(now)
                records = self.db.meta(battery_manual.KEY, {})
                records[system.id] = record
                self.db.set_meta(battery_manual.KEY, records)
            return {'status': 'manual mode unchanged', 'command_id': record['command_id']}
        command = battery_manual.command(record)
        payload = dict(system=system.id, manual=record)
        commands = None
        if getattr(device, 'supports_battery_schedule', False):
            live = self.db.latest_system(system.id)
            base, expiry = schedules.build(settings, system, plans.intervals(self.db, decision['id']), now, live['soc'] if live else None)
            command = replace(command, start=max(command.start, now.replace(second=0, microsecond=0)),
                              end=min(command.end, expiry - timedelta(minutes=1)))
            if command.end <= command.start:
                return {'status': 'day ending; no schedule needed'}
            commands = battery_manual.overlay(base, command)
            if getattr(device, 'software_export_stop', False) is True:
                commands = schedules.supervised_program(commands, system, live, now)
            payload['commands'] = schedules.encode_commands(commands)
        else:
            command = replace(command, start=max(command.start, now.replace(second=0, microsecond=0)),
                              end=min(command.end, now + timedelta(minutes=COMMAND_MINUTES)))
            expiry = command.end
        command_id = self.db.execute('INSERT INTO commands(created_at,decision_id,action,payload,status,result,idempotency_key) VALUES(?,?,?,?,?,?,?)',
                    (stamp(now), decision['id'], 'manual_' + record['mode'], encode(payload), 'sending', '{}', f'manual:{system.id}:{uuid4().hex}'))
        self.expect_release(system.id, 'Checking a temporary owner-selected mode', now)
        self.applying.add(system.id)
        try:
            result = await device.apply_schedule(commands) if commands is not None else await device.apply(command)
        except Exception as error:
            self.db.execute("UPDATE commands SET status='failed',result=? WHERE id=?", (encode({'error': type(error).__name__}), command_id))
            await self.pause(settings, system, f'{system.name}: temporary mode request failed.', now)
            return {'status': 'failed'}
        finally:
            self.applying.discard(system.id)
        status = 'verified' if result.verified else 'unverified'
        self.db.execute('UPDATE commands SET status=?,result=?,verified_at=? WHERE id=?',
                        (status, encode(result.detail), stamp(now) if result.verified else None, command_id))
        if not result.verified:
            await self.pause(settings, system, f'{system.name}: temporary mode was not confirmed.', now)
            return {'status': status}
        record['command_id'] = command_id
        record['checked_at'] = stamp(now)
        record['verified_at'] = stamp(now)
        record['program_expires'] = stamp(expiry)
        record['program_version'] = SCHEDULE_FORMAT
        if commands is not None:
            record['program'] = schedules.encode_commands(commands)
        records = self.db.meta(battery_manual.KEY, {})
        records[system.id] = record
        self.db.set_meta(battery_manual.KEY, records)
        active[system.id] = dict(mode=command.mode, power_kw=command.power_kw, target_soc=command.target_soc,
                                 start=stamp(command.start), end=stamp(command.end), command_id=command_id, mismatches=0)
        self.db.set_meta('control_active', active)
        stored = self.db.meta('control_schedules', {})
        stored.pop(system.id, None)
        self.db.set_meta('control_schedules', stored)
        self.release_confirmed(system.id)
        return {'status': status, 'command_id': command_id}

    @staticmethod
    def read_back_pending(result, record, now):
        """A brief read outage does not invalidate an already verified day program."""
        last = record.get('verified_at', record.get('checked_at'))
        return bool(result and result.detail.get('read_back_unavailable') and last
                    and timedelta(0) <= now - datetime.fromisoformat(last) < READ_BACK_GRACE)

    @staticmethod
    def export_finished(live, target):
        # At the whole-percent export stop a forced mode can leave the house
        # importing until the timer expires. Resume self-use on the next poll.
        return (target is not None and live is not None and live['soc'] is not None
                and live['soc'] <= math.ceil(target))

    async def send_schedule(self, settings, system, device, decision, now):
        stored = self.db.meta('control_schedules', {})
        record = stored.get(system.id)
        same = (record and record.get('program_version') == SCHEDULE_FORMAT and record['decision_id'] == decision['id']
                and now < datetime.fromisoformat(record['expires']))
        live = self.db.latest_system(system.id)
        previous = None
        if same:
            previous = schedules.decode_commands(record['commands'])
            commands = schedules.decode_commands(record.get('plan_commands', record['commands']))
            expiry = datetime.fromisoformat(record['expires'])
        else:
            commands, expiry = schedules.build(settings, system, plans.intervals(self.db, decision['id']), now,
                                               live['soc'] if live else None)
        current = schedules.current(commands, now)
        if current and current.mode == 'force_discharge' and self.export_finished(live, current.target_soc):
            commands = [BatteryCommand('self_use', now.replace(second=0, microsecond=0), current.end,
                                       reason='Export cutoff reached. Resume household self-use.'),
                        *(c for c in commands if c.start >= current.end)]
            same = False
        plan_commands = commands
        if getattr(device, 'software_export_stop', False) is True:
            commands = schedules.supervised_program(plan_commands, system, live, now, previous if same else None)
            same = same and commands == previous
        if same:
            if commands and now < commands[-1].end and now - datetime.fromisoformat(record['checked_at']) >= timedelta(minutes=5):
                detail = {'error': 'No read-back result'}
                try:
                    result = await device.verify_schedule(commands)
                except Exception as error:
                    result = None
                    detail = {'error': type(error).__name__}
                if not result or not result.verified:
                    if self.read_back_pending(result, record, now):
                        return {'status': 'confirmation pending', 'command_id': record['command_id']}
                    failure = {'checked_at': stamp(now), **(result.detail if result else detail)}
                    self.db.execute("UPDATE commands SET result=json_set(result,'$.verification_failure',json(?)) WHERE id=?",
                                    (encode(failure), record['command_id']))
                    await self.pause(settings, system, f'{system.name}: daily schedule no longer confirmed.', now)
                    return {'status': 'unverified'}
                record['checked_at'] = stamp(now)
                record['verified_at'] = stamp(now)
                stored[system.id] = record
                self.db.set_meta('control_schedules', stored)
        else:
            if not commands:
                return {'status': 'day ending; no schedule needed'}
            payload = dict(system=system.id, commands=schedules.encode_commands(commands), end=stamp(expiry))
            key = f'daily:{system.id}:{decision["id"]}:{expiry.astimezone(settings.zone).date()}:{uuid4().hex}'
            command_id = self.db.execute('INSERT INTO commands(created_at,decision_id,action,payload,status,result,idempotency_key) '
                                         'VALUES(?,?,?,?,?,?,?)', (stamp(now), decision['id'], 'daily_schedule', encode(payload), 'sending', '{}', key))
            self.expect_release(system.id, 'Checking an interrupted daily schedule', now)
            self.applying.add(system.id)
            try:
                result = await device.apply_schedule(commands)
            except Exception as error:
                self.db.execute("UPDATE commands SET status='failed', result=? WHERE id=?", (encode({'error': type(error).__name__}), command_id))
                await self.pause(settings, system, f'{system.name}: daily schedule failed ({type(error).__name__}).', now)
                return {'status': 'failed'}
            finally:
                self.applying.discard(system.id)
            status = 'verified' if result.verified else 'unverified'
            self.db.execute('UPDATE commands SET status=?,result=?,verified_at=? WHERE id=?',
                            (status, encode(result.detail), stamp() if result.verified else None, command_id))
            if not result.verified:
                await self.pause(settings, system, f'{system.name}: device did not confirm the daily schedule.', now)
                return {'status': 'unverified'}
            record = dict(decision_id=decision['id'], command_id=command_id, commands=payload['commands'],
                          expires=stamp(expiry), checked_at=stamp(now), verified_at=stamp(now), program_version=SCHEDULE_FORMAT)
            if plan_commands != commands:
                record['plan_commands'] = schedules.encode_commands(plan_commands)
            stored[system.id] = record
            self.db.set_meta('control_schedules', stored)
            self.release_confirmed(system.id)
        command = schedules.current(commands, now)
        active = self.db.meta('control_active', {})
        existing = active.get(system.id) or {}
        if command is None:
            command = BatteryCommand('self_use', now, datetime.fromisoformat(record['expires']))
        if existing.get('start') != stamp(command.start) or existing.get('command_id') != record['command_id']:
            active[system.id] = dict(mode=command.mode, power_kw=command.power_kw, target_soc=command.target_soc,
                                     start=stamp(command.start), end=stamp(command.end), command_id=record['command_id'], mismatches=0)
            self.db.set_meta('control_active', active)
        return {'status': 'daily schedule unchanged' if same else 'verified', 'command_id': record['command_id']}

    async def send(self, settings: Settings, system, command: dict, decision_id: int, now: datetime, reason: str, step_start: datetime, step_end: datetime, *, retry_now=False) -> dict:
        active = self.db.meta('control_active', {})
        current = active.get(system.id)
        mode = command['mode']
        if mode == 'force_discharge':
            live = self.db.latest_system(system.id)
            if self.export_finished(live, command.get('target_soc')):
                mode = 'self_use'
            elif getattr(self.devices.system(settings, system.id), 'software_export_stop', False) is True:
                step_end = min(step_end, schedules.export_deadline(system, live, now, command.get('target_soc'), command['power_kw']))
                if step_end <= now:
                    mode = 'self_use'
        if mode == 'self_use':
            if current:
                return await self.release(settings, system, 'Plan returned to self-use')
            return {'status': 'self_use (no command needed)'}
        local = now.astimezone(settings.zone)
        midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        limit = min(step_end, midnight).replace(second=0, microsecond=0)
        end = min(now + timedelta(minutes=COMMAND_MINUTES), limit).replace(second=0, microsecond=0)
        first_minute = step_start.replace(second=0, microsecond=0)
        if first_minute < step_start:
            first_minute += timedelta(minutes=1)
        start = max(now.replace(second=0, microsecond=0), first_minute)
        same = (current and current['mode'] == mode
                and (mode != 'force_discharge' or current.get('program_version') == SCHEDULE_FORMAT)
                and abs(current.get('power_kw', 0) - command['power_kw']) < 0.5
                and current.get('target_soc') == command.get('target_soc'))
        if same:
            current_end = datetime.fromisoformat(current['end'])
            if current_end <= limit and (current_end >= end or current_end - now > timedelta(minutes=8)):
                return {'status': 'unchanged'}
        if end <= start:
            if current and datetime.fromisoformat(current['end']) > limit:
                return await self.release(settings, system, 'Plan interval is ending')
            return {'status': 'skipped at end of plan interval'}
        live = self.db.latest_system(system.id)
        min_soc = live['soc'] if mode == 'hold' and live else None
        cmd = BatteryCommand(mode=mode, start=start, end=end, power_kw=command['power_kw'],
                             target_soc=command.get('target_soc'), min_soc=min_soc, reason=reason[:200])
        key = f'{system.id}:{decision_id}:{mode}:{stamp(start)}'
        allow_repeat = retry_now and not self.db.meta('control_release_pending')
        with self.db.connect() as c:
            previous = c.execute(
                'SELECT status FROM commands WHERE idempotency_key=? OR idempotency_key GLOB ? ORDER BY id DESC LIMIT 1',
                (key, key + ':retry:*'),
            ).fetchone()
            if previous:
                if not allow_repeat or previous['status'] not in ('failed', 'unverified'):
                    return {'status': 'duplicate suppressed'}
                key += ':retry:' + uuid4().hex
            command_id = c.execute('INSERT INTO commands(created_at, decision_id, action, payload, status, result, idempotency_key) '
                                   'VALUES(?,?,?,?,?,?,?)', (stamp(now), decision_id, mode, encode(dict(system=system.id, **cmd.__dict__)),
                                                             'sending', '{}', key)).lastrowid
        self.expect_release(system.id, 'Checking an interrupted command', now)
        self.applying.add(system.id)
        try:
            result = await self.devices.system(settings, system.id).apply(cmd)
        except Exception as error:
            self.applying.discard(system.id)
            self.db.execute("UPDATE commands SET status='failed', result=? WHERE id=?", (encode({'error': type(error).__name__}), command_id))
            await self.pause(settings, system, f'{system.name}: command failed ({type(error).__name__}).', now)
            return {'status': 'failed'}
        finally:
            self.applying.discard(system.id)
        status = 'verified' if result.verified else 'unverified'
        self.db.execute('UPDATE commands SET status=?, result=?, verified_at=? WHERE id=?',
                        (status, encode(result.detail), stamp() if result.verified else None, command_id))
        if not result.verified:
            await self.pause(settings, system, f'{system.name}: device did not confirm the {mode} command.', now)
            return {'status': 'unverified'}
        active[system.id] = dict(mode=mode, program_version=SCHEDULE_FORMAT, power_kw=command['power_kw'], target_soc=command.get('target_soc'),
                                 start=stamp(cmd.start), end=stamp(cmd.end), command_id=command_id, mismatches=0)
        self.db.set_meta('control_active', active)
        self.release_confirmed(system.id)
        return {'status': 'verified', 'command_id': command_id}

    async def check_response(self, settings: Settings, now: datetime) -> bool:
        """Check each distinct telemetry reading. Two misses pause dispatch."""
        active = self.db.meta('control_active', {})
        changed = False
        for system_id, cmd in list(active.items()):
            if not (datetime.fromisoformat(cmd['start']) + timedelta(minutes=6) <= now < datetime.fromisoformat(cmd['end'])):
                continue
            if cmd.get('checked_at') and now - datetime.fromisoformat(cmd['checked_at']) < timedelta(minutes=5):
                continue
            live = self.db.latest_system(system_id)
            if not live or live['soc'] is None or live['ts'] <= max(cmd['start'], cmd.get('checked_reading', '')):
                continue
            target = cmd.get('target_soc') or 0
            expected = cmd['power_kw'] * 0.3
            missed = (cmd['mode'] == 'force_charge' and live['soc'] < target - 1 and (live['charge_kw'] or 0) < expected) or \
                     (cmd['mode'] == 'force_discharge' and live['soc'] > target + 1 and (live['discharge_kw'] or 0) < expected)
            cmd['checked_at'] = stamp(now)
            cmd['checked_reading'] = live['ts']
            cmd['mismatches'] = cmd.get('mismatches', 0) + 1 if missed else 0
            changed = True
            if cmd['mismatches'] >= 2:
                system = next(s for s in settings.systems if s.id == system_id)
                await self.pause(settings, system, f'{system.name} is not following the {cmd["mode"]} command.', now)
                return True
        if changed:
            self.db.set_meta('control_active', active)
        return False

    def expect_release(self, system_id: str, reason: str, now: datetime):
        pending = self.db.meta('control_release_pending', {})
        pending[system_id] = {'retry_at': stamp(now + RELEASE_RETRY), 'reason': reason}
        self.db.set_meta('control_release_pending', pending)

    def release_confirmed(self, system_id: str):
        pending = self.db.meta('control_release_pending', {})
        pending.pop(system_id, None)
        self.db.set_meta('control_release_pending', pending)

    async def release(self, settings: Settings, system, why: str) -> dict:
        active = self.db.meta('control_active', {})
        self.expect_release(system.id, why, utcnow())
        try:
            result = await self.devices.system(settings, system.id).release()
            status = 'released' if result.verified else 'release unconfirmed'
        except Exception as error:
            status = f'release failed ({type(error).__name__})'
        self.db.execute('INSERT INTO commands(created_at, decision_id, action, payload, status, result, idempotency_key) VALUES(?,?,?,?,?,?,?)',
                        (stamp(), None, 'release', encode({'system': system.id, 'why': why}), status, '{}',
                         f'release:{system.id}:{uuid4().hex}'))
        if status == 'released':
            active.pop(system.id, None)
            self.db.set_meta('control_active', active)
            self.release_confirmed(system.id)
            schedules_active = self.db.meta('control_schedules', {})
            schedules_active.pop(system.id, None)
            self.db.set_meta('control_schedules', schedules_active)
        return {'status': status}

    async def release_all(self, settings: Settings, why: str) -> list[str]:
        problems = []
        for s in settings.systems:
            if s.controllable and s.battery:
                result = await self.release(settings, s, why)
                if result['status'] != 'released':
                    problems.append(f"{s.name}: {result['status']}")
        return problems

    async def stop(self, settings: Settings, why: str, actor='owner'):
        self.db.set_meta(battery_manual.KEY, {})
        if settings.mode == 'automatic':
            settings.mode = 'monitor'
            self.db.save_settings(settings, actor)
        self.db.set_meta('control_recovery', None)
        self.db.set_meta('control_incident', None)
        problems = await self.release_all(settings, why)
        self.db.audit('control_stopped', {'why': why, 'release_problems': problems}, actor)
        if problems:
            self.notifications.emit('control_stopped', {'reason': why + '. Release still needs confirmation: ' + ', '.join(problems)})
        return problems
