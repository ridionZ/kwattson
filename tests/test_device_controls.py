"""Owner controls: proof of parking, timed stopping and protected battery overrides."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from conftest import sunny_points
from kwattson import battery_manual, optimizer, vehicle_climate
from kwattson.config import Runtime, Vehicle, stamp, utcnow
from kwattson.control import Controller, commissioning_hash
from kwattson.ingest import combine, store_site, store_system
from kwattson.plugins.base import BatteryCommand, CommandResult, PluginError, SystemReading, VehicleClimate


@pytest.fixture
def car():
    return Vehicle(id='car', name='Example', plugin='mg_ismart', capacity_kwh=50,
                   plugin_config={'allow_climate_control': True})


@pytest.mark.parametrize('parked,verified,age', [(None, True, 0), (False, True, 0), (True, False, 0), (True, True, 180)])
def test_climate_never_starts_without_current_parked_proof(db, settings, car, parked, verified, age):
    now = utcnow()
    device = SimpleNamespace(read_climate=AsyncMock(return_value=VehicleClimate(now - timedelta(seconds=age), verified, parked)),
                             set_climate=AsyncMock())
    devices = SimpleNamespace(vehicle=lambda *_: device)
    with pytest.raises(PluginError, match='parked'):
        asyncio.run(vehicle_climate.request(db, settings, devices, car, now, enabled=True))
    device.set_climate.assert_not_called()
    assert db.one('SELECT * FROM commands') is None


def test_climate_start_is_pending_until_new_status_and_timer_survives_reload(db, settings, car):
    now = utcnow()
    device = SimpleNamespace(read_climate=AsyncMock(return_value=VehicleClimate(now, True, True, 'off')),
                             set_climate=AsyncMock())
    devices = SimpleNamespace(vehicle=lambda *_: device)
    notify = SimpleNamespace(emit=Mock())
    settings.vehicles = [car]

    async def run():
        command = await vehicle_climate.request(db, settings, devices, car, now, enabled=True, temperature_c=22, minutes=5)
        assert db.one('SELECT status FROM commands WHERE id=?', (command,))['status'] == 'pending'
        assert not vehicle_climate.verify(db, car.id, now)
        device.read_climate.return_value = VehicleClimate(now + timedelta(seconds=31), True, True, 'on')
        await vehicle_climate.refresh(db, settings, devices, car, now + timedelta(seconds=31))
        assert db.one('SELECT status FROM commands WHERE id=?', (command,))['status'] == 'verified'
        assert db.meta(vehicle_climate.KEY)[car.id]['until'] == stamp(now + timedelta(minutes=5))
        # No in-memory timer is needed: a later monitor call recovers it from the database.
        device.read_climate.return_value = VehicleClimate(now + timedelta(minutes=5), True, True, 'on')
        await vehicle_climate.monitor(db, settings, devices, notify, now + timedelta(minutes=5))
        device.set_climate.assert_awaited_with(False, 22)
        stop = db.one('SELECT * FROM commands ORDER BY id DESC LIMIT 1')
        assert stop['action'] == 'ev_climate_stop' and stop['status'] == 'pending'
        device.read_climate.return_value = VehicleClimate(now + timedelta(minutes=5, seconds=31), True, True, 'off')
        await vehicle_climate.refresh(db, settings, devices, car, now + timedelta(minutes=5, seconds=31))
        assert db.one('SELECT status FROM commands WHERE id=?', (stop['id'],))['status'] == 'verified'
        assert 'until' not in db.meta(vehicle_climate.KEY)[car.id]
    asyncio.run(run())


def test_uncertain_climate_receipt_retains_stop_timer_and_bounds_retries(db, settings, car):
    now = utcnow()
    device = SimpleNamespace(read_climate=AsyncMock(return_value=VehicleClimate(now, True, True, 'off')),
                             set_climate=AsyncMock(side_effect=TimeoutError))
    devices = SimpleNamespace(vehicle=lambda *_: device)
    notify = SimpleNamespace(emit=Mock())
    settings.vehicles = [car]

    async def run():
        with pytest.raises(TimeoutError):
            await vehicle_climate.request(db, settings, devices, car, now, enabled=True, minutes=5)
        assert db.meta(vehicle_climate.KEY)[car.id]['until']
        for seconds in (300, 320, 400, 500, 520, 800, 850):
            at = now + timedelta(seconds=seconds)
            device.read_climate.return_value = VehicleClimate(at, True, True, 'on')
            await vehicle_climate.monitor(db, settings, devices, notify, at)
        assert device.set_climate.await_count == 4  # one uncertain start; at most three stops
        assert 'until' not in db.meta(vehicle_climate.KEY)[car.id]
        assert notify.emit.called
    asyncio.run(run())


def ready_controller(db, settings, tmp_path):
    settings.mode = 'automatic'
    settings.tariffs = [t for t in settings.tariffs if t.status == 'active']
    settings.systems[0].controllable = True
    db.save_settings(settings)
    now = utcnow().replace(second=0, microsecond=0)
    reading = SystemReading(now, True, soc=90, import_kw=.5, export_kw=0, load_kw=.5, pv_kw=0, charge_kw=0, discharge_kw=0)
    store_system(db, 'main', 'simulator', reading)
    store_site(db, combine(settings, {'main': reading}))
    optimizer.plan(db, settings, 0, sunny_points(now, hours=24, peak_kw=0), {}, now=now)
    db.set_meta('control_commissioned', {'hash': commissioning_hash(settings)})
    device = SimpleNamespace(supports_battery_schedule=True, apply_schedule=AsyncMock(return_value=CommandResult(True, True, {})),
                             verify_schedule=AsyncMock(return_value=CommandResult(True, True, {})),
                             release=AsyncMock(return_value=CommandResult(True, True, {})))
    notify = SimpleNamespace(emit=Mock())
    controller = Controller(db, SimpleNamespace(system=lambda *_: device), notify, Runtime(data_dir=tmp_path, worker=False))
    return now, controller, device


def test_temporary_battery_mode_is_sent_once_verified_and_expires_to_plan(db, settings, tmp_path):
    now, controller, device = ready_controller(db, settings, tmp_path)
    system = settings.systems[0]
    record = battery_manual.request(db, settings, system, now, mode='hold', minutes=15)

    async def run():
        result = await controller.cycle(settings, now)
        assert result['executed'], result
        assert device.apply_schedule.await_count == 1
        assert any(c.mode == 'hold' and c.end == now + timedelta(minutes=15) for c in device.apply_schedule.call_args.args[0])
        await controller.cycle(settings, now + timedelta(seconds=30))
        assert device.apply_schedule.await_count == 1
        await controller.cycle(settings, now + timedelta(minutes=6))
        device.verify_schedule.assert_awaited_once()
        store_system(db, 'main', 'simulator', SystemReading(now + timedelta(minutes=15), True, soc=90, import_kw=0, export_kw=0))
        await controller.cycle(settings, now + timedelta(minutes=15))
        assert not db.meta(battery_manual.KEY)
        assert device.apply_schedule.await_count == 2
        assert db.one('SELECT status FROM commands WHERE id=?', (db.rows("SELECT id FROM commands WHERE action='manual_hold'")[0]['id'],))['status'] == 'verified'
        assert record['end'] == stamp(now + timedelta(minutes=15))
    asyncio.run(run())


def test_manual_battery_still_obeys_stale_guards_and_owner_stop(db, settings, tmp_path):
    now, controller, device = ready_controller(db, settings, tmp_path)
    battery_manual.request(db, settings, settings.systems[0], now, mode='force_charge', minutes=15)
    db.execute('DELETE FROM system_readings')
    result = asyncio.run(controller.cycle(settings, now))
    assert not result['executed'] and any('stale' in r for r in result['reasons'])
    device.apply_schedule.assert_not_called()
    asyncio.run(controller.stop(settings, 'Owner stop'))
    assert not db.meta(battery_manual.KEY)


def test_export_protects_overnight_car_reserve_and_power_limits(db, settings, tmp_path):
    now, _, _ = ready_controller(db, settings, tmp_path)
    system = settings.systems[0]
    floor = battery_manual.export_floor(db, settings, system, now, now + timedelta(minutes=15))
    result = battery_manual.request(db, settings, system, now, mode='force_discharge', minutes=15, target_pct=15)
    assert result['target_soc'] >= floor
    with pytest.raises(PluginError, match='power'):
        battery_manual.request(db, settings, system, now, mode='force_charge', minutes=15, power_kw=100)
    store_system(db, 'main', 'simulator', SystemReading(now, True, soc=15, pv_kw=0))
    with pytest.raises(PluginError, match='protected'):
        battery_manual.request(db, settings, system, now, mode='force_discharge', minutes=15)


def test_manual_overlay_preserves_future_plan_and_has_no_overlapping_commands():
    now = utcnow().replace(second=0, microsecond=0)
    base = [BatteryCommand('self_use', now, now + timedelta(hours=1)),
            BatteryCommand('force_discharge', now + timedelta(hours=1), now + timedelta(hours=2), 3, 40)]
    manual = BatteryCommand('force_charge', now, now + timedelta(minutes=15), 2, 90)
    program = battery_manual.overlay(base, manual)
    assert [c.mode for c in program] == ['force_charge', 'self_use', 'force_discharge']
    assert all(a.end <= b.start for a, b in zip(program, program[1:]))
    assert program[-1] == base[-1]


def test_manual_until_spans_midnight_and_reinstalls_only_the_next_day_program(db, settings, tmp_path):
    now, controller, device = ready_controller(db, settings, tmp_path)
    now = now.astimezone(settings.zone).replace(hour=23, minute=0)
    system = settings.systems[0]
    def fresh(at):
        store_system(db, 'main', 'simulator', SystemReading(at, True, soc=90, import_kw=0, export_kw=0))
        optimizer.plan(db, settings, 0, sunny_points(at, hours=24, peak_kw=0), {}, now=at)
    fresh(now)
    end = now + timedelta(hours=2)
    record = battery_manual.request(db, settings, system, now, mode='hold', end_at=end)
    async def run():
        assert (await controller.cycle(settings, now))['executed']
        first = device.apply_schedule.call_args.args[0]
        assert all(c.start.astimezone(settings.zone).date() == now.date() for c in first)
        assert max(c.end for c in first) < end
        later = now + timedelta(minutes=61)
        fresh(later)
        assert (await controller.cycle(settings, later))['executed']
        assert device.apply_schedule.await_count == 2
        assert db.meta(battery_manual.KEY)[system.id]['end'] == record['end'] == stamp(end)
        second = device.apply_schedule.call_args.args[0]
        assert any(c.mode == 'hold' and c.end == end for c in second)
    asyncio.run(run())


def test_long_manual_mode_on_short_command_device_refreshes_bounded_commands(db, settings, tmp_path):
    now, controller, device = ready_controller(db, settings, tmp_path)
    device.supports_battery_schedule = False
    device.apply = AsyncMock(return_value=CommandResult(True, True))
    battery_manual.request(db, settings, settings.systems[0], now, mode='hold', minutes=120)
    async def run():
        assert (await controller.cycle(settings, now))['executed']
        first = device.apply.call_args.args[0]
        assert first.end - first.start <= timedelta(minutes=20)
        later = now + timedelta(minutes=13)
        store_system(db, 'main', 'simulator', SystemReading(later, True, soc=90, import_kw=0, export_kw=0))
        assert (await controller.cycle(settings, later))['executed']
        assert device.apply.await_count == 2
    asyncio.run(run())


def test_read_outage_keeps_verified_schedule_briefly_but_mismatch_pauses_immediately(db, settings, tmp_path):
    now, controller, device = ready_controller(db, settings, tmp_path)
    decision = controller.latest_decision()
    async def run():
        await controller.send_schedule(settings, settings.systems[0], device, decision, now)
        device.verify_schedule.return_value = CommandResult(True, False, {'read_back_unavailable': True})
        assert (await controller.send_schedule(settings, settings.systems[0], device, decision, now + timedelta(minutes=6)))['status'] == 'confirmation pending'
        device.release.assert_not_awaited()
        device.verify_schedule.return_value = CommandResult(True, False, {'read_back_unavailable': False})
        assert (await controller.send_schedule(settings, settings.systems[0], device, decision, now + timedelta(minutes=7)))['status'] == 'unverified'
        device.release.assert_awaited()
    asyncio.run(run())


def test_read_outage_grace_has_a_deadline(db, settings, tmp_path):
    now, controller, device = ready_controller(db, settings, tmp_path)
    decision = controller.latest_decision()
    async def run():
        await controller.send_schedule(settings, settings.systems[0], device, decision, now)
        device.verify_schedule.return_value = CommandResult(True, False, {'read_back_unavailable': True})
        result = await controller.send_schedule(settings, settings.systems[0], device, decision, now + timedelta(minutes=10))
        assert result['status'] == 'unverified'
        device.release.assert_awaited()
    asyncio.run(run())


def test_overview_uses_current_step_and_command_not_first_plan_action(db,settings,tmp_path):
    from kwattson.control import current_status
    now,controller,_=ready_controller(db,settings,tmp_path)
    decision=controller.latest_decision()
    db.execute("UPDATE decision_intervals SET action='force_charge',reason='Current interval',import_kwh=2 WHERE decision_id=? AND ts=?",(decision['id'],stamp(now)))
    decision['summary']['action']='self_use'
    db.set_meta('control_active',{'main':dict(mode='force_charge',start=stamp(now),end=stamp(now+timedelta(minutes=20)),command_id=1)})
    status=current_status(db,settings,decision,now,[])
    assert status['phase']=='confirmed' and status['mode']=='force_charge'
    assert status['plan_action']=='force_charge' and status['planned_import_kw']>0
    settings.mode='monitor';db.set_meta('control_active',{})
    status=current_status(db,settings,decision,now,[])
    assert status['phase']=='monitor' and status['mode'] is None
    assert status['plan_action']=='force_charge'  # Remains explicitly forecast-only.


def test_overview_detects_measured_grid_charging_even_with_control_off(db,settings,tmp_path):
    from kwattson.control import current_status
    now,controller,_=ready_controller(db,settings,tmp_path)
    reading=SystemReading(now,True,soc=39,pv_kw=8.051,charge_kw=10.889,discharge_kw=0,import_kw=3.448,export_kw=0,load_kw=.61)
    store_site(db,combine(settings,{'main':reading}))
    settings.mode='monitor'
    status=current_status(db,settings,controller.latest_decision(),now,[])
    assert status['mode'] is None and status['phase']=='monitor'
    assert status['measured_grid_charge_kw']==pytest.approx(2.838)
    assert current_status(db,settings,None,now+timedelta(minutes=20),[])['measured_grid_charge_kw'] is None
    db.execute("UPDATE site_readings SET systems=json_set(systems,'$.main.pv_kw',NULL)")
    assert current_status(db,settings,None,now,[])['measured_grid_charge_kw'] is None
