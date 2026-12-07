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


def test_solar_charging_does_not_authorise_paid_grid_import(db,settings):
    settings=setup(settings,capacity=40,charge=10.9,export=5)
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
    assert charge['commands']['main']['power_kw'] <= charge['import_kwh']/charge['hours'] + .001
    assert charge['commands']['main']['power_kw'] < charge['charge_kwh']/charge['hours']
    source=optimizer.split_points(settings,points([(2,0),(0,4)]))
    replay=optimizer.self_use(settings,source,optimizer.price_points(settings,source),{'main':0},
                              programs=[r['commands'] for r in result['intervals']])
    assert replay[0]['import_kwh'] <= charge['import_kwh']+.01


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
