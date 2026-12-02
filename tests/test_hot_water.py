"""Tests of how a day's heating statistics split into heating and hot water."""

from datetime import date

import pytest

from custom_components.electricity_contracts.heating import _Day, _water_of_day


def test_a_warm_day_that_used_much_still_heated() -> None:
    showers = _Day(energy=9.0, cost=0.9)
    assert _water_of_day(date(2026, 7, 1), showers, None, 5.0, warm=True) == (
        9.0,
        pytest.approx(0.9),
    )
    # More than twice the water of a day: the heating ran, at night maybe.
    heated = _Day(energy=30.0, cost=3.0)
    assert _water_of_day(date(2026, 7, 1), heated, None, 5.0, warm=True) == (
        5.0,
        pytest.approx(0.5),
    )
