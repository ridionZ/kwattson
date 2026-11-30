from datetime import datetime,timedelta

import pytest

from kwattson import forecast
from kwattson.config import stamp
from kwattson.ingest import combine,store_system
from kwattson.plugins.base import SystemReading
from conftest import ZONE


NOW=datetime(2026,11,30,tzinfo=ZONE)


def hour(db,settings,day,hour,pv,radiation,*,soc=100,export=2):
    start=(NOW-timedelta(days=day)).replace(hour=hour)
    db.execute('INSERT INTO weather_hours VALUES(?,?,?,?,?,?,?)',
        (stamp(start+timedelta(hours=1)),25,25,radiation,0,stamp(start),0))
    for minute in range(5,60,5):
        at=start+timedelta(minutes=minute)
        store_system(db,'main','simulator',SystemReading(at,True,soc=soc,pv_kw=pv,charge_kw=0,
            discharge_kw=0,ac_output_kw=pv,export_kw=export,import_kw=0,load_kw=pv-export))


def test_learns_morning_afternoon_shape_from_two_days_without_orientation(db,settings):
    settings.site.export_kw=5
    for day in (1,2):
        hour(db,settings,day,8,1.5,600,export=.5)
        # Full battery, but output is below both export and inverter caps: usable.
        hour(db,settings,day,16,4,200,export=3)
    model=forecast.fit_solar(db,settings,NOW)['systems']['main']['hours']
    assert model['8']['samples']==2 and model['16']['samples']==2
    assert model['8']['ratio']==pytest.approx(.0025)
    assert model['16']['ratio']==pytest.approx(.02)  # Must not be clipped by a generic north-facing ratio cap.
    assert model['16']['ratio']>model['8']['ratio']*5
    assert model['15']['basis']=='nearby learned hours'


def test_export_limited_full_battery_solar_does_not_lower_learned_potential(db,settings):
    settings.site.export_kw=5
    for day in (1,2):
        hour(db,settings,day,16,4,200,export=3)
    hour(db,settings,3,16,6,1000,export=5)
    model=forecast.fit_solar(db,settings,NOW)['systems']['main']['hours']['16']
    assert model['samples']==2
    assert model['ratio']==pytest.approx(.02)


def test_export_cap_is_marked_even_below_inverter_ac_rating(settings):
    settings.site.export_kw=5
    r=SystemReading(NOW,True,soc=100,pv_kw=6.5,charge_kw=0,discharge_kw=0,
        ac_output_kw=6.5,load_kw=1.5,import_kw=0,export_kw=5)
    assert combine(settings,{'main':r})['output_limited']==1
    r.export_kw=3
    assert combine(settings,{'main':r})['output_limited']==0
    r.export_kw=5;r.soc=60;r.charge_kw=3;r.pv_kw=9.5
    assert combine(settings,{'main':r})['output_limited']==0


def test_training_ignores_future_and_incomplete_hours(db,settings):
    settings.site.export_kw=5
    for day in (1,2):hour(db,settings,day,16,4,200,export=3)
    hour(db,settings,0,16,12,200,export=3)
    model=forecast.fit_solar(db,settings,NOW)['systems']['main']['hours']['16']
    assert model['samples']==2
    assert model['ratio']==pytest.approx(.02)
