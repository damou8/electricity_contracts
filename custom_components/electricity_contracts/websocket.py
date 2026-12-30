"""WebSocket commands behind the Contracts page."""

from datetime import date
from typing import Any

import probatio as vol
from elec_tariffs import TEMPO_OFF_PEAK, ContractKind, PricePeriod
from homeassistant.components.websocket_api import async_register_command
from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.components.websocket_api.const import (
    ERR_INVALID_FORMAT,
    ERR_NOT_ALLOWED,
    ERR_NOT_FOUND,
)
from homeassistant.components.websocket_api.decorators import (
    async_response,
    require_admin,
    websocket_command,
)
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.recorder import get_instance

from .bill import Bill, async_bill
from .comparison import (
    DAY,
    Bucket,
    Comparison,
    GroupBy,
    NarrowWindow,
    async_compare,
    async_series,
    compared_window,
    comparison_response,
    data_end,
    followed_window,
)
from .const import CONF_TEMPERATURE, DOMAIN, FRANCE_TIME_ZONE
from .coordinator import (
    ElectricityContractsConfigEntry,
    ElectricityContractsCoordinator,
)
from .costing import last_rows_daily, rounded
from .data import (
    Contract,
    Heating,
    contracts,
    format_time_range,
    price_periods,
    source_statistic,
)
from .dpe import SETTINGS_SCHEMA, async_dpe, async_save_settings
from .heating import async_heating
from .insights import async_insights
from .outlook import async_outlook
from .readers import HOUR, day_end, day_start, last_rows, linky_days, local_day
from .statistics import SeriesStatus
from .weather import outdoor_fill, outdoor_source, outdoor_statistic

# Longer windows are split into months.
_MAX_DAYS_BY_DAY = 62

ATTR_ENTRY_ID = "entry_id"
ATTR_CONTRACT_ID = "contract_id"
ATTR_START = "start"
ATTR_END = "end"


@callback
def async_register_commands(hass: HomeAssistant) -> None:
    """Register the commands of the Contracts page."""
    async_register_command(hass, ws_entries)
    async_register_command(hass, ws_compare)
    async_register_command(hass, ws_bill)
    async_register_command(hass, ws_insights)
    async_register_command(hass, ws_heating)
    async_register_command(hass, ws_outlook)
    async_register_command(hass, ws_dpe)
    async_register_command(hass, ws_dpe_save)


def _loaded_entry(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> ElectricityContractsConfigEntry | None:
    """Return the loaded entry a command targets, or send an error."""
    entry = hass.config_entries.async_get_entry(msg[ATTR_ENTRY_ID])
    if entry is None or entry.domain != DOMAIN:
        connection.send_error(msg["id"], ERR_NOT_FOUND, "Consumption source not found")
        return None
    if entry.state is not ConfigEntryState.LOADED:
        connection.send_error(
            msg["id"], ERR_NOT_ALLOWED, "Consumption source not loaded"
        )
        return None
    return entry


def _window(
    connection: ActiveConnection, msg: dict[str, Any]
) -> tuple[date, date] | None:
    """Return the first and last day asked for, or send an error."""
    start: date = msg[ATTR_START]
    end: date = msg[ATTR_END]
    if end < start:
        connection.send_error(
            msg["id"], ERR_INVALID_FORMAT, "The end is before the start"
        )
        return None
    return start, end


def _contract(
    contract: Contract, periods: list[PricePeriod], series: SeriesStatus | None
) -> dict[str, Any]:
    """Describe a contract, the prices it has had, oldest first, and its costing.

    `costed` is false while no hour could be costed: the contract isn't compared,
    and `waiting` says for what, from which day.
    """
    waiting = series.waiting if series else None
    return {
        "id": contract.uid,
        "name": contract.name,
        "kind": contract.kind.value,
        "pricing": contract.pricing,
        "costed": series is not None and series.last_hour is not None,
        "waiting": (
            {"reason": waiting.reason, "day": waiting.day.isoformat()}
            if waiting
            else None
        ),
        "kva": contract.kva,
        # Tempo's off-peak hours are the same for everyone, not in its rules.
        "off_peak": [
            format_time_range(item)
            for item in (
                TEMPO_OFF_PEAK
                if contract.kind is ContractKind.TEMPO
                else contract.rules.off_peak
            )
        ],
        "weekend_off_peak": contract.rules.weekend_off_peak,
        "active_from": (
            contract.active_from.isoformat() if contract.active_from else None
        ),
        "active_to": contract.active_to.isoformat() if contract.active_to else None,
        "prices": [
            {
                "start": period.start.isoformat(),
                "end": period.end.isoformat() if period.end else None,
                "fixed_per_year": period.fixed_per_year,
                "tranches": {
                    tranche.value: price for tranche, price in period.prices.items()
                },
            }
            for period in periods
        ],
    }


def _inputs(
    entry: ConfigEntry, heating: Heating, steps: dict[str, str]
) -> dict[str, Any]:
    """Return the statistics the entry reads, for the panel to name them.

    The consumption is only told as Linky or not: its ID holds the meter number.
    `steps` says whether each statistic is "hour"ly or "day"ly, by ID.
    """
    source = source_statistic(entry)
    ids = _read_ids(entry, heating)
    return {
        "meter": None if source is None else source.split(":", 1)[0],
        "meter_step": steps.get(source) if source else None,
        "heating": list(heating.statistics),
        "water": heating.water_statistic,
        "outdoor": entry.options.get(CONF_TEMPERATURE) or None,
        "indoor": list(heating.indoor),
        "steps": {
            statistic_id: steps[statistic_id]
            for statistic_id in ids
            if statistic_id in steps
        },
    }


def _read_ids(entry: ConfigEntry, heating: Heating) -> list[str]:
    """Return the statistics other than the meter that the entry reads."""
    outdoor = entry.options.get(CONF_TEMPERATURE)
    return [
        *heating.read_statistics,
        *([outdoor] if outdoor else []),
        *heating.indoor,
    ]


def _steps(hass: HomeAssistant, ids: set[str]) -> dict[str, str]:
    """Tell, from its last two rows, whether each statistic is hourly or daily."""
    steps: dict[str, str] = {}
    for statistic_id in ids:
        rows = last_rows(hass, statistic_id, 2, {"sum", "mean"})
        if len(rows) == 2:  # noqa: PLR2004 - the last two rows
            daily = last_rows_daily([row["start"] for row in rows])
            steps[statistic_id] = "day" if daily else "hour"
    return steps


@websocket_command({vol.Required("type"): f"{DOMAIN}/entries"})
@async_response
async def ws_entries(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """List the consumption sources, their contracts and the days they cover."""
    ids: set[str] = set()
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        heating = Heating.from_options(entry.options, outdoor=None)
        ids.update(_read_ids(entry, heating))
        if source := source_statistic(entry):
            ids.add(source)
    steps = await get_instance(hass).async_add_executor_job(_steps, hass, ids)
    result: list[dict[str, Any]] = []
    # Read again: an entry may have been unloaded meanwhile.
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        coordinator: ElectricityContractsCoordinator = entry.runtime_data
        status = coordinator.data.costing
        entry_contracts = contracts(entry)
        meter = coordinator.statistic_id is not None
        heating = Heating.from_options(entry.options, outdoor=outdoor_statistic(entry))
        if meter:
            first = status.first_hour
            end = data_end(status, entry_contracts)
        else:
            # Without a meter, the days are those of the heating statistics.
            end = coordinator.data.heating_end
            first = day_start(coordinator.data.sources.first_day) if end else None
        result.append(
            {
                "entry_id": entry.entry_id,
                "title": entry.title,
                "meter": meter,
                "first_day": local_day(first).isoformat() if first else None,
                # With the days the Linky only gave in total, which have no cost.
                "energy_first_day": (
                    coordinator.data.sources.first_day.isoformat()
                    if meter and end
                    else None
                ),
                "last_day": local_day(end - HOUR).isoformat() if end else None,
                "contracts": [
                    _contract(
                        contract,
                        price_periods(
                            hass, contract, coordinator.data.sources.official_prices
                        ),
                        status.contracts.get(contract.uid),
                    )
                    for contract in entry_contracts
                ],
                "outdoor": outdoor_source(entry),
                # The sensor's first day, when Open-Meteo gives days of consumption
                # before it.
                "outdoor_fill_until": (
                    until.isoformat()
                    if outdoor_fill(entry)
                    and (until := coordinator.weather.until)
                    and until > coordinator.data.sources.first_day
                    else None
                ),
                # What the cards' notes list as "your data".
                "inputs": _inputs(entry, heating, steps),
                # Without a meter, the heating can't be estimated: only measured.
                "heating": _heating(heating) if meter or heating.measured else None,
            }
        )
    connection.send_result(msg["id"], result)


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/compare",
        vol.Required(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_START): DAY,
        vol.Required(ATTR_END): DAY,
    }
)
@async_response
async def ws_compare(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Compare every contract from one day to another, both included.

    The series is split by day up to two months, by month beyond. `followed` holds
    the same over the hours of the actual cost, None when they are the same hours.
    """
    if (entry := _loaded_entry(hass, connection, msg)) is None or (
        window := _window(connection, msg)
    ) is None:
        return
    start, end = window
    coordinator: ElectricityContractsCoordinator = entry.runtime_data
    status = coordinator.data.costing
    source_id = source_statistic(entry)
    days = (
        await get_instance(hass).async_add_executor_job(
            linky_days,
            hass,
            source_id,
            day_start(start),
            day_end(end),
        )
        if source_id
        else {}
    )
    group_by: GroupBy = "day" if (end - start).days < _MAX_DAYS_BY_DAY else "month"

    async def compare(narrow: NarrowWindow) -> dict[str, Any]:
        """Return the totals and the series over the window once narrowed."""
        comparison = await async_compare(
            hass,
            writer=coordinator.costing,
            status=status,
            contracts=contracts(entry),
            start=day_start(start),
            end=day_end(end),
            narrow=narrow,
        )
        series = await async_series(
            hass,
            writer=coordinator.costing,
            comparison=comparison,
            group_by=group_by,
            days=days,
        )
        return _comparison(comparison, series, group_by, days)

    asked = (status, contracts(entry), day_start(start), day_end(end))
    response = await compare(compared_window)
    # The actual cost doesn't stop at the first price of a contract it is only
    # compared with.
    response["followed"] = (
        await compare(followed_window)
        if followed_window(*asked) != compared_window(*asked)
        else None
    )
    connection.send_result(msg["id"], response)


def _comparison(
    comparison: Comparison,
    series: list[Bucket],
    group_by: GroupBy,
    days: dict[date, float],
) -> dict[str, Any]:
    """Describe a comparison and its split into days or months."""
    return {
        **comparison_response(comparison),
        "group_by": group_by,
        # The days the Linky only gave in total: kWh without a cost.
        "daily": (
            {
                "first": min(days).isoformat(),
                "last": max(days).isoformat(),
                "energy": round(sum(days.values()), 3),
            }
            if days
            else None
        ),
        "series": [
            {
                "start": bucket.start.isoformat(),
                "energy": round(bucket.energy, 3),
                "contracts": {
                    uid: round(cost, 2) for uid, cost in bucket.contracts.items()
                },
                "actual": rounded(bucket.actual, 2),
                "daily": bucket.daily,
                "daily_energy": round(bucket.daily_energy, 3),
            }
            for bucket in series
        ],
    }


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/bill",
        vol.Required(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_CONTRACT_ID): cv.string,
        vol.Required(ATTR_START): DAY,
        vol.Required(ATTR_END): DAY,
    }
)
@async_response
async def ws_bill(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Return the bill a contract would have produced, both days included."""
    if (entry := _loaded_entry(hass, connection, msg)) is None or (
        window := _window(connection, msg)
    ) is None:
        return
    known = {contract.uid: contract for contract in contracts(entry)}
    if (contract := known.get(msg[ATTR_CONTRACT_ID])) is None:
        connection.send_error(msg["id"], ERR_NOT_FOUND, "Unknown contract")
        return
    start, end = window
    coordinator: ElectricityContractsCoordinator = entry.runtime_data
    bill = await async_bill(
        hass,
        writer=coordinator.costing,
        status=coordinator.data.costing,
        contract=contract,
        periods=price_periods(hass, contract, coordinator.data.sources.official_prices),
        start=day_start(start),
        end=day_end(end),
    )
    connection.send_result(msg["id"], bill_response(bill))


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/insights",
        vol.Required(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_START): DAY,
        vol.Required(ATTR_END): DAY,
    }
)
@async_response
async def ws_insights(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Describe the actual consumption from one day to another, both included."""
    if (entry := _loaded_entry(hass, connection, msg)) is None or (
        window := _window(connection, msg)
    ) is None:
        return
    start, end = window
    connection.send_result(
        msg["id"],
        await async_insights(
            hass,
            entry=entry,
            start=day_start(start),
            end=day_end(end),
        ),
    )


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/heating",
        vol.Required(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_START): DAY,
        vol.Required(ATTR_END): DAY,
    }
)
@async_response
async def ws_heating(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Describe what heating used and cost from one day to another, both included."""
    if (entry := _loaded_entry(hass, connection, msg)) is None or (
        window := _window(connection, msg)
    ) is None:
        return
    start, end = window
    connection.send_result(
        msg["id"],
        await async_heating(
            hass,
            entry=entry,
            start=day_start(start),
            end=day_end(end),
        ),
    )


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/dpe",
        vol.Required(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_END): DAY,
    }
)
@async_response
async def ws_dpe(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Return the energy label of the 12 months that end on a day."""
    if (entry := _loaded_entry(hass, connection, msg)) is None:
        return
    connection.send_result(
        msg["id"], await async_dpe(hass, entry=entry, end=msg[ATTR_END])
    )


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/dpe/save",
        vol.Required(ATTR_ENTRY_ID): cv.string,
        **SETTINGS_SCHEMA,
    }
)
@require_admin
@async_response
async def ws_dpe_save(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Save the settings of an entry's energy label."""
    if (entry := _loaded_entry(hass, connection, msg)) is None:
        return
    connection.send_result(
        msg["id"], await async_save_settings(hass, entry.entry_id, msg)
    )


def _heating(heating: Heating) -> dict[str, Any] | None:
    """Say what the Heating tab can show, None when it has nothing to show."""
    if not heating.shown:
        return None
    return {
        "measured": heating.measured,
        "gas": heating.gas,
        "with_water": heating.with_water or heating.water_statistic is not None,
    }


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/outlook",
        vol.Required(ATTR_ENTRY_ID): cv.string,
    }
)
@async_response
async def ws_outlook(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Return the price over the next 24 hours and the bill of the season."""
    if (entry := _loaded_entry(hass, connection, msg)) is None:
        return
    connection.send_result(msg["id"], await async_outlook(hass, entry=entry))


def bill_response(bill: Bill) -> dict[str, Any]:
    """Return a bill as the result of the bill command."""
    actual = bill.actual
    return {
        "contract": {
            "id": bill.contract.uid,
        },
        "periods": [
            {
                "start": period.start.astimezone(FRANCE_TIME_ZONE).isoformat(),
                "end": period.end.astimezone(FRANCE_TIME_ZONE).isoformat(),
                "fixed_per_year": period.fixed_per_year,
                "subscription": round(period.subscription, 2),
                "lines": [
                    {
                        "tranche": line.tranche.value,
                        "energy": round(line.energy, 3),
                        "price": line.price,
                        "cost": round(line.cost, 2),
                    }
                    for line in period.lines
                ],
            }
            for period in bill.periods
        ],
        "consumption": round(bill.consumption, 2),
        "subscription": round(bill.subscription, 2),
        "total": round(bill.total, 2),
        "actual": round(actual.total, 2) if actual is not None else None,
        "difference": bill.difference,
    }
