import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from kwattson.config import Runtime
from kwattson.control import Controller, commissioning_hash
from kwattson.demo import demo_settings
from kwattson.devices import Devices
from kwattson.notifications import Notifications, check_template, render
from kwattson.plugins import registry
from kwattson.security import Security

from conftest import ZONE, make_test_site


@pytest.fixture
def security(db, tmp_path):
    return Security(db, Runtime(data_dir=tmp_path, app_url='http://localhost:8080', dev_http=True, worker=False))


def test_quiet_hours_delay_delivery(db, security):
    db.save_settings(make_test_site())  # Brisbane time zone, 22:00–06:00 quiet hours
    n = Notifications(db, security)
    channel = db.execute("INSERT INTO channels(name, kind, enabled, created_at) VALUES('x','ntfy',1,'now')")
    db.execute('UPDATE notification_rules SET data=? WHERE event=?', ('{"channels":[%d]}' % channel, 'low_battery'))
    late = datetime(2026, 12, 1, 23, 30, tzinfo=ZONE)
    assert n.emit('low_battery', {'soc': 10, 'reason': 'r'}, now=late)
    due = datetime.fromisoformat(db.one('SELECT next_at FROM deliveries')['next_at']).astimezone(ZONE)
    assert (due.day, due.hour) == (2, 6)


def test_cooldown_and_dedupe(db, security):
    n = Notifications(db, security)
    t = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    assert n.emit('high_price', {'reason': 'a'}, now=t)
    assert n.emit('high_price', {'reason': 'b'}, now=t + timedelta(minutes=5)) is None
    assert n.emit('daily_summary', {'reason': 'x'}, key='daily:1', now=t)
    assert n.emit('daily_summary', {'reason': 'x'}, key='daily:1', now=t) is None


def test_templates_are_restricted():
    check_template('Battery {soc}% {reason}')
    for bad in ('{0}', '{reason.__class__}', '{reason!r}', '{soc:>10}'):
        with pytest.raises(ValueError):
            check_template(bad)


def test_retries_share_one_alert_until_control_is_healthy(db, security, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from kwattson.plugins.base import CommandResult
    settings = make_test_site()
    notifications = Notifications(db, security)
    db.execute("UPDATE notification_rules SET data=json_set(data,'$.cooldown_minutes',0) WHERE event='command_failed'")
    device = SimpleNamespace(release=AsyncMock(return_value=CommandResult(True, True)))
    controller = Controller(db, SimpleNamespace(system=lambda *_: device), notifications,
                            Runtime(data_dir=tmp_path, worker=False))
    now = datetime(2026, 12, 1, 12, tzinfo=ZONE)
    async def run():
        await controller.pause(settings, settings.systems[0], 'Synthetic read-back failure', now)
        first = db.meta('control_incident')['id']
        await controller.pause(settings, settings.systems[0], 'Synthetic read-back failure', now + timedelta(minutes=40))
        assert db.meta('control_incident')['id'] == first
        assert db.one("SELECT COUNT(*) AS n FROM notifications WHERE event='command_failed'")['n'] == 1
    asyncio.run(run())
    assert render('{missing} ok', {}) == ' ok'


def test_registry_lists_builtins():
    names = {p['name'] for p in registry.describe()}
    assert {'foxess', 'simulator', 'homeassistant', 'push', 'manual'} <= names


def test_guards_and_failsafe_release(db, security, tmp_path):
    settings = demo_settings()
    settings.tariffs = [t for t in settings.tariffs if t.status != 'pending']
    db.save_settings(settings)
    runtime = Runtime(data_dir=tmp_path, app_url='http://localhost:8080', dev_http=True, worker=False)
    devices = Devices(db, security)
    controller = Controller(db, devices, Notifications(db, security), runtime)
    reasons = controller.guards(settings)
    assert any('commissioned' in r for r in reasons) and any('monitor' in r for r in reasons)
    settings.mode = 'automatic'
    db.save_settings(settings)
    db.set_meta('control_commissioned', {'hash': commissioning_hash(settings)})
    db.set_meta('control_active', {'main': {'mode': 'force_charge', 'start': '2026-01-01T00:00:00+00:00', 'end': '2026-01-01T00:20:00+00:00'}})
    result = asyncio.run(controller.cycle(settings))  # no readings, no plan → guards fail → device released
    assert result['executed'] is False
    assert db.meta('control_active') == {}
    assert db.one("SELECT * FROM commands WHERE action='release'")['status'] == 'released'


def test_dispatch_command_ends_at_buffered_step(db, security, tmp_path):
    from kwattson.config import stamp

    settings = demo_settings()
    runtime = Runtime(data_dir=tmp_path, app_url='http://localhost:8080', dev_http=True, worker=False)
    controller = Controller(db, Devices(db, security), Notifications(db, security), runtime)
    now = datetime(2026, 12, 1, 20, 52, 10, tzinfo=ZONE)
    step = now.replace(minute=30, second=0)
    end = now.replace(minute=55, second=0)
    command = {'mode': 'force_discharge', 'power_kw': 3, 'target_soc': 39}
    result = asyncio.run(controller.send(settings, settings.systems[0], command, 1, now, 'Test reserve', step, end))
    assert result['status'] == 'verified'
    active = db.meta('control_active')['main']
    assert active['end'] == stamp(end)
    assert active['target_soc'] == 39

    changed = {**command, 'target_soc': 42}
    result = asyncio.run(controller.send(settings, settings.systems[0], changed, 2, now + timedelta(minutes=1),
                                         'Test higher reserve', step, end))
    assert result['status'] == 'verified'
    assert db.meta('control_active')['main']['target_soc'] == 42


def test_daily_schedule_keeps_future_groups_and_does_not_refresh_windows(db, security, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from kwattson.plugins.base import CommandResult
    from kwattson.config import stamp
    from test_plan_adoption import rows, NOW
    settings = make_test_site()
    device = SimpleNamespace(apply_schedule=AsyncMock(return_value=CommandResult(True, True)),
                             verify_schedule=AsyncMock(return_value=CommandResult(True, True)),
                             release=AsyncMock(return_value=CommandResult(True, True)))
    controller = Controller(db, SimpleNamespace(system=lambda *_: device), Notifications(db, security),
                            Runtime(data_dir=tmp_path, app_url='http://localhost:8080', dev_http=True, worker=False))
    monkeypatch.setattr('kwattson.plans.intervals', lambda *_: rows(settings))
    async def run():
        decision = {'id': 1}
        assert (await controller.send_schedule(settings, settings.systems[0], device, decision, NOW))['status'] == 'verified'
        # The initial self-use step must not disable the future free-power charge.
        assert db.meta('control_active')['main']['mode'] == 'self_use'
        for minutes in (1, 6, 30, 60):
            assert (await controller.send_schedule(settings, settings.systems[0], device, decision,
                                                   NOW + timedelta(minutes=minutes)))['status'] == 'daily schedule unchanged'
        assert device.apply_schedule.await_count == 1
        assert device.verify_schedule.await_count == 3
        device.release.assert_not_awaited()
        assert db.one("SELECT COUNT(*) AS n FROM commands WHERE action='daily_schedule'")['n'] == 1
        await controller.release(settings, settings.systems[0], 'test stop')
        assert not db.meta('control_schedules')
        assert not db.meta('control_active')
    asyncio.run(run())


def test_failed_background_review_invalidates_control_and_keeps_plan(db, security, tmp_path, monkeypatch):
    from kwattson.engine import Engine
    from kwattson import forecast
    db.set_meta('active_plan', {'decision_id': 123, 'valid': True})
    engine = Engine(db, security, Runtime(data_dir=tmp_path, app_url='http://localhost:8080', dev_http=True, worker=False))
    def failed(*_):
        raise RuntimeError('synthetic forecast failure')
    monkeypatch.setattr(forecast, 'build', failed)
    with pytest.raises(RuntimeError):
        asyncio.run(engine.replan())
    assert db.meta('active_plan')['decision_id'] == 123
    assert not db.meta('active_plan')['valid']


def test_adopted_plan_uses_review_freshness_and_blocks_next_day(db, security, tmp_path, monkeypatch):
    from kwattson.config import stamp
    from kwattson import optimizer, plans
    from kwattson.ingest import store_system
    from kwattson.plugins.base import SystemReading
    settings = make_test_site()
    settings.systems[0].controllable = True
    settings.mode = 'automatic'
    settings.tariffs = [t for t in settings.tariffs if t.status != 'pending']
    now = datetime(2026, 11, 20, 12, tzinfo=ZONE)
    db.save_settings(settings)
    store_system(db, 'main', 'simulator', SystemReading(ts=now, time_verified=True, soc=50, fault=False))
    controller = Controller(db, Devices(db, security), Notifications(db, security),
                            Runtime(data_dir=tmp_path, app_url='http://localhost:8080', dev_http=True, worker=False))
    db.set_meta('control_commissioned', {'hash': commissioning_hash(settings)})
    db.set_meta('active_plan', dict(decision_id=1, day='2026-11-20', valid=True, reviewed_at=stamp(now),
                                    policy=plans.policy(db, settings, now)))
    monkeypatch.setattr(controller, 'latest_decision', lambda: dict(id=1, created_at=stamp(now - timedelta(hours=6)),
                        version=optimizer.VERSION, summary=dict(solver='HiGHS MILP', telemetry_fresh=True,
                                                                 dispatch_policy=optimizer.dispatch_policy(settings))))
    assert controller.guards(settings, now) == []
    assert any('new local day' in reason for reason in controller.guards(settings, now + timedelta(days=1)))
    assert any('older than 35 minutes' in reason for reason in controller.guards(settings, now + timedelta(minutes=36)))


@pytest.mark.parametrize('failure', [None, 'planning', 'verification'])
def test_enabling_control_builds_and_applies_first_step(db, security, tmp_path, monkeypatch, failure):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from kwattson import optimizer
    from kwattson.config import stamp
    from kwattson.engine import Engine
    from kwattson.ingest import store_system
    from kwattson.plugins.base import CommandResult, SystemReading
    from kwattson.plugins.simulator import SimulatedHybrid
    from kwattson.tariffs import Period, TariffPlan
    from kwattson.web.api import EnableControl, enable_control

    from conftest import sunny_points

    now = datetime(2026, 12, 1, 11, 10, tzinfo=ZONE)
    settings = demo_settings()
    settings.systems[0].pv_kwp = 0
    settings.tariffs = [TariffPlan(id='test', name='Free then peak', supply_daily=1, periods=[
        Period(name='free', start='00:00', end='12:00', import_rate=0, export_rate=0),
        Period(name='peak', start='12:00', end='24:00', import_rate=0.75, export_rate=0),
    ])]
    db.save_settings(settings)
    system = settings.systems[0]
    store_system(db, system.id, system.plugin, SystemReading(ts=now, time_verified=True, soc=20))
    runtime = Runtime(data_dir=tmp_path, app_url='http://localhost:8080', dev_http=True, worker=True)
    engine = Engine(db, security, runtime)
    monkeypatch.setattr(security, 'reauthenticate', lambda *_: None)
    monkeypatch.setattr('kwattson.control.utcnow', lambda: now)

    async def replan(proposed):
        assert proposed.mode == 'automatic'
        assert db.settings().mode == 'monitor'
        if failure == 'planning':
            raise RuntimeError('synthetic planner error')
        return optimizer.plan(db, proposed, 0, sunny_points(now, hours=24, peak_kw=0), {}, now=now)

    monkeypatch.setattr(engine, 'replan', replan)
    if failure == 'verification':
        async def unconfirmed(self, command):
            return CommandResult(accepted=True, verified=False, detail={})
        monkeypatch.setattr(SimulatedHybrid, 'apply', unconfirmed)

    req = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(db=db, security=security, engine=engine, runtime=runtime)),
        state=SimpleNamespace(user={'user_id': 1, 'username': 'fixture'}),
    )
    body = EnableControl(password='synthetic', confirmation='ENABLE BATTERY CONTROL', acknowledge=True)
    assert engine.latest_decision() is None
    if failure == 'planning':
        with pytest.raises(HTTPException) as error:
            asyncio.run(enable_control(body, req))
        assert error.value.status_code == 503
        assert db.settings().mode == 'monitor'
        assert not db.meta('control_commissioned')
        assert db.one('SELECT COUNT(*) AS count FROM commands')['count'] == 0
        return

    result = asyncio.run(enable_control(body, req))
    assert result['mode'] == db.settings().mode == 'automatic'
    assert result['decision_id'] == engine.latest_decision()['id']
    if failure == 'verification':
        assert not result['initial_control']['executed']
        assert db.one("SELECT status FROM commands WHERE action='force_charge'")['status'] == 'unverified'
        assert db.one("SELECT status FROM commands WHERE action='release'")['status'] == 'released'
        assert engine.controller.recovery_reasons(now)
    else:
        assert db.one("SELECT status FROM commands WHERE action='force_charge'")['status'] == 'verified'
        assert db.meta('control_active')[system.id]['start'] == stamp(now)
        from kwattson.web.api import stop_control
        asyncio.run(stop_control(req))
        assert db.settings().mode == 'monitor'
        def unexpected_reauth(*_):
            pytest.fail('a commissioned system should not request the password again')
        monkeypatch.setattr(security, 'reauthenticate', unexpected_reauth)
        assert asyncio.run(enable_control(EnableControl(), req))['mode'] == 'automatic'


@pytest.mark.parametrize('manual', [False, True])
def test_unverified_release_is_retried_before_dispatch_resumes(db, security, tmp_path, monkeypatch, manual):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from kwattson.plugins.base import CommandResult

    settings = demo_settings()
    settings.mode = 'automatic'
    db.save_settings(settings)
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    acknowledged = CommandResult(accepted=True, verified=True, detail={})
    unconfirmed = CommandResult(accepted=True, verified=False, detail={})
    device = SimpleNamespace(apply=AsyncMock(side_effect=[unconfirmed, acknowledged]),
                             release=AsyncMock(side_effect=[unconfirmed, acknowledged]))
    controller = Controller(db, SimpleNamespace(system=lambda *_: device), Notifications(db, security),
                            Runtime(data_dir=tmp_path, app_url='http://localhost:8080', dev_http=True, worker=False))
    command = {'mode': 'force_discharge', 'power_kw': 2, 'target_soc': 25}
    row = {'ts': now.isoformat(), 'hours': 0.5, 'reason': 'synthetic'}
    monkeypatch.setattr(controller, 'guards', lambda *_: [])
    monkeypatch.setattr(controller, 'latest_decision', lambda: {'id': 1})
    monkeypatch.setattr(controller, 'current_commands', lambda *_: ({'main': {'command': command}}, row))
    monkeypatch.setattr('kwattson.control.utcnow', lambda: now)

    assert not asyncio.run(controller.cycle(settings, now))['executed']
    assert db.settings().mode == 'automatic'
    from kwattson.config import stamp
    assert controller.recovery_status()['phase'] == 'release'
    assert controller.recovery_status()['retry_at'] == stamp(now + timedelta(seconds=30))
    assert not asyncio.run(controller.cycle(settings, now + timedelta(seconds=10)))['executed']
    assert device.apply.await_count == 1 and device.release.await_count == 1
    if not manual:
        assert not asyncio.run(controller.cycle(settings, now + timedelta(seconds=30)))['executed']
        assert device.apply.await_count == 1 and device.release.await_count == 2
        assert controller.recovery_status()['retry_at'] == stamp(now + timedelta(minutes=1))
    delay = timedelta(seconds=20) if manual else timedelta(minutes=1)
    assert asyncio.run(controller.cycle(settings, now + delay, retry_now=manual))['executed']
    assert device.apply.await_count == 2 and device.release.await_count == 2
    assert not db.meta('control_release_pending')
    assert db.meta('control_recovery') is None


def test_remembered_sign_in_survives_idle_limit(db, security):
    from fastapi import HTTPException

    from kwattson.config import stamp, utcnow

    password = 'synthetic-owner-passphrase'
    security.create_owner('fixture-user', password)
    ordinary, _ = security.login('fixture-user', password, '', 'fixture')
    remembered, _ = security.login('fixture-user', password, '', 'fixture', remember=True)
    db.execute('UPDATE sessions SET last_seen=?', (stamp(utcnow() - timedelta(hours=2)),))
    with pytest.raises(HTTPException):
        security.authenticate(ordinary)
    session = security.authenticate(remembered)
    assert datetime.fromisoformat(session['expires']) - datetime.fromisoformat(session['created_at']) == timedelta(days=30)


def test_automatic_export_stops_at_cutoff_and_keeps_later_windows(db, security, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from kwattson.ingest import store_system
    from kwattson.plugins.base import CommandResult, SystemReading
    from test_plan_adoption import rows, NOW

    settings = make_test_site()
    system = settings.systems[0]
    device = SimpleNamespace(apply_schedule=AsyncMock(return_value=CommandResult(True, True)))
    controller = Controller(db, SimpleNamespace(), Notifications(db, security),
                            Runtime(data_dir=tmp_path, app_url='http://localhost:8080', dev_http=True, worker=False))
    plan = rows(settings)
    plan[0]['systems'][system.id]['command'] = dict(mode='force_discharge', power_kw=2.71, target_soc=64)
    monkeypatch.setattr('kwattson.plans.intervals', lambda *_: plan)
    for minute, soc in [(0, 67), (19, 64), (20, 64)]:
        now = NOW + timedelta(minutes=minute)
        store_system(db, system.id, system.plugin, SystemReading(ts=now, time_verified=True, soc=soc))
        asyncio.run(controller.send_schedule(settings, system, device, {'id': 1}, now))
    assert device.apply_schedule.await_count == 2
    assert device.apply_schedule.await_args_list[0].args[0][0].mode == 'force_discharge'
    replacement = device.apply_schedule.await_args.args[0]
    assert replacement[0].mode == 'self_use'
    assert replacement[0].end == NOW + timedelta(minutes=30)
    assert any(c.mode == 'force_charge' for c in replacement)


def test_supervised_export_needs_live_readings_and_keeps_future_charge(db, security, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from kwattson import schedules
    from kwattson.ingest import store_system
    from kwattson.plugins.base import CommandResult, SystemReading
    from test_plan_adoption import rows, NOW

    settings = make_test_site()
    system = settings.systems[0]
    device = SimpleNamespace(software_export_stop=True,
                             apply_schedule=AsyncMock(return_value=CommandResult(True, True)),
                             verify_schedule=AsyncMock(return_value=CommandResult(True, True)))
    controller = Controller(db, SimpleNamespace(), Notifications(db, security),
                            Runtime(data_dir=tmp_path, app_url='http://localhost:8080', dev_http=True, worker=False))
    plan = rows(settings)
    for row in plan[1:5]:
        row['systems'][system.id]['command'] = dict(mode='force_discharge', power_kw=2.71, target_soc=64)
    monkeypatch.setattr('kwattson.plans.intervals', lambda *_: plan)

    def run(minute, soc=None):
        now = NOW + timedelta(minutes=minute)
        if soc is not None:
            store_system(db, system.id, system.plugin, SystemReading(ts=now, time_verified=True, soc=soc))
        asyncio.run(controller.send_schedule(settings, system, device, {'id': 1}, now))
        program = device.apply_schedule.await_args.args[0]
        assert any(c.mode == 'force_charge' for c in program)
        return [c for c in program if c.mode == 'force_discharge']

    assert not run(0, 85)  # No unattended future discharge.
    first, = run(30, 83)
    assert first.target_soc == 64
    assert first.end == NOW + timedelta(minutes=50)
    assert run(35) == [first]
    assert device.apply_schedule.await_count == 2
    renewed, = run(46, 80)
    assert renewed.end == NOW + timedelta(minutes=66)
    assert not run(57)  # No renewal from a stale measurement.
    near, = run(60, 65)
    assert NOW + timedelta(minutes=60) < near.end < NOW + timedelta(minutes=80)
    assert not run(65, 64)
    assert not run(70, 65)  # A small rebound must not rearm the same block.
    assert db.meta('control_active')[system.id]['mode'] == 'self_use'
    assert schedules.current(schedules.decode_commands(db.meta('control_schedules')[system.id]['commands']),
                             NOW + timedelta(minutes=70)).mode == 'self_use'


def test_supervised_short_export_releases_on_measured_stop(db, security, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from kwattson.ingest import store_system
    from kwattson.plugins.base import CommandResult, SystemReading
    from test_plan_adoption import NOW

    settings = make_test_site()
    system = settings.systems[0]
    device = SimpleNamespace(software_export_stop=True, apply=AsyncMock(return_value=CommandResult(True, True)),
                             release=AsyncMock(return_value=CommandResult(True, True)))
    controller = Controller(db, SimpleNamespace(system=lambda *_: device), Notifications(db, security),
                            Runtime(data_dir=tmp_path, app_url='http://localhost:8080', dev_http=True, worker=False))
    cmd = dict(mode='force_discharge', power_kw=2.71, target_soc=64)
    for minutes, soc in [(0, 65), (5, 64)]:
        now = NOW + timedelta(minutes=minutes)
        store_system(db, system.id, system.plugin, SystemReading(ts=now, time_verified=True, soc=soc))
        asyncio.run(controller.send(settings, system, cmd, 1, now, 'test', NOW, NOW + timedelta(minutes=25)))
    assert device.apply.await_count == 1
    assert device.apply.await_args.args[0].end < NOW + timedelta(minutes=20)
    device.release.assert_awaited_once()
