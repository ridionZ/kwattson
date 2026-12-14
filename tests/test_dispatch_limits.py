"""Regression checks for tariff boundaries and saved battery commands."""
import pytest

from kwattson import dispatch, optimizer, schedules
from test_free_import_economics import points, setup


@pytest.mark.parametrize(('coupling', 'expected_kw'), [('ac', 3), ('dc', 8)])
def test_replay_limits_grid_input_by_coupling(settings, coupling, expected_kw):
    settings = setup(settings, capacity=42, charge=8)
    system = settings.systems[0]
    system.coupling = coupling
    system.ac_kw = 3
    source = points([(0, 0)])
    program = {'main': {'mode': 'force_charge', 'power_kw': 9, 'target_soc': 100}}
    row, = optimizer.self_use(settings, source, optimizer.price_points(settings, source),
                              {'main': 6}, programs=[program])
    assert row['import_kwh'] == pytest.approx(expected_kw)
    assert row['soc']['main'] == pytest.approx(6 + expected_kw * .99 ** .5)


def test_separate_refill_thresholds_and_terminal_slot(settings):
    settings.systems[0].battery.round_trip_efficiency = .9
    source = points([(0, 1), (0, 2), (0, 4), (0, 8), (0, 16)])
    source[2].update(house_p90=6, planned_ev_kwh=1)
    prices = [dict(buy=buy, sell=sell) for buy, sell in
              [(.4, .20), (.4, .10), (.181, .20), (.18, .10), (0, .10)]]
    # 18c replaces a 20c sale exactly after losses. A 10c sale has to wait for 0c.
    assert dispatch.overnight_need(source, prices, settings) == [
        dispatch.OvernightNeed(7, 1, 1), dispatch.OvernightNeed(13, 1, 1),
        dispatch.OvernightNeed(0, 0, 0), dispatch.OvernightNeed(0, 0, 0), None,
    ]


@pytest.mark.parametrize('hours', [0, -1, None])
def test_invalid_interval_cannot_authorise_grid_charging(hours):
    action = {'mode': 'force_charge', 'power_kw': 5, 'target_soc': 100}
    row = {'hours': hours, 'import_kwh': 1, 'buy_rate': 0, 'systems': {'main': {'command': action}}}
    assert schedules.bounded_action(row, 'main')['mode'] == 'self_use'
