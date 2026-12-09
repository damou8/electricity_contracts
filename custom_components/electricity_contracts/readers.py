"""Read the recorder, and tell French days apart: what every module needs."""

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from homeassistant.components.recorder.models import StatisticMetaData
from homeassistant.components.recorder.statistics import (
    StatisticsRow,
    get_last_statistics,
    get_metadata,
    statistic_during_period,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.const import UnitOfEnergy, UnitOfTemperature
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.recorder import get_instance
from homeassistant.util import dt as dt_util

from .const import FRANCE_TIME_ZONE
from .costing import daily_totals

HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
_RECORDER_TIMEOUT = 60

type Period = Literal["hour", "day"]
type Rows = dict[str, list[StatisticsRow]]


def day_start(day: date) -> datetime:
    """Return local midnight of a day, in UTC."""
    return datetime.combine(day, time(), FRANCE_TIME_ZONE).astimezone(UTC)


def day_end(day: date) -> datetime:
    """Return local midnight at the end of a day, in UTC: the start of the next."""
    return day_start(day + _DAY)


def local_time(timestamp: float) -> datetime:
    """Return the moment of a recorder row's timestamp, in France."""
    return dt_util.utc_from_timestamp(timestamp).astimezone(FRANCE_TIME_ZONE)


def local_day(moment: datetime) -> date:
    """Return the day of a moment in France."""
    return moment.astimezone(FRANCE_TIME_ZONE).date()


def _commit_future(hass: HomeAssistant) -> asyncio.Future[None]:
    """Queue a task behind the recorder's; return what ends once it has run.

    Even with an empty queue: the recorder may still run the last task it took,
    an import of statistics for example.
    """
    future: asyncio.Future[None] = hass.loop.create_future()
    # The task the recorder's own async_get_commit_future queues: it runs once
    # the recorder has committed what came before.
    get_instance(hass).queue_task(SynchronizeTask(future))
    return future


async def async_wait_for_recorder(hass: HomeAssistant) -> bool:
    """Wait until the recorder has written what was queued, at most a minute.

    Statistics are imported by the recorder's thread; reading them right after
    queuing an import would miss the new rows. The recorder runs its queue in
    order, so one commit after the imports is enough: waiting until nothing is
    pending would never end while events keep coming.

    The recorder only commits once Home Assistant has started: waiting during
    startup would hold it up for nothing, as nothing is queued yet from before.

    Return False if the recorder is still busy.
    """
    if hass.state is not CoreState.running:
        return True
    future = _commit_future(hass)
    try:
        async with asyncio.timeout(_RECORDER_TIMEOUT):
            await future
    except TimeoutError:
        return False
    return True


def energy_changes(
    hass: HomeAssistant,
    start: datetime,
    end: datetime,
    ids: set[str],
    period: Period,
) -> Rows:
    """Read the rows of each statistic's change, in kWh, between `start` and `end`.

    Run it in the recorder's executor.
    """
    return statistics_during_period(
        hass,
        start,
        end,
        ids,
        period,
        {"energy": UnitOfEnergy.KILO_WATT_HOUR},
        {"change"},
    )


def temperature_means(
    hass: HomeAssistant,
    start: datetime,
    end: datetime,
    ids: set[str],
    period: Period,
) -> Rows:
    """Read the rows of each statistic's mean, in °C, between `start` and `end`.

    Run it in the recorder's executor.
    """
    return statistics_during_period(
        hass,
        start,
        end,
        ids,
        period,
        {"temperature": UnitOfTemperature.CELSIUS},
        {"mean"},
    )


def hour_sums(hass: HomeAssistant, start: datetime, ids: set[str]) -> Rows:
    """Read the sum of each statistic at the hour from `start` (UTC), as stored.

    Run it in the recorder's executor.
    """
    return statistics_during_period(
        hass, start, start + HOUR, ids, "hour", None, {"sum"}
    )


def last_rows(
    hass: HomeAssistant, statistic_id: str, count: int, types: set[str]
) -> list[StatisticsRow]:
    """Read the last `count` rows of a statistic, as stored; empty without one.

    Run it in the recorder's executor.
    """
    # The types are the ones the recorder accepts: sum, mean, min, max, state.
    return get_last_statistics(
        hass,
        count,
        statistic_id,
        convert_units=False,
        types=types,  # type: ignore[arg-type]
    ).get(statistic_id, [])


def statistic_metadata(
    hass: HomeAssistant, statistic_id: str
) -> StatisticMetaData | None:
    """Read the metadata of a statistic; None if the recorder doesn't know it.

    Run it in the recorder's executor.
    """
    found = get_metadata(hass, statistic_ids={statistic_id}).get(statistic_id)
    return found[1] if found else None


def read_changes(
    hass: HomeAssistant, start: datetime, end: datetime, ids: list[str]
) -> dict[str, float]:
    """Read how much each statistic grew between `start` and `end` (UTC).

    Run it in the recorder's executor.
    """
    changes: dict[str, float] = {}
    for statistic_id in ids:
        result = statistic_during_period(
            hass, start, end, statistic_id, {"change"}, None
        )
        changes[statistic_id] = result.get("change") or 0.0
    return changes


def hourly_changes(
    hass: HomeAssistant, start: datetime, end: datetime, ids: list[str]
) -> dict[str, list[tuple[float, float]]]:
    """Read how much each statistic grew at each hour between `start` and `end`.

    Run it in the recorder's executor.
    """
    rows = statistics_during_period(
        hass, start, end, set(ids), "hour", None, {"change"}
    )
    return {
        statistic_id: [
            (row["start"], row.get("change") or 0.0)
            for row in rows.get(statistic_id, [])
        ]
        for statistic_id in ids
    }


def linky_days(
    hass: HomeAssistant, source_id: str, start: datetime, end: datetime
) -> dict[date, float]:
    """Read the days between `start` and `end` (UTC) the source only knows in total.

    Their kWh, by day, French time. Run it in the recorder's executor.
    """
    # A day more on each side, to tell daily rows from hourly ones.
    rows = energy_changes(hass, start - _DAY, end + _DAY, {source_id}, "hour").get(
        source_id, []
    )
    first = start.astimezone(FRANCE_TIME_ZONE).date()
    last = (end - HOUR).astimezone(FRANCE_TIME_ZONE).date()
    days = daily_totals(
        [
            (dt_util.utc_from_timestamp(row["start"]), row.get("change") or 0.0)
            for row in rows
        ]
    )
    return {day: energy for day, energy in days.items() if first <= day <= last}
