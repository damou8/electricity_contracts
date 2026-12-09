"""Tests of the typical day of the heating."""

from datetime import datetime, timedelta
from unittest.mock import MagicMock

from custom_components.electricity_contracts.const import FRANCE_TIME_ZONE
from custom_components.electricity_contracts.heating import _usage


def test_each_hour_is_averaged_over_its_own_days() -> None:
    # From noon on 2 March to midnight on 4 March: the mornings only once.
    start = datetime(2026, 3, 2, 12, tzinfo=FRANCE_TIME_ZONE)
    rows = [(start + timedelta(hours=hour), 1.0) for hour in range(36)]
    pricer = MagicMock()
    pricer.gas_hour.return_value = None
    usage = _usage([rows], gas=True, pricer=pricer)
    assert [total / count for total, count in usage.hours] == [1.0] * 24
