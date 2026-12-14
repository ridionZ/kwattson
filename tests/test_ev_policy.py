"""Temporary charging restrictions use fake devices; normal plug-in stays unmanaged."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from kwattson import ev_charging, ev_policy, forecast, home_charging
from kwattson.config import UTC, Vehicle, stamp
from kwattson.ingest import store_vehicle
from kwattson.plugins.base import VehicleReading

NOW = datetime(2026, 12, 14, 8, tzinfo=UTC)


def setup(db, settings):
    car = Vehicle(id='car', name='Car', plugin='mg_ismart', capacity_kwh=50, charger_kw=2,
                  plugin_config={'allow_charge_schedule': True, 'allow_charge_stop': True})
    settings.vehicles = [car]
    db.save_settings(settings)
    plugin = SimpleNamespace(start_charging=AsyncMock(), stop_charging=AsyncMock())
    devices = SimpleNamespace(vehicle=lambda *_: plugin)
    notify = SimpleNamespace(emit=Mock())
    return car, plugin, devices, notify


def reading(db, car, at, *, charging=True, plugged=True, home=True, soc=83.2):
    store_vehicle(db, car.id, car.plugin, VehicleReading(at, False, soc=soc, charging=charging,
                  plugged_in=plugged, at_home=home, home_source='gps', charge_kw=2 if charging else 0))


def tick(db, settings, devices, notify, at):
    asyncio.run(ev_charging.monitor(db, settings, devices, notify, at))


def test_default_has_no_control_even_on_paid_power(db, settings):
    car, plugin, devices, notify = setup(db, settings)
    reading(db, car, NOW)
    tick(db, settings, devices, notify, NOW)
    plugin.start_charging.assert_not_called()
    plugin.stop_charging.assert_not_called()
    assert ev_policy.status(db, car.id, NOW)['mode'] == 'unrestricted'


def test_free_day_pauses_paid_charge_resumes_free_and_expires_once(db, settings, monkeypatch):
    car, plugin, devices, notify = setup(db, settings)
    reading(db, car, NOW)
    identity = ev_policy.enable(db, car, NOW)
    assert ev_policy.enable(db, car, NOW+timedelta(minutes=1)) == identity
    assert ev_policy.status(db, car.id, NOW)['expires'] == stamp(NOW+timedelta(hours=24))
    monkeypatch.setattr('kwattson.ev_schedule.grid_allowed_now', lambda *_: False)
    monkeypatch.setattr('kwattson.ev_schedule.surplus_permission', lambda *_: (False, 0, 'No free home energy.'))
    tick(db, settings, devices, notify, NOW)
    tick(db, settings, devices, notify, NOW+timedelta(seconds=20))
    plugin.stop_charging.assert_awaited_once()
    at = NOW+timedelta(minutes=1)
    reading(db, car, at, charging=False)
    tick(db, settings, devices, notify, at)
    assert db.one('SELECT status FROM commands')['status'] == 'verified'
    monkeypatch.setattr('kwattson.ev_schedule.grid_allowed_now', lambda *_: True)
    at += timedelta(minutes=1)
    reading(db, car, at, charging=False)
    tick(db, settings, devices, notify, at)
    plugin.start_charging.assert_awaited_once()
    reading(db, car, at+timedelta(seconds=30))
    tick(db, settings, devices, notify, at+timedelta(seconds=30))
    end = NOW+timedelta(hours=24)
    reading(db, car, end)
    tick(db, settings, devices, notify, end)
    assert ev_policy.status(db, car.id, end)['mode'] == 'unrestricted'
    plugin.start_charging.assert_awaited_once()


@pytest.mark.parametrize('expiry', [False, True])
def test_cancel_or_expiry_restores_only_its_own_pause(db, settings, monkeypatch, expiry):
    car, plugin, devices, notify = setup(db, settings)
    reading(db, car, NOW)
    ev_policy.enable(db, car, NOW)
    monkeypatch.setattr('kwattson.ev_schedule.grid_allowed_now', lambda *_: False)
    monkeypatch.setattr('kwattson.ev_schedule.surplus_permission', lambda *_: (False, 0, 'Paid power.'))
    tick(db, settings, devices, notify, NOW)
    at = NOW+timedelta(hours=24) if expiry else NOW+timedelta(minutes=1)
    reading(db, car, at, charging=False)
    if not expiry:
        ev_policy.disable(db, car.id, at)
    tick(db, settings, devices, notify, at)
    plugin.start_charging.assert_awaited_once()
    reading(db, car, at+timedelta(seconds=30))
    tick(db, settings, devices, notify, at+timedelta(seconds=30))
    assert ev_policy.status(db, car.id, at+timedelta(seconds=30))['mode'] == 'unrestricted'


def test_away_and_new_connection_never_resume_old_pause(db, settings, monkeypatch):
    car, plugin, devices, notify = setup(db, settings)
    reading(db, car, NOW)
    ev_policy.enable(db, car, NOW)
    monkeypatch.setattr('kwattson.ev_schedule.grid_allowed_now', lambda *_: False)
    monkeypatch.setattr('kwattson.ev_schedule.surplus_permission', lambda *_: (False, 0, 'Paid power.'))
    tick(db, settings, devices, notify, NOW)
    reading(db, car, NOW+timedelta(minutes=1), charging=False, plugged=False, home=None)
    tick(db, settings, devices, notify, NOW+timedelta(minutes=1))
    monkeypatch.setattr('kwattson.ev_schedule.grid_allowed_now', lambda *_: True)
    reading(db, car, NOW+timedelta(minutes=2), charging=False)
    tick(db, settings, devices, notify, NOW+timedelta(minutes=2))
    plugin.start_charging.assert_not_called()
    records = db.meta(home_charging.KEY)
    records[car.id]['rejected'] = 'Sustained power mismatch'
    db.set_meta(home_charging.KEY, records)
    reading(db, car, NOW+timedelta(minutes=3))
    tick(db, settings, devices, notify, NOW+timedelta(minutes=3))
    plugin.stop_charging.assert_awaited_once()
    assert ev_policy.status(db, car.id, NOW)['state'] == 'suspended'


@pytest.mark.parametrize('soc,charging,expected', [(83.2, False, False),(51,False,False),
                                                  (50,False,True),(45,False,True),(83.2,True,True)])
def test_forecast_uses_soc_threshold_and_observed_charge(db, settings, soc, charging, expected):
    car, *_ = setup(db, settings)
    car.target_pct = 100
    car.schedule.days = [NOW.astimezone(settings.zone).weekday()]
    car.schedule.start_hour = NOW.astimezone(settings.zone).hour
    reading(db, car, NOW, charging=charging, soc=soc)
    slots = [(NOW+timedelta(minutes=30*i), .5) for i in range(48)]
    energy, planned, info = forecast.ev_plan(db, settings, NOW, slots, [], [])
    assert (sum(energy) > 0) == expected
    if charging:
        assert sum(energy) == pytest.approx((100-soc)/100*car.capacity_kwh/car.charger_efficiency)
    assert sum(planned) == 0
    assert info[car.id]['soc'] == soc


def test_explicit_plan_overrides_high_soc_threshold(db, settings):
    car, *_ = setup(db, settings)
    reading(db, car, NOW, charging=False)
    session = dict(id=1, kind='ev_charge_now', starts=stamp(NOW), expires=stamp(NOW+timedelta(hours=2)),
                   data=dict(vehicle_id=car.id, target_pct=100, stop_at_limit=True))
    energy, planned, _ = forecast.ev_plan(db, settings, NOW, [(NOW,.5)], [], [session])
    assert energy[0] > 0
    assert planned == energy


def test_unconfirmed_commands_are_bounded_and_alert_once(db, settings, monkeypatch):
    car, plugin, devices, notify = setup(db, settings)
    reading(db, car, NOW)
    ev_policy.enable(db, car, NOW)
    monkeypatch.setattr('kwattson.ev_schedule.grid_allowed_now', lambda *_: False)
    monkeypatch.setattr('kwattson.ev_schedule.surplus_permission', lambda *_: (False, 0, 'Paid power.'))
    for minute in (0, 1, 5, 10, 15, 30):
        at = NOW+timedelta(minutes=minute)
        reading(db, car, at)
        tick(db, settings, devices, notify, at)
    assert plugin.stop_charging.await_count == 2
    notify.emit.assert_called_once()
    assert ev_policy.status(db, car.id, at)['state'] == 'needs_attention'


def test_full_or_manually_stopped_car_is_not_restarted(db, settings, monkeypatch):
    car, plugin, devices, notify = setup(db, settings)
    reading(db, car, NOW, charging=False, soc=100)
    ev_policy.enable(db, car, NOW)
    monkeypatch.setattr('kwattson.ev_schedule.grid_allowed_now', lambda *_: True)
    tick(db, settings, devices, notify, NOW)
    end = NOW+timedelta(hours=24)
    reading(db, car, end, charging=False, soc=100)
    tick(db, settings, devices, notify, end)
    plugin.start_charging.assert_not_called()
    assert ev_policy.status(db, car.id, end)['mode'] == 'unrestricted'


def test_free_day_forecast_has_no_paid_windows(db, settings, monkeypatch):
    car, *_ = setup(db, settings)
    reading(db, car, NOW)
    ev_policy.enable(db, car, NOW)
    monkeypatch.setattr('kwattson.optimizer.free_top_up_flags', lambda settings, points, prices, used: [False]*len(points))
    row = ev_policy.forecast_session(db, settings, car, NOW, ev_policy.latest(db, car.id))
    assert row['data']['charge_windows'] == []
    slots = [(NOW+timedelta(minutes=30*i), .5) for i in range(4)]
    total, planned, _ = forecast.ev_plan(db, settings, NOW, slots, [], [ev_policy.latest(db, car.id)])
    assert sum(total) == sum(planned) == 0


def test_existing_command_settles_before_policy_takes_over(db, settings, monkeypatch):
    car, plugin, devices, notify = setup(db, settings)
    reading(db, car, NOW)
    asyncio.run(ev_charging.request_control(db, settings, devices, car, NOW, stop=False))
    ev_policy.enable(db, car, NOW+timedelta(seconds=1))
    tick(db, settings, devices, notify, NOW+timedelta(seconds=2))
    assert ev_policy.status(db, car.id, NOW)['state'] == 'waiting'
    assert ev_policy.latest(db, car.id)
    plugin.stop_charging.assert_not_called()


def test_away_override_wins_even_with_positive_gps(db, settings):
    from kwattson.db import encode
    car, plugin, devices, notify = setup(db, settings)
    reading(db, car, NOW)
    ev_policy.enable(db, car, NOW)
    db.execute('INSERT INTO overrides(created_at,starts,expires,kind,data) VALUES(?,?,?,?,?)',
               (stamp(NOW),stamp(NOW),stamp(NOW+timedelta(hours=1)),'ev_away',encode({'vehicle_id':car.id})))
    tick(db, settings, devices, notify, NOW)
    assert ev_policy.status(db, car.id, NOW)['state'] == 'suspended'
    plugin.start_charging.assert_not_called()
    plugin.stop_charging.assert_not_called()


def test_crossing_threshold_requests_review_without_reviewing_every_soc_poll(db, settings):
    from kwattson.devices import Devices
    car, *_ = setup(db, settings)
    reading(db, car, NOW, charging=False, soc=83)
    devices = Devices(db, SimpleNamespace())
    plugin = SimpleNamespace(read=AsyncMock())
    devices.vehicle = lambda *_: plugin
    for minute, soc, changed in [(1,82,False),(2,50,True),(3,49,False),(4,51,True)]:
        plugin.read.return_value = VehicleReading(NOW+timedelta(minutes=minute),False,
                       soc=soc,charging=False,plugged_in=True,at_home=True)
        assert asyncio.run(devices.poll_vehicles(settings)) == changed


def test_runtime_policy_evidence_does_not_replace_the_energy_plan(db, settings):
    from kwattson.db import encode
    from kwattson.plans import policy
    car, *_ = setup(db, settings)
    identity = ev_policy.enable(db, car, NOW)
    before = policy(db, settings, NOW)
    data = ev_policy.latest(db,car.id)['data']
    data.update(state='paused', paused_by_policy=True, surplus_guard={'bad_samples':2})
    db.execute('UPDATE overrides SET data=? WHERE id=?',(encode(data),identity))
    assert policy(db,settings,NOW) == before
    ev_policy.disable(db,car.id,NOW)
    assert policy(db,settings,NOW) != before
