import gzip
import sqlite3
from datetime import datetime, timedelta

from conftest import ZONE, sunny_points
from kwattson import forecast, optimizer, plans
from kwattson.config import stamp
from kwattson.db import decode, encode
from kwattson.plugins.foxess import _same_schedule
from kwattson.retention import daily_backup, prune
import pytest

NOW = datetime(2026, 11, 22, 9, tzinfo=ZONE)


def test_forecast_roundtrip_preserves_risk_adjusted_planner_inputs(db, settings):
    settings.forecast.risk = 'optimistic'
    settings.site.weather_enabled = False
    fid, original, _ = forecast.build(db, settings, NOW)
    restored = forecast.planning_points(db, fid)
    assert any(p['load_kwh'] != p['house_kwh'] + p['ev_kwh'] for p in original)
    for before, after in zip(original, restored):
        for key in ('load_kwh', 'planned_ev_kwh', 'solar_by_system', 'house_kwh', 'ev_kwh', 'ts'):
            assert after[key] == before[key]
    old_id = db.execute('INSERT INTO forecasts(created_at,version,model) VALUES(?,?,?)', (stamp(NOW), 'old', '{}'))
    with pytest.raises(ValueError, match='older forecast'):
        forecast.planning_points(db, old_id)


def test_timeline_accepts_split_readback_but_rejects_gaps_overlap_and_limits():
    group = dict(startHour=8, startMinute=0, endHour=11, endMinute=0,
                 workMode='ForceCharge', extraParam=dict(minSocOnGrid=15, maxSoc=90, fdPwr=2000))
    first, second = {**group, 'endHour': 10}, {**group, 'startHour': 10}
    def matches(last):
        return _same_schedule([group], dict(enable=1, groups=[first, last]), NOW)
    assert matches(second)
    assert not matches({**second, 'startMinute': 1})
    assert not matches({**second, 'startHour': 9})
    assert not matches({**second, 'extraParam': {**group['extraParam'], 'fdPwr': 3000}})
    assert not matches({**second, 'endHour': 'bad'})


def test_retention_existing_database_active_and_legacy_runs(db, settings, tmp_path):
    settings.storage_profile = 'compact'
    for days, adopted, checkpoint in [(181, True, False), (30, None, False), (8, True, False),
                                      (3, False, True), (3, False, False), (1, False, False)]:
        at = NOW - timedelta(days=days)
        model = {'checkpoint': stamp(at)} if checkpoint else {}
        fid = db.execute('INSERT INTO forecasts(created_at,version,model) VALUES(?,?,?)', (stamp(at), 'test', encode(model)))
        db.execute('INSERT INTO forecast_points VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (fid, stamp(at), 0, .5, 0, 0, 0, 0, 0, 0, 0, None, None, '', '', 0, '{}'))
        summary = {} if adopted is None else {'adopted': adopted}
        did = db.execute('INSERT INTO decisions(created_at,version,forecast_id,mode,tariff_id,input_hash,inputs,summary) VALUES(?,?,?,?,?,?,?,?)',
                         (stamp(at), 'test', fid, 'monitor', 'test', '', '{}', encode(summary)))
        db.execute('INSERT INTO decision_intervals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (did, stamp(at), .5, '', '', *([0] * 16), '', '{}'))
    db.set_meta('active_plan', dict(decision_id=1, candidate_id=6))
    prune(db, settings, NOW)
    assert [r['forecast_id'] for r in db.rows('SELECT forecast_id FROM forecast_points ORDER BY forecast_id')] == [1, 3, 4, 6]
    assert [r['decision_id'] for r in db.rows('SELECT decision_id FROM decision_intervals ORDER BY decision_id')] == [1, 3, 6]
    assert prune(db, settings, NOW)['decision_intervals'] == 0
    archive = daily_backup(db, tmp_path / 'backups', NOW.date(), 3)
    restored = tmp_path / 'restored.sqlite3'
    restored.write_bytes(gzip.decompress(archive.read_bytes()))
    with sqlite3.connect(restored) as c:
        assert c.execute('PRAGMA integrity_check').fetchone() == ('ok',)
        assert c.execute('SELECT COUNT(*) FROM decision_intervals').fetchone() == (3,)


def test_cold_start_challenger_is_scored_both_ways(db, settings):
    settings.site.weather_enabled = False
    def observation(at):
        db.execute('INSERT INTO intervals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (stamp(at), 'meter', 0, 2, 0, 2, 0, 0, 0, 60, 0, 1800, 'observed'))
    observation(NOW - timedelta(days=1))
    fid, baseline, _ = forecast.build(db, settings, NOW)
    settings.forecast.apply_observed_corrections = True
    aid, adjusted, _ = forecast.build(db, settings, NOW)
    assert baseline[0]['house_kwh'] < adjusted[0]['house_kwh'] < 2
    observation(NOW)
    first = forecast.score_run(db, fid, NOW + timedelta(hours=1))
    other = forecast.score_run(db, aid, NOW + timedelta(hours=1))
    assert abs(first['alternate_house_mae_kwh'] - other['house_mae_kwh']) < 1e-5
    assert abs(other['alternate_house_mae_kwh'] - first['house_mae_kwh']) < 1e-5


def test_solar_correction_uses_prior_unadjusted_forecasts_only(db, settings):
    for n in (1, 2):
        at = NOW - timedelta(minutes=30 * n + 30)
        db.execute('INSERT INTO intervals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (stamp(at), 'meter', 1.4, .5, 0, 0, .9, 0, 0, 60, 0, 1800, 'observed'))
        for created, pv in ((at - timedelta(minutes=5), 1.2), (at + timedelta(minutes=1), 8)):
            model = {'corrections_applied': True, 'correction_trial': {stamp(at): [0, 1]}}
            fid = db.execute('INSERT INTO forecasts(created_at,version,model) VALUES(?,?,?)', (stamp(created), 'test', encode(model)))
            db.execute('INSERT INTO forecast_points VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (fid, stamp(at), 0, .5, 0, 0, 0, 0, pv, 0, pv, None, None, '', '', 0, '{}'))
    assert forecast.recent_solar_ratio(db, settings, NOW) == 1.4
    db.execute('UPDATE intervals SET limited_s=120')
    assert forecast.recent_solar_ratio(db, settings, NOW) == 1


def test_lightweight_review_cannot_extend_failed_or_expired_solve(db, settings):
    from kwattson.ingest import store_system
    from kwattson.plugins.base import SystemReading
    settings.systems[0].controllable = True
    def reading(at):
        store_system(db, 'main', 'simulator', SystemReading(ts=at, time_verified=True, soc=50))
    reading(NOW)
    res = optimizer.plan(db, settings, 0, sunny_points(NOW), {}, now=NOW)
    candidate = db.one('SELECT * FROM decisions WHERE id=?', (res['id'],))
    candidate['summary'] = decode(candidate['summary'])
    plans.consider(db, settings, None, candidate, NOW)
    later = NOW + timedelta(minutes=16)
    assert not plans.check_current(db, settings, later)
    reading(later)
    assert plans.check_current(db, settings, later)
    assert db.meta('active_plan')['reviewed_at'] == stamp(later)
    assert not plans.check_current(db, settings, NOW + timedelta(hours=1))
    plans.invalidate_review(db)
    assert not plans.check_current(db, settings, later)


def test_replay_uses_common_forecast_and_preserves_reserve(db, settings):
    from copy import deepcopy
    from conftest import solarmax
    settings = solarmax(settings)
    settings.systems[0].controllable = True
    now = NOW.replace(hour=18)
    result = optimizer.plan(db, settings, 0, sunny_points(now, peak_kw=0), {},
                            now=now, initial={'main': 32}, overrides=[])
    proposed = db.one('SELECT * FROM decisions WHERE id=?', (result['id'],))
    proposed['summary'] = decode(proposed['summary'])
    rows = plans.intervals(db, proposed['id'])
    old = deepcopy(rows)
    for row in old:
        row['cost'] += 20
        row['solar_kwh'] += 20
    gain, _ = plans.economics(db, settings, proposed, proposed, old, rows, now)
    assert abs(gain) < 1e-8
    for row in old:
        row['systems']['main']['command'] = dict(mode='force_discharge', target_soc=15, power_kw=8)
    _, unsafe = plans.economics(db, settings, proposed, proposed, old, rows, now)
    assert unsafe


def test_compact_samples_raw_payloads_per_device_and_slot(db, settings):
    settings.storage_profile = 'compact'
    db.save_settings(settings)
    for source in ('system:a', 'vehicle:a'):
        for minute in (0, 5, 29, 30):
            db.raw(source, {'minute': minute}, stamp(NOW + timedelta(minutes=minute)))
    assert db.one('SELECT count(*) n FROM raw_readings')['n'] == 4
    settings.storage_profile = 'diagnostic'
    db.save_settings(settings)
    db.raw('system:a', {'minute': 32}, stamp(NOW + timedelta(minutes=32)))
    assert db.one('SELECT count(*) n FROM raw_readings')['n'] == 5


def test_review_checks_falling_bias_against_latest_solve(db, settings, monkeypatch):
    fid = db.execute('INSERT INTO forecasts(created_at,version,model) VALUES(?,?,?)',
                     (stamp(NOW), 'test', encode({'house_bias_kw': 1.5})))
    result = optimizer.plan(db, settings, fid, sunny_points(NOW), {}, now=NOW, initial={'main': 20})
    candidate = db.one('SELECT * FROM decisions WHERE id=?', (result['id'],))
    candidate['summary'] = decode(candidate['summary'])
    plans.consider(db, settings, None, candidate, NOW)
    monkeypatch.setattr(forecast, 'recent_house_signal', lambda *_: (1.6, None))
    assert plans.check_current(db, settings, NOW + timedelta(minutes=15))
    monkeypatch.setattr(forecast, 'recent_house_signal', lambda *_: (1.6, 'hot'))
    assert not plans.check_current(db, settings, NOW + timedelta(minutes=20))
    monkeypatch.setattr(forecast, 'recent_house_signal', lambda *_: (0, None))
    assert not plans.check_current(db, settings, NOW + timedelta(minutes=30))


def test_free_energy_recovery_can_bypass_saving_threshold(db, settings):
    from conftest import solarmax
    from copy import deepcopy
    settings = solarmax(settings)
    settings.systems[0].controllable = True
    settings.forecast.plan_change_aud = 20
    now = NOW.replace(hour=11, minute=10)
    result = optimizer.plan(db, settings, 0, sunny_points(now, hours=24, peak_kw=0), {},
                            now=now, initial={'main': 8}, overrides=[])
    candidate = db.one('SELECT * FROM decisions WHERE id=?', (result['id'],))
    candidate['summary'] = decode(candidate['summary'])
    rows = plans.intervals(db, result['id'])
    old = deepcopy(rows)
    for row in old:
        if row['buy_rate'] == 0:
            row['systems']['main']['command'] = dict(mode='self_use', power_kw=0)
    gain, protect = plans.economics(db, settings, candidate, candidate, old, rows, now)
    assert 0 <= gain < settings.forecast.plan_change_aud
    assert protect


def test_free_energy_recovery_can_trade_export_credit_for_a_full_battery(db, settings):
    from copy import deepcopy
    from test_free_import_economics import setup, points, START
    settings = setup(settings, capacity=42, charge=10.9)
    settings.systems[0].controllable = True
    source = points([(11, 1)] * 3 + [(4, 1)] * 3 + [(0, 2)] * 6)
    result = optimizer.plan(db, settings, 0, source, {}, now=START, initial={'main':14}, overrides=[])
    candidate = db.one('SELECT * FROM decisions WHERE id=?', (result['id'],))
    candidate['summary'] = decode(candidate['summary'])
    new = plans.intervals(db, result['id'])
    old = deepcopy(new)
    for row in old:
        if row['buy_rate'] == 0:
            row['systems']['main']['command'] = dict(mode='export_priority', power_kw=0)
    gain, protect = plans.economics(db, settings, candidate, candidate, old, new, START)
    assert gain < 0, 'The recovery gives up some daytime feed-in income'
    assert protect, 'A material fully-free recovery is not blocked by the usual savings threshold'
    # The same recovery must not bypass economics if those imports could cost money.
    from kwattson.tariffs import Allowance
    settings.tariffs[0].allowances = [Allowance(kind='import', periods=['free'], kwh_per_day=.1, rate_after=.4)]
    gain, protect = plans.economics(db, settings, candidate, candidate, old, new, START)
    assert gain < 0
    assert not protect


def test_free_window_shortfall_triggers_review_below_ordinary_eight_percent_limit(db, settings, monkeypatch):
    from conftest import solarmax
    from kwattson.ingest import store_system
    from kwattson.plugins.base import SystemReading
    settings = solarmax(settings)
    settings.systems[0].controllable = True
    now = NOW.replace(hour=11, minute=10)
    result = optimizer.plan(db, settings, 0, sunny_points(now, peak_kw=0), {}, now=now,
                            initial={'main':12}, overrides=[])
    candidate = db.one('SELECT * FROM decisions WHERE id=?', (result['id'],))
    candidate['summary'] = decode(candidate['summary'])
    plans.consider(db, settings, None, candidate, now)
    checked = now + timedelta(minutes=15)
    # Halfway through the first charging interval, before any interval ends.
    # At full rate, a quarter-hour adds charge_kw * .25 * efficiency kWh.
    battery = settings.systems[0].battery
    expected = (12 + battery.charge_kw * .25 * battery.round_trip_efficiency ** .5) / battery.capacity_kwh * 100
    monkeypatch.setattr(forecast, 'recent_house_signal', lambda *_:(0, None))
    for deficit, reviewed in [(.5, True), (1.5, False)]:
        soc = expected - deficit / settings.battery_kwh() * 100
        store_system(db, 'main', 'simulator', SystemReading(ts=checked, time_verified=True, soc=soc))
        assert plans.check_current(db, settings, checked) is reviewed
