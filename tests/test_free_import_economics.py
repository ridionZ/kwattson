"""Financial value takes priority over clipping and charge-timing preferences."""
from datetime import datetime, timedelta

import pytest

from kwattson import optimizer
from kwattson.config import BatterySpec, stamp
from kwattson.tariffs import Period, TariffPlan
from test_optimizer import check_physics
from conftest import ZONE


START = datetime(2026, 12, 2, 11, tzinfo=ZONE)


def setup(settings, *, capacity=10, charge=4, export=5, sell=.05):
    settings = settings.model_copy(deep=True)
    settings.forecast.tariff_buffer_minutes = 0
    settings.forecast.terminal_value_factor = 0
    settings.site.export_kw = export
    settings.site.grid_import_kw = 10
    settings.systems[0].ac_kw = 10
    settings.systems[0].battery = BatterySpec(capacity_kwh=capacity, charge_kw=charge,
        discharge_kw=charge, reserve_pct=0, round_trip_efficiency=.99, wear_cents_per_kwh=0)
    settings.tariffs = [TariffPlan(id='test', name='Free import', supply_daily=1, periods=[
        Period(name='free', start='11:00', end='14:00', import_rate=0, export_rate=sell),
        Period(name='paid', start='00:00', end='24:00', import_rate=.4, export_rate=sell)])]
    return settings


def points(values):
    return [dict(ts=stamp(START + timedelta(hours=i)), hours=1, lead_minutes=i*60,
        house_kwh=load, house_p10=load, house_p90=load, ev_kwh=0, planned_ev_kwh=0,
        load_kwh=load, solar_kwh=pv, solar_p10=pv, solar_p90=pv, solar_by_system={'main': pv},
        temperature=None, radiation=None, load_basis='synthetic', solar_basis='synthetic', samples=0)
        for i,(pv,load) in enumerate(values)]


def run(db, settings, source, initial):
    result = optimizer.plan(db,settings,0,source,{},now=START,initial={'main':initial},overrides=[],store=False)
    assert result['summary']['solver'] == 'HiGHS MILP'
    check_physics(settings,result,source)
    return result


def test_equally_profitable_free_charging_fills_as_early_as_possible(db,settings):
    settings=setup(settings,export=0)
    result=run(db,settings,points([(0,0),(0,0),(0,0),(0,4),(0,4)]),10 - 8 * .99**.5)
    first,second,third=result['intervals'][:3]
    assert first['grid_charge_kwh'] == pytest.approx(4,abs=.001)
    assert second['soc_pct'] == pytest.approx(100,abs=.01)
    assert third['grid_charge_kwh'] < .001
    assert result['summary']['early_fill_applied']


def test_economically_worthless_clipping_does_not_delay_free_charging(db,settings):
    settings=setup(settings,export=0,sell=0)
    result=run(db,settings,points([(0,0),(10,0),(10,0)]),10 - 8 * .99**.5)
    assert result['intervals'][0]['grid_charge_kwh'] == pytest.approx(4,abs=.001)
    assert result['intervals'][1]['soc_pct'] == pytest.approx(100,abs=.01)
    assert result['summary']['curtailed_kwh'] > 0
    assert abs(result['summary']['financial_objective_aud']) <= optimizer.ECONOMIC_TOLERANCE_AUD + 1e-7


def test_export_cap_can_make_earlier_solar_sales_more_profitable(db,settings):
    settings=setup(settings,capacity=5,charge=5,export=5)
    result=run(db,settings,points([(4,1),(11,1)]),0)
    early,later=result['intervals']
    # Export 3 now, then store otherwise-spilled 5 and export 5 next hour.
    # Filling immediately would export only 5 in total, losing 15 cents.
    assert early['export_kwh'] == pytest.approx(3,abs=.001)
    assert early['grid_charge_kwh'] < .001
    assert later['export_kwh'] == pytest.approx(5,abs=.001)
    assert later['soc_pct'] > 99.4
    assert result['summary']['plan_cash_aud'] == pytest.approx(-.4,abs=.0001)


def test_clipping_penalty_cannot_force_loss_making_exports(db,settings):
    settings=setup(settings,sell=-.00005)
    settings.systems[0].battery.wear_cents_per_kwh=3
    result=run(db,settings,points([(10,0),(10,0)]),10)
    assert result['summary']['plan_cash_aud'] <= optimizer.ECONOMIC_TOLERANCE_AUD + 1e-7
    assert result['summary']['curtailed_kwh'] > 19


def test_failed_early_fill_solve_retains_verified_financial_solution(db,settings,monkeypatch):
    settings=setup(settings,export=0)
    solve=optimizer.Model.solve
    calls=[]
    def without_second_solution(model,*args,**kwargs):
        if calls:
            return None,calls[0]
        values,status=solve(model,*args,**kwargs)
        calls.append(status)
        return values,status
    monkeypatch.setattr(optimizer.Model,'solve',without_second_solution)
    result=run(db,settings,points([(0,0),(0,0),(0,0),(0,4)]),2)
    assert not result['summary']['early_fill_applied']
    assert result['summary']['financial_objective_aud'] is not None


def test_export_priority_stays_off_while_the_battery_is_on_the_floor(settings):
    battery = settings.systems[0].battery.model_copy(update={'reserve_pct': 10, 'hard_floor_pct': 10})
    settings.systems[0].battery = battery
    p = dict(ts='2026-12-12T00:30:00+00:00', hours=0.5, load_kwh=0.8, lead_minutes=0)
    row = dict(p=p, price={'buy': 0.269, 'sell': 0.05, 'label': 'Off-Peak',
                           'imports': [{'rate': 0.269, 'group': None}], 'exports': [{'rate': 0.05, 'group': None}]},
               imp=0, exp=1.5,
               systems={'main': dict(pv_ac=2.3, pv_bat=0.2, grid_bat=0, dis=0, curt=0, soc_kwh=5.5, soc_pct=13)},
               base={'soc': {'main': 5.5}, 'curtailed': 0})
    optimizer.label_actions(settings, [row])
    assert row['commands']['main']['mode'] != 'export_priority'


def test_free_house_import_keeps_solar_in_the_battery(settings):
    """The Saturday free window: PV fills the battery and the house is imported at 0c.

    Labelling that hold/self-use makes the inverter serve the house from PV, so the
    free allowance is never used and the battery finishes the window short.
    """
    p = dict(ts='2026-12-12T01:30:00+00:00', hours=0.5, load_kwh=0.9, lead_minutes=0, charge_allowed=True)
    row = dict(p=p, price={'buy': 0, 'sell': .05, 'label': 'Free Usage',
                           'imports': [{'rate': 0, 'group': ('2026-12-12', 'plan', 0)}],
                           'exports': [{'rate': .05, 'group': None}]},
               imp=0.9, exp=0,
               systems={'main': dict(pv_ac=0.0, pv_bat=5.45, grid_bat=0.0, dis=0.0, curt=0.0,
                                     soc_kwh=13.0, soc_pct=31.0)},
               base={'soc': {'main': 13.0}, 'curtailed': 0})
    optimizer.label_actions(settings, [row])
    command = row['commands']['main']
    assert command['mode'] == 'force_charge'
    # Free grid: tell the inverter to charge at the battery limit. PV fills that
    # first; the grid only tops up what PV does not cover, and the house stays imported.
    assert command['power_kw'] == pytest.approx(settings.systems[0].battery.charge_kw)
    assert command['target_soc'] == settings.systems[0].battery.max_soc_pct
    assert 'solar stays in the battery' in row['reason']
    assert '0.0c' in row['reason']


def test_force_charge_replay_imports_the_house_and_stores_solar(settings):
    settings = setup(settings, capacity=42, charge=10.9, export=5)
    source = points([(11, 1.8)])
    split = optimizer.split_points(settings, source)
    prices = optimizer.price_points(settings, split)
    programs = [{'main': {'mode': 'force_charge', 'power_kw': 0, 'target_soc': 100}} for _ in split]
    replay = optimizer.self_use(settings, split, prices, {'main': 6}, programs=programs)
    # A tenth of a kWh of solar above the charge limit is exported and nets off the import.
    assert sum(row['import_kwh'] for row in replay) == pytest.approx(1.7, abs=.05)
    assert replay[-1]['soc']['main'] - 6 > 9  # solar went into the battery, not the house load


def test_dc_free_window_charges_at_the_battery_limit_and_imports_the_house(db, settings):
    """PV 11 kW, AC limit 9.9 kW, house 4 kW: battery takes 10.9 kW of PV, house imports."""
    settings = setup(settings, capacity=42, charge=10.9, export=5)
    settings.systems[0].ac_kw = 9.9
    settings.site.grid_import_kw = 10
    # Later paid hours make a full battery worth more than selling the solar at 5c.
    result = run(db, settings, points([(11, 4), (11, 4), (11, 4)] + [(0, 8)] * 6), 2)
    free = result['intervals'][0]
    assert free['commands']['main']['mode'] == 'force_charge'
    # The grid top-up must leave 4 kW for the home even if PV disappears.
    assert free['commands']['main']['power_kw'] == pytest.approx(6)
    assert free['systems']['main']['pv_bat'] == pytest.approx(10.9, abs=0.15)
    assert free['systems']['main']['pv_ac'] <= 9.9 + 1e-6
    assert free['import_kwh'] == pytest.approx(4, abs=0.4)


def test_solar_charging_does_not_authorise_paid_grid_import(db,settings):
    settings=setup(settings,capacity=40,charge=10.9,export=5)
    settings.tariffs[0].periods[0].import_rate = .4
    # Plenty of PV, a partly empty battery and a binding export cap used to
    # produce an equivalent AC circulation and an unsafe ForceCharge command.
    source=points([(10,1),(10,1),(10,1)])
    result=run(db,settings,source,15)
    for row in result['intervals']:
        assert row['import_kwh'] < .0001
        assert row['grid_charge_kwh'] < .0001
        assert row['commands']['main']['mode'] != 'force_charge'
        assert row['charge_kwh'] > 0


def test_force_charge_power_is_grid_input_not_grid_plus_solar(db,settings):
    settings=setup(settings,export=0)
    settings.site.grid_import_kw=2
    result=run(db,settings,points([(2,0),(0,4)]),0)
    charge=result['intervals'][0]
    assert charge['commands']['main']['mode']=='force_charge'
    assert charge['systems']['main']['pv_bat'] > 0
    assert charge['commands']['main']['power_kw'] == pytest.approx(2)
    assert charge['import_kwh'] <= settings.site.grid_import_kw * charge['hours'] + .01


def test_paid_import_is_still_allowed_when_it_is_financially_required(db,settings):
    from kwattson.tariffs import Period,TariffPlan
    settings=setup(settings,export=0)
    settings.tariffs=[TariffPlan(id='test',name='Paid arbitrage',supply_daily=1,periods=[
        Period(name='cheap',start='11:00',end='12:00',import_rate=.1,export_rate=0),
        Period(name='peak',start='00:00',end='24:00',import_rate=.5,export_rate=0)])]
    result=run(db,settings,points([(0,0),(0,4)]),0)
    first=result['intervals'][0]
    assert first['commands']['main']['mode']=='force_charge'
    assert first['import_kwh']>3.9
    # Paid power stays the planned grid flow. It is not bumped to the charge limit.
    assert first['commands']['main']['power_kw'] == pytest.approx(first['grid_charge_kwh']/first['hours'], abs=.02)


def test_free_window_keeps_charging_when_later_sun_would_be_too_late(db, settings):
    settings = setup(settings, capacity=42, charge=10.9)
    # Afternoon PV would eventually fill the battery in the sunny forecast.
    # A cloudy afternoon would make an earlier 5c sale impossible to recover.
    source = points([(10, 2)] * 3 + [(10, 1)] * 3 + [(0, 6)] * 6)
    result = run(db, settings, source, 5)
    for row in result['intervals'][:3]:
        assert row['action'] == 'force_charge'
        assert row['charge_kwh'] == pytest.approx(10.9, abs=.001)
        assert row['commands']['main']['power_kw'] <= 8


def test_full_self_use_baseline_does_not_disable_free_charge_recovery(db, settings):
    settings = setup(settings, capacity=42, charge=10.9)
    source = points([(11, 1)] * 3 + [(4, 1)] * 3 + [(0, 2)] * 6)
    result = run(db, settings, source, 14)
    # Self-use fills from the same solar, but export-priority alone would leave
    # much less stored. The controlling solution must meet the free cutoff too.
    assert result['intervals'][2]['baseline_soc_pct'] == pytest.approx(100)
    assert result['intervals'][2]['soc_pct'] >= 99
    assert any(r['action'] == 'force_charge' for r in result['intervals'][:3])


def test_short_free_window_charges_at_full_rate_without_inventing_a_full_battery(db, settings):
    settings = setup(settings, capacity=42, charge=4)
    source = points([(0, 1)] * 3 + [(0, 1)] * 2)
    result = run(db, settings, source, 4)
    assert all(r['charge_kwh'] == pytest.approx(4) for r in result['intervals'][:3])
    assert result['intervals'][2]['soc_pct'] < 50


def test_used_free_allowance_disables_guaranteed_top_up(settings):
    from kwattson.tariffs import Allowance
    settings = setup(settings)
    settings.tariffs[0].allowances = [Allowance(kind='import', periods=['free'], kwh_per_day=50, rate_after=.4)]
    source = points([(0, 1)] * 3)
    prices = optimizer.price_points(settings, source)
    group = prices[0]['imports'][0]['group']
    assert optimizer.free_top_up_flags(settings, source, prices, {group:20}) == [True] * 3
    assert optimizer.free_top_up_flags(settings, source, prices, {group:21}) == [False] * 3


def test_limited_free_allowance_does_not_force_paid_top_up(db, settings):
    from kwattson.tariffs import Allowance
    settings = setup(settings, capacity=42, charge=10.9)
    settings.tariffs[0].allowances = [Allowance(kind='import', periods=['free'], kwh_per_day=5, rate_after=.4)]
    result = run(db, settings, points([(0, 0)] * 3), 0)
    assert sum(r['import_kwh'] for r in result['intervals']) <= 5 + optimizer.EPS
