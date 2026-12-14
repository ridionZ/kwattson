"""The planner must respect physics, limits and allowances, and use DC headroom to avoid clipping."""
from datetime import datetime, timedelta

import pytest

from kwattson import optimizer
from kwattson.config import BatterySpec, EnergySystem, Settings
from kwattson.dispatch import split_points

from conftest import BATTERY_KWH, ZONE, solarmax, sunny_points

START = datetime(2026, 12, 2, 4, 0, tzinfo=ZONE)


def run(db, settings, points, soc_pct=60, overrides=None):
    initial = {s.id: s.battery.capacity_kwh * soc_pct / 100 for s in settings.active_systems() if s.battery}
    return optimizer.plan(db, settings, 0, points, {'confidence': 'test'}, now=START, initial=initial, overrides=overrides or [], store=False)


def check_physics(settings, result, points):
    systems = {s.id: s for s in settings.active_systems()}
    for row, p in zip(result['intervals'], split_points(settings, points)):
        h = p['hours']
        supply = sum(d['pv_ac'] + d['dis'] - d['grid_bat'] for d in row['systems'].values()) + row['import_kwh']
        assert supply == pytest.approx(p['load_kwh'] + row['export_kwh'], abs=1e-4)
        assert row['import_kwh'] <= settings.site.grid_import_kw * h + 1e-6
        assert row['export_kwh'] <= settings.site.export_kw * h + 1e-6
        assert not (row['import_kwh'] > 1e-4 and row['export_kwh'] > 1e-4)
        for sid, d in row['systems'].items():
            s = systems[sid]
            assert d['pv_ac'] + d['pv_bat'] + d['curt'] == pytest.approx(p['solar_by_system'][sid], abs=1e-4)
            assert d['pv_ac'] + d['dis'] <= s.ac_kw * h + 1e-6          # AC output limit
            assert d['pv_bat'] + d['grid_bat'] <= s.battery.charge_kw * h + 1e-6
            assert not (d['dis'] > 1e-4 and d['pv_bat'] + d['grid_bat'] > 1e-4)
            assert s.battery.capacity_kwh * s.battery.reserve_pct / 100 - 1e-6 <= d['soc_kwh'] <= s.battery.capacity_kwh + 1e-6


def test_clipping_avoided_with_dc_headroom(db, settings):
    points = sunny_points(START, peak_kw=13.5)
    result = run(db, settings, points)
    check_physics(settings, result, points)
    summary = result['summary']
    assert summary['solver'] == 'HiGHS MILP'
    assert summary['baseline_curtailed_kwh'] > 10        # self-use fills the battery and then clips
    assert summary['curtailed_kwh'] < 0.5                # the plan keeps room for PV above 10.0 kW
    assert summary['modelled_saving_aud'] > 0
    assert any(r['action'] == 'export_priority' for r in result['intervals'])


def test_pv_above_ac_limit_charges_battery_directly(db, settings):
    points = sunny_points(START, peak_kw=13.5)
    result = run(db, settings, points, soc_pct=20)
    noon = max(result['intervals'], key=lambda r: r['solar_kwh'])
    d = noon['systems']['main']
    assert noon['solar_kwh'] / 0.5 > 10.0
    assert d['pv_bat'] > 0 and d['pv_ac'] <= 10.0 * 0.5 + 1e-6


def test_solarmax_premium_export_and_free_allowance(db, settings):
    s = solarmax(settings)
    points = sunny_points(START, peak_kw=4.0)  # cloudy: free-window grid charging becomes useful
    result = run(db, s, points, soc_pct=30)
    check_physics(s, result, points)
    rows = result['intervals']
    local_day = lambda r: datetime.fromisoformat(r['ts']).astimezone(ZONE).date()
    for day in {local_day(r) for r in rows}:
        free = sum(r['import_kwh'] for r in rows if local_day(r) == day and r['buy'] == 0)
        assert free <= 50 + 1e-4  # never models more free energy than the allowance
    assert any(r['action'] == 'force_charge' and r['buy'] == 0 for r in rows)
    assert any(r['action'] == 'force_discharge' and r['sell'] == pytest.approx(0.15) for r in rows)


def test_allowance_already_used_today_is_respected(db, settings):
    s = solarmax(settings)
    points = sunny_points(START, peak_kw=2.0)
    # Pretend 45 kWh of today's free allowance is gone.
    original = optimizer.allowance_used
    day = START.date().isoformat()
    optimizer.allowance_used = lambda *a: {(day, 'covau-solarmax', 0): 45.0}
    try:
        result = run(db, s, points, soc_pct=20)
    finally:
        optimizer.allowance_used = original
    today_free = sum(r['import_kwh'] for r in result['intervals']
                     if r['buy'] == 0 and datetime.fromisoformat(r['ts']).astimezone(ZONE).date().isoformat() == day)
    assert today_free <= 5 + 1e-4


def test_free_period_solar_export_is_dispatched_as_export_priority(settings):
    """A profitable flow must not silently become self-use just because buying is free."""
    p = sunny_points(START)[0]
    row = dict(p=p, price={'buy': 0, 'sell': .05}, exp=2, imp=0,
               systems={'main': dict(pv_ac=2.5, pv_bat=0, grid_bat=0, dis=0, curt=0,
                                     soc_kwh=20, soc_pct=50)},
               base={'soc': {'main': 20}, 'curtailed': 0})
    optimizer.label_actions(settings, [row])
    assert row['commands']['main']['mode'] == 'export_priority'
    assert '5.0c' in row['reason']


def test_zero_import_ac_solar_circulation_never_becomes_force_charge(settings):
    # Anonymised flow from the paid-import incident: net export 2.5 kWh,
    # no planned import, yet the old conversion emitted ForceCharge at 4.39 kW.
    p={**sunny_points(START)[0],'load_kwh':.4918428839412832}
    row=dict(p=p,price={'buy':.26906,'sell':.05},imp=0,exp=2.5,
        systems={'main':dict(pv_ac=4.95,pv_bat=.237907599661086,grid_bat=1.958157116058717,
                            dis=0,curt=0,soc_kwh=17.655896344821375,soc_pct=42.108)},
        base={'soc':{'main':17.655896344821375},'curtailed':0})
    optimizer.label_actions(settings,[row])
    assert row['commands']['main']['mode']=='export_priority'
    assert row['commands']['main']['power_kw']==0


def test_current_partial_free_window_counts_measured_usage_and_gaps(db, settings):
    from kwattson.config import stamp
    s = solarmax(settings)
    at = START.replace(hour=11, minute=0)
    # Ten minutes have elapsed; five are metered and five are unknown.
    db.execute('INSERT INTO intervals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
               (stamp(at), 'site', 0, 0, 0, 2, 0, 0, 0, None, 0, 300, 'observed'))
    used = optimizer.allowance_used(db, s, at + timedelta(minutes=10))
    key = (at.date().isoformat(), 'covau-solarmax', 0)
    assert used[key] == pytest.approx(2 + s.site.grid_import_kw * 5 / 60)


@pytest.mark.parametrize('free_hour', [9, 11])
def test_fill_from_free_grid_before_solar_export_opportunity(db, settings, free_hour):
    from kwattson.tariffs import Period, TariffPlan
    s = settings.model_copy(deep=True)
    s.forecast.tariff_buffer_minutes = 0
    s.systems[0].battery = BatterySpec(capacity_kwh=10, charge_kw=8, discharge_kw=8, reserve_pct=15)
    s.tariffs = [TariffPlan(id='generic', name='Generic import/export spread', supply_daily=1,
                          periods=[Period(name='free', start=f'{free_hour:02}:00', end=f'{free_hour + 3:02}:00',
                                          import_rate=0, export_rate=.05),
                                   Period(name='paid', start='00:00', end='24:00', import_rate=.4, export_rate=.05)])]
    # An early cloud gives way to sun during the SAME free window. Filling from
    # grid first leaves later solar available to sell, instead of storing it.
    points = sunny_points(START, peak_kw=0)
    for p in points:
        hour = datetime.fromisoformat(p['ts']).astimezone(ZONE).hour
        pv = 4 if free_hour + 1 <= hour < free_hour + 3 else 0
        p.update(solar_kwh=pv / 2, solar_p10=pv / 2, solar_p90=pv / 2, solar_by_system={'main': pv / 2})
    result = run(db, s, points, soc_pct=20)
    rows = [r for r in result['intervals'] if datetime.fromisoformat(r['ts']).astimezone(ZONE).date() == START.date()]
    early = [r for r in rows if datetime.fromisoformat(r['ts']).astimezone(ZONE).hour == free_hour]
    sunny = [r for r in rows if free_hour + 1 <= datetime.fromisoformat(r['ts']).astimezone(ZONE).hour < free_hour + 3]
    assert sum(r['grid_charge_kwh'] for r in early) > 1
    assert sum(r['export_kwh'] for r in sunny) > 1
    check_physics(s, result, points)


def test_low_initial_soc_not_invented(db, settings):
    points = sunny_points(START, peak_kw=0.0)
    result = run(db, settings, points, soc_pct=5)  # below the 15% reserve
    first = result['intervals'][0]['systems']['main']
    assert first['dis'] == pytest.approx(0, abs=1e-6)
    assert first['soc_kwh'] >= BATTERY_KWH * 0.05 - 1e-6


def test_hold_override_stops_discharge(db, settings):
    points = sunny_points(START, peak_kw=0.0)
    result = run(db, settings, points, soc_pct=80, overrides=[{'kind': 'hold', 'data': '{}'}])
    assert all(r['discharge_kwh'] < 1e-6 for r in result['intervals'])


def test_reserve_override(db, settings):
    points = sunny_points(START, peak_kw=0.0)
    result = run(db, settings, points, soc_pct=80, overrides=[{'kind': 'reserve', 'data': '{"pct": 60}'}])
    assert min(r['systems']['main']['soc_pct'] for r in result['intervals']) >= 60 - 1e-4


def test_two_systems_different_vendors(db, settings):
    data = settings.model_dump()
    data['systems'].append(EnergySystem(id='shed', name='AC battery', plugin='simulator', coupling='ac', ac_kw=5, pv_kwp=0,
                                        battery=BatterySpec(capacity_kwh=13.5, charge_kw=5, discharge_kw=5)).model_dump())
    s = Settings.model_validate(data)
    points = sunny_points(START, peak_kw=13.5)
    for p in points:
        p['solar_by_system']['shed'] = 0.0
    result = run(db, s, points)
    check_physics(s, result, points)
    assert result['summary']['curtailed_kwh'] < result['summary']['baseline_curtailed_kwh']


def test_baseline_self_use_clips(settings):
    points = sunny_points(START, peak_kw=13.5)
    prices = optimizer.price_points(settings, points)
    base = optimizer.self_use(settings, points, prices, {'main': BATTERY_KWH})
    assert sum(b['curtailed'] for b in base) > 10


def test_dispatch_buffers_both_edges_of_free_and_premium_windows(db, settings):
    s = solarmax(settings)
    points = sunny_points(START, peak_kw=4.0)
    result = run(db, s, points, soc_pct=60)
    rows = result['intervals']

    def minute(row):
        at = datetime.fromisoformat(row['ts']).astimezone(ZONE)
        return at.hour * 60 + at.minute

    buffered_charge = [r for r in rows if minute(r) in (660, 835)]
    buffered_export = [r for r in rows if minute(r) in (1080, 1255)]
    assert len(buffered_charge) == len(buffered_export) == 4
    for row in buffered_charge:
        assert row['buy'] == 0
        assert row['hours'] == pytest.approx(5 / 60)
        assert row['grid_charge_kwh'] == pytest.approx(0)
    for row in buffered_export:
        assert row['sell'] == pytest.approx(0.15)
        assert row['hours'] == pytest.approx(5 / 60)
        assert min(row['export_kwh'], row['discharge_kwh']) == pytest.approx(0)

    charge = [r for r in rows if r['action'] == 'force_charge' and r['buy'] == 0]
    export = [r for r in rows if r['action'] == 'force_discharge' and r['sell'] == pytest.approx(0.15)]
    assert charge and export
    assert all(665 <= minute(r) and minute(r) + r['hours'] * 60 <= 835 for r in charge)
    assert all(1085 <= minute(r) and minute(r) + r['hours'] * 60 <= 1255 for r in export)

    s.forecast.tariff_buffer_minutes = 0
    assert len(split_points(s, points)) == len(points)
    s.forecast.tariff_buffer_minutes = 7
    starts = {minute(r) for r in split_points(s, points)}
    assert {667, 833, 1087, 1253} <= starts


def test_export_reserve_includes_demand_and_adapts_to_overnight_spread(db, settings):
    s = solarmax(settings)
    s.forecast.terminal_value_factor = 0
    start = START.replace(hour=18)
    points = sunny_points(start, hours=12, peak_kw=0)
    eta = s.systems[0].battery.round_trip_efficiency ** 0.5
    for p in points:
        hour = datetime.fromisoformat(p['ts']).astimezone(ZONE).hour
        expected = 0 if hour >= 21 or hour < 6 else 0.15
        if hour >= 21 or hour < 6:
            expected = 8 * eta * p['hours'] / 9
        p.update(house_kwh=expected, house_p90=expected, load_kwh=expected)
    result = run(db, s, points, soc_pct=70)
    last = next(r for r in result['intervals'] if datetime.fromisoformat(r['ts']).astimezone(ZONE).strftime('%H:%M') == '20:30')
    # 15% minimum + 20% for 21:00–06:00 + 5 minutes of expected load before 21:00.
    expected_floor = 35 + 0.15 / 6 / eta / BATTERY_KWH * 100
    assert last['systems']['main']['export_floor_pct'] == pytest.approx(expected_floor)
    for p in points:
        p['house_p90'] += p['hours'] * 1.0
    noisy = run(db, s, points, soc_pct=70)
    last = next(r for r in noisy['intervals'] if r['ts'] == last['ts'])
    assert last['systems']['main']['export_floor_pct'] == pytest.approx(expected_floor + 4)
    sales = [row for row in noisy['intervals'] if row['action'] == 'force_discharge']
    assert sales
    for row in sales:
        d = row['systems']['main']
        assert d['soc_pct'] >= d['export_floor_pct'] - 1e-5
        assert row['commands']['main']['target_soc'] >= d['export_floor_pct']
    assert noisy['intervals'][-1]['soc_pct'] < expected_floor


def test_planned_ev_charge_increases_overnight_export_reserve(db, settings):
    s = solarmax(settings)
    s.forecast.terminal_value_factor = 0
    start = START.replace(hour=18)
    points = sunny_points(start, hours=12, peak_kw=0)
    for p in points:
        p.update(house_kwh=0.15, house_p90=0.15, load_kwh=0.15)
    plain = run(db, s, points, soc_pct=95)
    for p in points:
        if datetime.fromisoformat(p['ts']).astimezone(ZONE).hour == 22:
            p.update(planned_ev_kwh=3, ev_kwh=3, load_kwh=3.15)
    planned = run(db, s, points, soc_pct=95)
    base = next(r for r in plain['intervals'] if r['action'] == 'force_discharge')
    same = next(r for r in planned['intervals'] if r['ts'] == base['ts'])
    eta = s.systems[0].battery.round_trip_efficiency ** 0.5
    extra = same['systems']['main']['export_floor_pct'] - base['systems']['main']['export_floor_pct']
    assert extra == pytest.approx(6 / eta / BATTERY_KWH * 100)
    assert sum(r['export_kwh'] for r in planned['intervals']) < sum(r['export_kwh'] for r in plain['intervals'])
    assert any('planned EV charging' in r['reason'] for r in planned['intervals'] if r['action'] == 'force_discharge')


def test_peak_window_export_is_capped_at_meter_after_local_load(db, settings):
    s = solarmax(settings)
    s.systems[0].ac_kw = 9.9
    s.site.export_kw = 5.0
    points = sunny_points(START, peak_kw=13)
    result = run(db, s, points)
    check_physics(s, result, points)
    peak = [r for r in result['intervals'] if r['sell'] == .15]
    assert max(r['export_kwh'] / r['hours'] for r in peak) == pytest.approx(5.0)
    assert any((r['systems']['main']['pv_ac'] + r['discharge_kwh']) / r['hours'] > 5.1
               for r in peak if r['export_kwh'] / r['hours'] > 4.99)


@pytest.mark.parametrize('evidence', ['routine', 'planned', 'observed'])
def test_routine_ev_demand_retains_reserve_without_vetoing_peak_exports(db, settings, evidence):
    s = solarmax(settings)
    source = sunny_points(START, peak_kw=0, house_daily=12)
    for p in source:
        hour = datetime.fromisoformat(p['ts']).astimezone(ZONE).hour
        if 18 <= hour < 23:
            p['ev_kwh'] = 1.8 * p['hours']
            p['load_kwh'] += p['ev_kwh']
            p['planned_ev_kwh'] = p['ev_kwh'] if evidence == 'planned' else 0
            p['ev_charging'] = evidence == 'observed'
    result = run(db, s, source, soc_pct=90)
    check_physics(s, result, source)
    peak = [r for r in result['intervals'] if r['sell'] == .15]
    if evidence != 'routine':
        assert all(r['action'] != 'force_discharge' for r in peak)
        assert sum(r['export_kwh'] for r in peak) < .001
    else:
        sales = [r for r in peak if r['action'] == 'force_discharge']
        assert sales, 'Routine weekday expectations must not block the premium export period'
        assert sum(r['export_kwh'] for r in sales) > .1
        for r in sales:
            flow = r['systems']['main']
            assert flow['soc_pct'] >= flow['export_floor_pct'] - 1e-5
            assert not flow['ev_charging']
