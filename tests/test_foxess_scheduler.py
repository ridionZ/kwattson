"""Exercise FoxESS verification against synthetic scheduler replies."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from kwattson.config import BatterySpec, utcnow
from kwattson.plugins import foxess
from kwattson.plugins.base import BatteryCommand, PluginError
from kwattson.plugins.foxess import FoxConfig, FoxESSCloud


READ_DEFAULT = FoxESSCloud._default_group


@pytest.fixture(autouse=True)
def unknown_default_on_older_inverter(monkeypatch):
    # Existing fixtures represent older firmware without readable default settings.
    from unittest.mock import AsyncMock
    monkeypatch.setattr(FoxESSCloud, '_default_group', AsyncMock(return_value=None))


@pytest.mark.parametrize('failure', [None, 'disabled', 'missing_cutoff', 'wrong_cutoff', 'slow_readback'])
def test_scheduler_waits_for_matching_enabled_group_without_rewriting(monkeypatch, failure):
    battery = BatterySpec(capacity_kwh=40, charge_kw=5, discharge_kw=5)
    fox = FoxESSCloud(SimpleNamespace(timezone='Australia/Brisbane'), FoxConfig(serial='example'),
                      SimpleNamespace(battery=battery, ac_kw=5))
    start = utcnow().replace(second=0, microsecond=0)
    command = BatteryCommand(mode='force_discharge', start=start, end=start + timedelta(minutes=20),
                             power_kw=4.48, target_soc=93.2)
    calls = []
    reads = 0

    async def request(path, payload, write=False):
        nonlocal reads
        calls.append((path, write))
        if write:
            return {'errno': 0}
        if not any(writes for _, writes in calls):
            return {'result': {'properties': {'fdpwr': {'unit': 'W', 'range': {'max': 5000}}}}}
        reads += 1
        if failure == 'slow_readback' and reads in (2, 3):
            raise httpx.ReadTimeout('synthetic read timeout')
        group = fox._group(command)
        group['startHour'] = str(group['startHour'])
        if reads == 1 or (failure == 'slow_readback' and reads < 5):
            group['workMode'] = 'SelfUse'
        if failure == 'missing_cutoff':
            group['extraParam'].pop('fdSoc')
        elif failure == 'wrong_cutoff':
            group['extraParam']['fdSoc'] -= 1
        return {'result': {'enable': failure != 'disabled', 'groups': [group]}}

    monkeypatch.setattr(foxess, 'SCHEDULER_READ_PAUSE', 0)
    monkeypatch.setattr(fox, '_request', request)
    result = asyncio.run(fox.apply(command))
    assert result.verified is (failure in (None, 'slow_readback'))
    assert reads == (2 if failure is None else 5)
    assert [path for path, writes in calls if writes] == [
        '/op/v2/device/scheduler/enable', '/op/v1/device/scheduler/set/flag',
    ]
    if failure is None:
        assert result.detail['read_back_checks'] == [
            {'enabled': True, 'groups': 1, 'matched': False},
            {'enabled': True, 'groups': 1, 'matched': True},
        ]


def test_free_window_charge_does_not_write_the_expected_soc_as_the_minimum():
    """11:19 hold at a planned 81% must not become FoxESS minSocOnGrid 81."""
    battery = BatterySpec(capacity_kwh=41.93, charge_kw=10.9, discharge_kw=9.9, reserve_pct=20, hard_floor_pct=10)
    fox = FoxESSCloud(SimpleNamespace(timezone='Australia/Brisbane'), FoxConfig(serial='example'),
                      SimpleNamespace(battery=battery, ac_kw=9.9))
    start = utcnow().replace(second=0, microsecond=0)
    charge = BatteryCommand('force_charge', start, start + timedelta(minutes=30), power_kw=1.5, target_soc=81)
    group = fox._group(charge)
    assert group['workMode'] == 'ForceCharge'
    assert group['extraParam']['fdPwr'] == 1500
    assert group['extraParam']['minSocOnGrid'] == 10
    assert group['extraParam']['maxSoc'] == 81
    held = fox._group(BatteryCommand('hold', start, start + timedelta(hours=1), min_soc=81, target_soc=81))
    assert held['workMode'] == 'SelfUse'
    assert held['extraParam']['minSocOnGrid'] == 10


@pytest.mark.parametrize('mode', ['force_charge', 'force_discharge'])
@pytest.mark.parametrize('properties, expected_w', [
    ({'fdpwr': {'unit': 'W', 'range': {'max': 10500}}}, 10500),
    ({'fdPwr': {'unit': 'W', 'range': {'max': '8000'}}}, 8000),
    ({}, 9900),
])
def test_scheduler_caps_power_at_device_limit_without_changing_dc_rating(monkeypatch, mode, properties, expected_w):
    battery = BatterySpec(capacity_kwh=40, charge_kw=13, discharge_kw=13)
    fox = FoxESSCloud(SimpleNamespace(timezone='Australia/Brisbane'), FoxConfig(serial='example'),
                      SimpleNamespace(battery=battery, ac_kw=9.9))
    start = utcnow().replace(second=0, microsecond=0)
    command = BatteryCommand(mode=mode, start=start, end=start + timedelta(minutes=20),
                             power_kw=13, target_soc=40)
    sent = None
    calls = []

    async def request(path, payload, write=False):
        nonlocal sent
        calls.append((path, write))
        if path == '/op/v2/device/scheduler/enable':
            sent = payload['groups'][0]
            # Reproduce the inverter: acknowledge but retain the old schedule
            # if the requested power is above the supported AC range.
            return {'errno': 0}
        if write:
            return {'errno': 0}
        if sent is None:
            return {'result': {'properties': properties}}
        groups = [sent] if sent['extraParam']['fdPwr'] <= expected_w else []
        return {'result': {'enable': 1, 'groups': groups}}

    monkeypatch.setattr(fox, '_request', request)
    result = asyncio.run(fox.apply(command))
    assert result.verified
    assert sent['extraParam']['fdPwr'] == expected_w
    assert result.detail['scheduler_power_limit_w'] == expected_w
    assert sent['extraParam']['minSocOnGrid'] == battery.inverter_floor_pct()
    assert battery.charge_kw == 13
    assert calls[0] == ('/op/v2/device/scheduler/get', False)


@pytest.mark.parametrize('maximum', [None, 0, -1, 'invalid', float('nan'), float('inf')])
def test_invalid_advertised_power_limit_sends_no_commands(monkeypatch, maximum):
    fox = FoxESSCloud(SimpleNamespace(timezone='UTC'), FoxConfig(serial='example'),
                      SimpleNamespace(battery=BatterySpec(capacity_kwh=40, charge_kw=13, discharge_kw=10), ac_kw=9.9))
    start = utcnow()
    command = BatteryCommand(mode='force_charge', start=start, end=start + timedelta(minutes=20), power_kw=13)
    writes = []

    async def request(path, payload, write=False):
        if write:
            writes.append(path)
        return {'result': {'properties': {'fdpwr': {'unit': 'W', 'range': {'max': maximum}}}}}

    monkeypatch.setattr(fox, '_request', request)
    with pytest.raises(PluginError, match='invalid scheduler power limit'):
        asyncio.run(fox.apply(command))
    assert not writes


def test_release_checks_flag_again_after_delayed_readback(monkeypatch):
    fox = FoxESSCloud(SimpleNamespace(timezone='Australia/Brisbane'), FoxConfig(serial='example'), None)
    responses = iter([{'result': {'enable': True}}, {'result': {'enable': False}}])
    writes = []

    async def request(path, payload, write=False):
        if write:
            writes.append(payload['enable'])
            return {'errno': 0}
        return next(responses)

    monkeypatch.setattr(fox, '_request', request)
    result = asyncio.run(fox.release())
    assert result.verified
    assert result.detail['read_back_attempts'] == 2
    assert writes == [0]


def test_daily_schedule_is_written_once_then_only_read(monkeypatch):
    from copy import deepcopy
    fox = FoxESSCloud(SimpleNamespace(timezone='Australia/Brisbane'), FoxConfig(serial='example'),
                      SimpleNamespace(battery=BatterySpec(capacity_kwh=40, charge_kw=13, discharge_kw=10), ac_kw=9.9))
    start = utcnow().replace(second=0, microsecond=0)
    # Keep the synthetic test away from local midnight.
    start = start.astimezone(foxess.ZoneInfo('Australia/Brisbane')).replace(hour=11)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return start.astimezone(tz)
    monkeypatch.setattr(foxess, 'datetime', Clock)
    commands = [BatteryCommand('force_charge', start, start + timedelta(hours=2), 13, 80),
                BatteryCommand('self_use', start + timedelta(hours=2), start + timedelta(hours=3))]
    state = {'enable': 0, 'groups': [], 'maxGroupCount': 96,
             'properties': {'fdpwr': {'unit': 'W', 'range': {'min': 0, 'max': 10500}}}}
    writes = []
    async def request(path, payload, write=False):
        if write:
            writes.append(path)
            if path.endswith('/scheduler/enable'):
                state['groups'] = deepcopy(payload['groups'])
            else:
                state['enable'] = payload['enable']
            return {'errno': 0}
        return {'result': deepcopy(state)}
    monkeypatch.setattr(fox, '_request', request)
    async def run():
        first = await fox.apply_schedule(commands)
        assert first.verified
        assert first.detail['groups'][0]['extraParam']['fdPwr'] == 10500
        assert 'enable' not in first.detail['groups'][0]
        assert (await fox.verify_schedule(commands)).verified
        assert (await fox.apply_schedule(commands)).detail['reused']
        state['groups'][0]['extraParam']['maxSoc'] = 100
        assert not (await fox.verify_schedule(commands)).verified
    asyncio.run(run())
    assert writes == ['/op/v3/device/scheduler/enable', '/op/v1/device/scheduler/set/flag']


def test_daily_schedule_rejects_unsupported_reserve_and_group_capacity(monkeypatch):
    fox = FoxESSCloud(SimpleNamespace(timezone='UTC'), FoxConfig(serial='example'),
                      SimpleNamespace(battery=BatterySpec(capacity_kwh=40, charge_kw=5, discharge_kw=5, reserve_pct=5), ac_kw=5))
    start = utcnow().replace(hour=11)
    command = BatteryCommand('hold', start, start + timedelta(hours=1), min_soc=5)
    metadata = {'maxGroupCount': 96, 'properties': {'minsocongrid': {'range': {'min': 10, 'max': 100}}}}
    with pytest.raises(PluginError, match='minSocOnGrid'):
        fox._schedule_groups([command], metadata)
    with pytest.raises(PluginError, match='cannot hold'):
        fox._schedule_groups([command], {'maxGroupCount': 0})


def test_release_allows_slow_cloud_flag_without_resending_disable(monkeypatch):
    fox = FoxESSCloud(None, FoxConfig(serial='example'), None)
    reads, writes = [], []
    async def request(path, payload, write=False):
        if write:
            writes.append(path)
            return {'errno': 0}
        reads.append(path)
        return {'result': {'enable': len(reads) < 5}}
    monkeypatch.setattr(foxess, 'SCHEDULER_READ_PAUSE', 0)
    monkeypatch.setattr(fox, '_request', request)
    assert asyncio.run(fox.release()).verified
    assert len(reads) == 5 and len(writes) == 1


def test_daily_schedule_ignores_completed_prefix_but_not_future_changes():
    start = utcnow().replace(hour=11, minute=0, second=0, microsecond=0)
    fox = FoxESSCloud(SimpleNamespace(timezone='UTC'), FoxConfig(serial='example'),
                      SimpleNamespace(battery=BatterySpec(capacity_kwh=40, charge_kw=5, discharge_kw=5), ac_kw=5))
    command = BatteryCommand('force_charge', start, start + timedelta(hours=3), 4, 80)
    sent = fox._group(command)
    sent.pop('enable')
    got = {**sent, 'startHour': 10}
    assert foxess._same_schedule([sent], {'enable': 1, 'groups': [got]}, start + timedelta(hours=1))
    assert not foxess._same_schedule([sent], {'enable': 1, 'groups': [{**got, 'endHour': 15}]}, start + timedelta(hours=1))
    assert not foxess._same_schedule([sent], {'enable': 1, 'groups': [{**got, 'enable': 0}]}, start + timedelta(hours=1))


@pytest.mark.parametrize('persistent', [False, True])
def test_periodic_schedule_check_retries_stale_read_without_writes(monkeypatch, persistent):
    from copy import deepcopy
    fox = FoxESSCloud(SimpleNamespace(timezone='UTC'), FoxConfig(serial='example'),
                      SimpleNamespace(battery=BatterySpec(capacity_kwh=40, charge_kw=5, discharge_kw=5), ac_kw=5))
    start = utcnow().replace(hour=11, minute=0, second=0, microsecond=0)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return start.astimezone(tz)
    monkeypatch.setattr(foxess, 'datetime', Clock)
    command = BatteryCommand('force_charge', start, start + timedelta(hours=2), 4, 80)
    group = fox._group(command)
    group.pop('enable')
    reads = []
    async def request(path, payload, write=False):
        assert not write
        reads.append(path)
        return {'result': {'enable': 0 if persistent or len(reads) == 1 else 1,
                           'groups': [deepcopy(group)], 'maxGroupCount': 96}}
    monkeypatch.setattr(fox, '_request', request)
    monkeypatch.setattr(foxess, 'SCHEDULER_READ_PAUSE', 0)
    result = asyncio.run(fox.verify_schedule([command]))
    assert result.verified is not persistent
    assert len(reads) == (5 if persistent else 2)
    assert len(result.detail['read_back_checks']) == len(reads)
    if persistent:
        assert 'received_groups' in result.detail


def test_daily_schedule_waits_beyond_five_stale_reads_without_rewriting(monkeypatch):
    from copy import deepcopy
    fox = FoxESSCloud(SimpleNamespace(timezone='UTC'), FoxConfig(serial='example'),
                      SimpleNamespace(battery=BatterySpec(capacity_kwh=40, charge_kw=5, discharge_kw=5), ac_kw=5))
    start = utcnow().replace(hour=11, minute=0, second=0, microsecond=0)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return start.astimezone(tz)
    monkeypatch.setattr(foxess, 'datetime', Clock)
    command = BatteryCommand('force_charge', start, start + timedelta(hours=2), 4, 80)
    state = {'enable': 0, 'groups': [], 'maxGroupCount': 96}
    writes, checks = [], []
    async def request(path, payload, write=False):
        if write:
            writes.append(path)
            if path.endswith('/scheduler/enable'):
                state['groups'] = deepcopy(payload['groups'])
            return {'errno': 0}
        if writes:
            checks.append(path)
        return {'result': {**deepcopy(state), 'enable': int(len(checks) >= 7)}}
    monkeypatch.setattr(fox, '_request', request)
    monkeypatch.setattr(foxess, 'SCHEDULER_READ_PAUSE', 0)
    result = asyncio.run(fox.apply_schedule([command]))
    assert result.verified
    assert len(checks) == 7
    assert len(writes) == 2


def test_default_self_use_must_confirm_owner_limits_before_omitting_filler(monkeypatch):
    fox = FoxESSCloud(SimpleNamespace(timezone='UTC'), FoxConfig(serial='example'),
                     SimpleNamespace(battery=BatterySpec(capacity_kwh=40, charge_kw=5, discharge_kw=5, reserve_pct=15), ac_kw=5))
    minimum = 18  # inverter was left above the hard floor; scheduling must put the floor back
    writes = []
    async def request(path, payload, write=False):
        nonlocal minimum
        if write:
            assert payload['key'] == 'MinSocOnGrid'
            writes.append(payload['value'])
            minimum = int(payload['value'])
            return {'errno': 0}
        if path.endswith('/soc/get'):
            return {'result': {'minSocOnGrid': minimum, 'minSoc': 10}}
        return {'result': {'value': {'WorkMode': 'SelfUse', 'MaxSoc': '100', 'MinSocOnGrid': str(minimum)}[payload['key']]}}
    monkeypatch.setattr(fox, '_request', request)
    default = asyncio.run(READ_DEFAULT(fox, 'example', configure=True))
    assert writes == ['10'] and default['extraParam']['minSocOnGrid'] == 10
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    commands = [BatteryCommand('self_use', start, start + timedelta(hours=11)),
                BatteryCommand('force_charge', start + timedelta(hours=11), start + timedelta(hours=14), 4, 100),
                BatteryCommand('self_use', start + timedelta(hours=14), start + timedelta(hours=18)),
                BatteryCommand('force_discharge', start + timedelta(hours=18), start + timedelta(hours=21), 4, 40),
                BatteryCommand('self_use', start + timedelta(hours=21), start + timedelta(hours=24))]
    groups, _ = fox._schedule_groups(commands, {'maxGroupCount': 4}, default)
    assert [g['workMode'] for g in groups] == ['ForceCharge', 'ForceDischarge']
    assert groups[-1]['extraParam']['fdPwr'] == 4000
    assert groups[-1]['extraParam']['minSocOnGrid'] == 10
    assert groups[-1]['extraParam']['fdSoc'] == 10
    # A hold target is the planner's expected SoC. It must not be written as the inverter minimum.
    groups, _ = fox._schedule_groups([BatteryCommand('hold', start, start + timedelta(hours=1), min_soc=80, target_soc=80)], {'maxGroupCount': 2}, default)
    assert all(g['extraParam']['minSocOnGrid'] == 10 for g in groups)
    manual = BatteryCommand('hold', start, start + timedelta(hours=1), min_soc=45)
    reset = BatteryCommand('self_use', manual.end, manual.end + timedelta(hours=1))
    groups, _ = fox._schedule_groups([manual, reset], {'maxGroupCount': 2}, default)
    assert [g['extraParam']['minSocOnGrid'] for g in groups] == [45, 10]


def test_unconfirmed_default_limit_keeps_explicit_coverage(monkeypatch):
    fox = FoxESSCloud(SimpleNamespace(timezone='UTC'), FoxConfig(serial='example'),
                     SimpleNamespace(battery=BatterySpec(capacity_kwh=40, charge_kw=5, discharge_kw=5, reserve_pct=15, hard_floor_pct=15), ac_kw=5))
    async def request(path, payload, write=False):
        if write:return {'errno': 0}  # Acknowledged but not yet changed.
        if path.endswith('/soc/get'):return {'result': {'minSocOnGrid': 10, 'maxSoc': 100}}
        return {'result': {'value': 'SelfUse' if payload['key'] == 'WorkMode' else '10'}}
    monkeypatch.setattr(fox, '_request', request)
    assert asyncio.run(READ_DEFAULT(fox, 'example', configure=True)) is None
    start = utcnow().replace(hour=0)
    groups,_ = fox._schedule_groups([BatteryCommand('self_use', start, start + timedelta(hours=1))], {'maxGroupCount': 96})
    assert groups[0]['extraParam']['minSocOnGrid'] == 15


def test_default_read_cache_is_bounded_and_never_skips_prewrite_checks(monkeypatch):
    from unittest.mock import AsyncMock
    fox = FoxESSCloud(SimpleNamespace(timezone='UTC'), FoxConfig(serial='example'), None)
    clock = [0]
    monkeypatch.setattr(foxess, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    read = AsyncMock(return_value={'workMode': 'SelfUse', 'extraParam': {'minSocOnGrid':15,'maxSoc':100}})
    monkeypatch.setattr(fox, '_read_default_group', read)
    async def run():
        await READ_DEFAULT(fox,'example')
        clock[0]=300
        await READ_DEFAULT(fox,'example')
        assert read.await_count==1
        clock[0]=1201
        await READ_DEFAULT(fox,'example')
        assert read.await_count==2
        await READ_DEFAULT(fox,'example',configure=True)
        assert read.await_count==3
    asyncio.run(run())


def test_compact_program_replaces_effective_groups_and_all_default_disables_scheduler(monkeypatch):
    from copy import deepcopy
    from unittest.mock import AsyncMock
    fox = FoxESSCloud(SimpleNamespace(timezone='UTC'), FoxConfig(serial='example'),
                     SimpleNamespace(battery=BatterySpec(capacity_kwh=40, charge_kw=5, discharge_kw=5, reserve_pct=15, hard_floor_pct=15), ac_kw=5))
    default = {'workMode': 'SelfUse', 'extraParam': {'minSocOnGrid': 15, 'maxSoc': 100}}
    monkeypatch.setattr(fox, '_default_group', AsyncMock(return_value=default))
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return start.astimezone(tz)
    monkeypatch.setattr(foxess, 'datetime', Clock)
    commands = [BatteryCommand('self_use',start,start + timedelta(hours=11)),
                BatteryCommand('force_charge',start + timedelta(hours=11),start + timedelta(hours=14),4,100),
                BatteryCommand('self_use',start + timedelta(hours=14),start + timedelta(hours=24))]
    state = {'enable': 0,'maxGroupCount':96,'groups':[]}
    writes = []
    async def request(path,payload,write=False):
        if write:
            writes.append((path,deepcopy(payload)))
            if path.endswith('/scheduler/enable'):state['groups']=deepcopy(payload['groups'])
            else:state['enable']=payload['enable']
        return {'result':deepcopy(state)}
    monkeypatch.setattr(fox,'_request',request)
    async def run():
        assert (await fox.apply_schedule(commands)).verified
        assert [g['workMode'] for g in state['groups']] == ['ForceCharge']
        assert (await fox.verify_schedule(commands)).verified
        assert len(writes)==2
        only_default=[BatteryCommand('self_use',start,start + timedelta(hours=24))]
        assert (await fox.apply_schedule(only_default)).verified
        assert state['enable']==0
        assert (await fox.verify_schedule(only_default)).verified
    asyncio.run(run())


def test_default_timeline_ignores_disabled_history_but_detects_active_changes():
    default = {'workMode': 'SelfUse', 'extraParam': {'minSocOnGrid': 15, 'maxSoc': 100}}
    charge = dict(startHour=11, startMinute=0, endHour=14, endMinute=0, workMode='ForceCharge',
                  extraParam=dict(minSocOnGrid=15, maxSoc=100, fdPwr=5000))
    disabled = {**charge, 'enable': 0, 'workMode': 'Invalid'}
    assert foxess._same_schedule([charge], {'enable': 1, 'groups': [disabled, charge]}, default=default)
    filler = {**charge, 'startHour': 0, 'endHour': 11, **default}
    assert foxess._same_schedule([charge], {'enable': 1, 'groups': [filler, charge]}, default=default)
    wrong = {**filler, 'extraParam': {**default['extraParam'], 'minSocOnGrid': 10}}
    assert not foxess._same_schedule([charge], {'enable': 1, 'groups': [wrong, charge]}, default=default)
    assert not foxess._same_schedule([charge], {'enable': 1, 'groups': [{**charge, 'enable': 0}]}, default=default)


def test_schedule_read_outage_is_distinct_from_a_confirmed_mismatch(monkeypatch):
    fox = FoxESSCloud(SimpleNamespace(timezone='UTC'), FoxConfig(serial='example'),
                     SimpleNamespace(battery=BatterySpec(capacity_kwh=40, charge_kw=5, discharge_kw=5), ac_kw=5))
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    command = BatteryCommand('force_charge', start, start + timedelta(hours=23), 4, 100)
    async def unavailable(*args, **kwargs):raise httpx.ReadTimeout('synthetic')
    monkeypatch.setattr(fox, '_request', unavailable)
    monkeypatch.setattr(foxess, 'SCHEDULER_READ_PAUSE', 0)
    result = asyncio.run(fox.verify_schedule([command]))
    assert not result.verified and result.detail['read_back_unavailable']
    async def mismatched(*args, **kwargs):return {'result': {'enable': 0, 'maxGroupCount': 96, 'groups': []}}
    monkeypatch.setattr(fox, '_request', mismatched)
    result = asyncio.run(fox.verify_schedule([command]))
    assert not result.verified and not result.detail['read_back_unavailable']


@pytest.mark.parametrize('field,value,expected', [('fdSoc',100,True),('maxSoc',100,False),('fdPwr',8000,False),('minSocOnGrid',10,False)])
def test_force_charge_ignores_only_inactive_firmware_normalisation(field,value,expected):
    from copy import deepcopy
    sent=dict(startHour=10,startMinute=0,endHour=10,endMinute=30,workMode='ForceCharge',
              extraParam={'minSocOnGrid':15,'maxSoc':43,'fdPwr':4390,'fdSoc':15})
    got=deepcopy(sent);got['extraParam'][field]=value
    assert foxess._same_group(sent,got) is expected


def test_automatic_export_keeps_planned_stop_off_inverter():
    from dataclasses import replace
    battery = BatterySpec(capacity_kwh=41.93, charge_kw=10.9, discharge_kw=9.9, reserve_pct=20, hard_floor_pct=10)
    fox = FoxESSCloud(SimpleNamespace(timezone='Australia/Brisbane'), FoxConfig(serial='example'),
                      SimpleNamespace(battery=battery, ac_kw=9.9))
    start = datetime(2026, 12, 10, 10, 30, tzinfo=timezone.utc)
    cmd = BatteryCommand('force_discharge', start, start + timedelta(minutes=25), 2.71, 64, 30.9)
    for group in [fox._group(cmd), fox._schedule_groups([cmd], {'maxGroupCount': 4})[0][0]]:
        assert group['extraParam'] == {'minSocOnGrid': 10, 'fdSoc': 10, 'fdPwr': 2710, 'maxSoc': 100}
    assert fox._group(replace(cmd, owner_requested=True))['extraParam']['fdSoc'] == 64
