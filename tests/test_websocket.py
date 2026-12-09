"""Tests of the commands behind the Contracts page, and of the page itself."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from elec_tariffs import ContractKind, PricePeriod, TempoColor, Tranche
from homeassistant.components import frontend
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from pytest_homeassistant_custom_component.typing import (
    ClientSessionGenerator,
    WebSocketGenerator,
)

from custom_components.electricity_contracts.const import (
    CONF_TEMPERATURE,
    DOMAIN,
    FRANCE_TIME_ZONE,
)
from custom_components.electricity_contracts.panel import PANEL_URL_PATH

from .conftest import (
    BASE_CONTRACT,
    BASE_PERIODS,
    MANUAL_CONTRACT,
    OTHER_STATISTIC_ID,
    TEMPERATURE_ID,
    TEMPO_CONTRACT,
    TEMPO_PERIODS,
    Sources,
    add_statistic,
    add_temperature,
    color_of,
    contract_subentry,
    make_entry,
    manual_contract,
    manual_period,
    published_calendar,
)
from .test_comparison import compare, setup_entry


def prices(period: PricePeriod) -> dict[str, Any]:
    return {
        "start": period.start.isoformat(),
        "end": period.end.isoformat() if period.end else None,
        "fixed_per_year": period.fixed_per_year,
        "tranches": {tranche.value: price for tranche, price in period.prices.items()},
    }


async def command(
    hass_ws_client: WebSocketGenerator, hass: HomeAssistant, **message: Any
) -> dict[str, Any]:
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(message)
    response: dict[str, Any] = await client.receive_json()
    return response


async def result(
    hass_ws_client: WebSocketGenerator, hass: HomeAssistant, **message: Any
) -> Any:
    response = await command(hass_ws_client, hass, **message)
    assert response["success"], response
    return response["result"]


@pytest.mark.usefixtures("statistic", "sources")
async def test_entries(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    entry = await setup_entry(hass, make_entry([TEMPO_CONTRACT, BASE_CONTRACT]))
    entries = await result(hass_ws_client, hass, type=f"{DOMAIN}/entries")
    assert entries == [
        {
            "entry_id": entry.entry_id,
            "title": entry.title,
            "meter": True,
            "first_day": "2026-03-01",
            "energy_first_day": "2026-03-01",
            # The last of the 48 hours is midnight, French time.
            "last_day": "2026-03-03",
            "contracts": [
                {
                    "id": "tempo001",
                    "name": "Tempo",
                    "kind": "tempo",
                    "official": True,
                    "pricing": "official",
                    "kva": 6,
                    "off_peak": ["22:00-06:00"],
                    "weekend_off_peak": False,
                    "active_from": "2024-01-01",
                    "active_to": None,
                    "prices": [prices(period) for period in TEMPO_PERIODS],
                    "costed": True,
                    "waiting": None,
                },
                {
                    "id": "base0001",
                    "name": "Base",
                    "kind": "base",
                    "official": True,
                    "pricing": "official",
                    "kva": 6,
                    "off_peak": [],
                    "weekend_off_peak": False,
                    "active_from": None,
                    "active_to": None,
                    "prices": [prices(period) for period in BASE_PERIODS],
                    "costed": True,
                    "waiting": None,
                },
            ],
            "actual": True,
            "outdoor": None,
            "outdoor_fill_until": None,
            # The meter is only told as Linky: its ID holds the meter number.
            "inputs": {
                "meter": "linky",
                "meter_step": "hour",
                "heating": [],
                "water": None,
                "outdoor": None,
                "indoor": [],
                "steps": {},
            },
            "heating": None,
        }
    ]


@pytest.mark.usefixtures("statistic", "sources")
async def test_entries_with_a_contract_without_prices(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    await setup_entry(hass, make_entry([TEMPO_CONTRACT, MANUAL_CONTRACT]))
    [entry] = await result(hass_ws_client, hass, type=f"{DOMAIN}/entries")
    tempo, offer = entry["contracts"]
    assert tempo["costed"] is True
    # The offer waits for its prices; the others are still shown.
    assert offer["costed"] is False
    assert offer["waiting"] == {"reason": "price", "day": "2026-03-01"}
    assert entry["last_day"] == "2026-03-03"


@pytest.mark.usefixtures("sources")
async def test_entries_before_any_data(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    offer = contract_subentry(
        "Offer", uid="offer001", kind=ContractKind.BASE, pricing="manual"
    )
    await setup_entry(hass, make_entry([BASE_CONTRACT, offer]))
    [entry] = await result(hass_ws_client, hass, type=f"{DOMAIN}/entries")
    # No price was entered for the offer.
    assert entry["contracts"][1]["official"] is False
    assert entry["contracts"][1]["prices"] == []
    assert entry["first_day"] is None
    assert entry["energy_first_day"] is None
    assert entry["last_day"] is None
    assert entry["actual"] is False


@pytest.mark.usefixtures("statistic", "sources")
async def test_compare_by_day(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    entry = await setup_entry(hass, make_entry([TEMPO_CONTRACT, BASE_CONTRACT]))
    response = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/compare",
        entry_id=entry.entry_id,
        start="2026-03-01",
        end="2026-03-31",
    )
    # The same totals as the compare action.
    action = await compare(hass, entry, "2026-03-01", "2026-03-31")
    assert {key: value for key, value in response.items() if key in action} == action
    assert response["group_by"] == "day"
    series = response["series"]
    assert [bucket["start"] for bucket in series] == [
        "2026-03-01",
        "2026-03-02",
        "2026-03-03",
    ]
    # 23, 24 and 1 hours of 0.5 kWh, French time.
    assert [bucket["energy"] for bucket in series] == [11.5, 12.0, 0.5]
    for contract in response["contracts"]:
        assert sum(
            bucket["contracts"][contract["id"]] for bucket in series
        ) == pytest.approx(contract["total_cost"], abs=0.02)
    # Tempo is in force at every hour.
    for bucket in series:
        assert bucket["actual"] == bucket["contracts"]["tempo001"]


@pytest.mark.usefixtures("sources")
async def test_compare_by_month(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    await add_statistic(hass, hours=24 * 32)
    entry = await setup_entry(hass, make_entry([TEMPO_CONTRACT]))
    response = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/compare",
        entry_id=entry.entry_id,
        start="2026-01-01",
        end="2026-12-31",
    )
    assert response["group_by"] == "month"
    series = response["series"]
    assert [bucket["start"] for bucket in series] == ["2026-03-01", "2026-04-01"]
    assert sum(bucket["energy"] for bucket in series) == pytest.approx(24 * 32 * 0.5)


@pytest.mark.usefixtures("statistic", "sources")
async def test_actual_left_out_where_no_contract_was_in_force(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    base = contract_subentry(
        "Base", uid="base0001", kind=ContractKind.BASE, active_from="2026-03-02"
    )
    entry = await setup_entry(hass, make_entry([base]))
    response = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/compare",
        entry_id=entry.entry_id,
        start="2026-03-01",
        end="2026-03-02",
    )
    first, second = response["series"]
    assert first["actual"] is None
    assert second["actual"] == second["contracts"]["base0001"]


@pytest.mark.usefixtures("sources")
async def test_compare_before_any_data(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    entry = await setup_entry(hass, make_entry([BASE_CONTRACT]))
    response = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/compare",
        entry_id=entry.entry_id,
        start="2026-03-01",
        end="2026-03-02",
    )
    assert response["series"] == []


@pytest.mark.usefixtures("statistic", "sources")
async def test_bill_of_the_contract_in_force(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    entry = await setup_entry(hass, make_entry([TEMPO_CONTRACT, BASE_CONTRACT]))
    bill = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/bill",
        entry_id=entry.entry_id,
        contract_id="tempo001",
        start="2026-03-01",
        end="2026-03-02",
    )
    action = await compare(hass, entry, "2026-03-01", "2026-03-02")
    tempo = action["contracts"][0]
    assert bill["contract"] == {"id": "tempo001", "name": "Tempo", "kind": "tempo"}
    assert (bill["start"], bill["end"]) == (action["start"], action["end"])
    [period] = bill["periods"]
    assert period["fixed_per_year"] == TEMPO_PERIODS[0].fixed_per_year
    assert {line["tranche"]: line["price"] for line in period["lines"]} == {
        tranche.value: price for tranche, price in TEMPO_PERIODS[0].prices.items()
    }
    for line in period["lines"]:
        assert line["cost"] == pytest.approx(line["energy"] * line["price"], abs=0.01)
    assert bill["energy"] == pytest.approx(tempo["energy"])
    assert bill["subscription"] == pytest.approx(tempo["fixed_cost"], abs=0.01)
    assert bill["total"] == pytest.approx(tempo["total_cost"], abs=0.01)
    assert bill["actual"] == pytest.approx(bill["total"], abs=0.01)
    assert str(bill["difference"]) == "0.0"


@pytest.mark.usefixtures("statistic", "sources")
async def test_bill_of_another_contract(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    entry = await setup_entry(hass, make_entry([TEMPO_CONTRACT, BASE_CONTRACT]))
    bill = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/bill",
        entry_id=entry.entry_id,
        contract_id="base0001",
        start="2026-03-01",
        end="2026-03-02",
    )
    action = await compare(hass, entry, "2026-03-01", "2026-03-02")
    assert bill["actual"] == action["actual"]["total_cost"]
    assert bill["difference"] == pytest.approx(
        action["contracts"][1]["total_cost"] - action["actual"]["total_cost"],
        abs=0.01,
    )


@pytest.mark.usefixtures("statistic", "sources")
async def test_bill_split_where_prices_change(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    offer = manual_contract(
        manual_period("2026-01-01", "2026-03-01"), manual_period("2026-03-02")
    )
    entry = await setup_entry(hass, make_entry([offer]))
    bill = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/bill",
        entry_id=entry.entry_id,
        contract_id="offer001",
        start="2026-01-01",
        end="2026-03-31",
    )
    assert [(period["start"], period["end"]) for period in bill["periods"]] == [
        ("2026-03-01T01:00:00+01:00", "2026-03-02T00:00:00+01:00"),
        ("2026-03-02T00:00:00+01:00", "2026-03-03T01:00:00+01:00"),
    ]
    assert [period["lines"][0]["energy"] for period in bill["periods"]] == [11.5, 12.5]
    # No contract is in force: nothing to compare the bill with.
    assert bill["actual"] is None
    assert bill["difference"] is None


@pytest.mark.usefixtures("statistic", "sources")
@pytest.mark.parametrize(
    ("message", "code"),
    [
        ({"entry_id": "unknown"}, "not_found"),
        ({"start": "2026-03-02", "end": "2026-03-01"}, "invalid_format"),
        # Days whose next day would overflow are refused, not a crash.
        ({"start": "0001-01-01"}, "invalid_format"),
        ({"end": "9999-12-31"}, "invalid_format"),
        ({"contract_id": "unknown"}, "not_found"),
    ],
)
async def test_bill_errors(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    message: dict[str, str],
    code: str,
) -> None:
    entry = await setup_entry(hass, make_entry([TEMPO_CONTRACT]))
    response = await command(
        hass_ws_client,
        hass,
        **{
            "type": f"{DOMAIN}/bill",
            "entry_id": entry.entry_id,
            "contract_id": "tempo001",
            "start": "2026-03-01",
            "end": "2026-03-02",
            **message,
        },
    )
    assert not response["success"]
    assert response["error"]["code"] == code


@pytest.mark.usefixtures("statistic", "sources")
async def test_compare_needs_a_loaded_entry(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    entry = await setup_entry(hass, make_entry([TEMPO_CONTRACT]))
    await hass.config_entries.async_unload(entry.entry_id)
    response = await command(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/compare",
        entry_id=entry.entry_id,
        start="2026-03-01",
        end="2026-03-02",
    )
    assert response["error"]["code"] == "not_allowed"


@pytest.mark.usefixtures("statistic", "sources")
async def test_panel_follows_the_entries(hass: HomeAssistant) -> None:
    await add_statistic(hass, OTHER_STATISTIC_ID)
    first = await setup_entry(hass, make_entry([TEMPO_CONTRACT]))
    second = await setup_entry(
        hass, make_entry([TEMPO_CONTRACT], statistic_id=OTHER_STATISTIC_ID)
    )
    assert frontend.async_panel_exists(hass, PANEL_URL_PATH)

    # Every change of contract reloads the entry: the page stays meanwhile.
    for entry in (first, second):
        await hass.config_entries.async_unload(entry.entry_id)
    assert frontend.async_panel_exists(hass, PANEL_URL_PATH)
    for entry in (first, second):
        await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    await hass.config_entries.async_set_disabled_by(
        first.entry_id, ConfigEntryDisabler.USER
    )
    assert frontend.async_panel_exists(hass, PANEL_URL_PATH)
    await hass.config_entries.async_remove(second.entry_id)
    await async_wait_recording_done(hass)
    assert not frontend.async_panel_exists(hass, PANEL_URL_PATH)

    await hass.config_entries.async_set_disabled_by(first.entry_id, None)
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    assert frontend.async_panel_exists(hass, PANEL_URL_PATH)
    await hass.config_entries.async_set_disabled_by(
        first.entry_id, ConfigEntryDisabler.USER
    )
    assert not frontend.async_panel_exists(hass, PANEL_URL_PATH)


@pytest.mark.usefixtures("statistic", "sources")
async def test_panel_module(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    hass.config.language = "fr"
    await setup_entry(hass, make_entry([TEMPO_CONTRACT]))
    panel = hass.data[frontend.DATA_PANELS][PANEL_URL_PATH]
    assert panel.sidebar_title == "Contrats"
    assert panel.config is not None
    custom = panel.config["_panel_custom"]
    assert custom["name"] == "electricity-contracts-panel"

    client = await hass_client()
    response = await client.get(custom["module_url"])
    assert response.status == 200
    assert "electricity-contracts-panel" in await response.text()


@pytest.mark.usefixtures("sources")
async def test_insights(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    await add_statistic(hass, hours=72)
    entry = await setup_entry(hass, make_entry([TEMPO_CONTRACT, BASE_CONTRACT]))
    insights = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/insights",
        entry_id=entry.entry_id,
        start="2026-03-02",
        end="2026-03-02",
    )
    [day] = insights["days"]
    action = await compare(hass, entry, "2026-03-02", "2026-03-02")
    assert day == {
        "date": "2026-03-02",
        "color": color_of(date(2026, 3, 2)).value,
        "energy": 12.0,
        # 16 hours from 6:00 to 22:00.
        "peak_energy": 8.0,
        "cost": action["actual"]["total_cost"],
        "temperature": None,
    }
    assert insights["profile"] == [0.5] * 24
    # No outdoor temperature in the options.
    assert insights["weather"] is None
    # 500 Wh every hour: 500 W all the time, and all the consumption.
    baseload = insights["baseload"]
    whole = await compare(hass, entry, "2026-03-01", "2026-03-04")
    assert baseload == {
        "power": 500,
        "nights": [{"date": "2026-03-02", "power": 500}],
        "share": 1.0,
        "annual_energy": 4380,
        # Every hour consumes the same: the average of the hours' prices is the
        # actual average price of the 72 hours.
        "annual_cost": pytest.approx(
            4380 * whole["actual"]["variable_cost"] / whole["actual"]["energy"],
            rel=1e-3,
        ),
    }
    # The day before isn't whole: the data starts at 1:00.
    assert insights["previous"] is None
    tempo = insights["tempo"]
    assert tempo["today"] == color_of(date(2026, 11, 7)).value
    # Not published yet, and nothing consumed lately to estimate from.
    assert tempo["tomorrow"] is None
    assert tempo["tomorrow_estimate"] is None
    season = tempo["season"]
    assert (season["start"], season["end"]) == ("2026-09-01", "2027-08-31")
    placed = [
        color_of(date(2026, 9, 1) + timedelta(days=offset)) for offset in range(68)
    ]
    assert season["red_left"] == 22 - placed.count(TempoColor.RED)
    assert season["white_left"] == 43 - placed.count(TempoColor.WHITE)
    assert season["white_left"] < 43

    third = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/insights",
        entry_id=entry.entry_id,
        start="2026-03-03",
        end="2026-03-03",
    )
    assert third["previous"] == {
        "start": "2026-03-02T00:00:00+01:00",
        "energy": 12.0,
        "cost": day["cost"],
    }


async def test_insights_estimate_tomorrow(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, sources: Sources
) -> None:
    # Tomorrow, Sunday 8 November, is published; the Sunday before was consumed.
    sources.public.async_calendar.side_effect = published_calendar(date(2026, 11, 8))
    await add_statistic(hass, hours=24 * 4, first=24 * 244)
    entry = await setup_entry(hass, make_entry([TEMPO_CONTRACT]))
    insights = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/insights",
        entry_id=entry.entry_id,
        start="2026-11-01",
        end="2026-11-07",
    )
    tempo = insights["tempo"]
    assert tempo["tomorrow"] == "blue"
    estimate = tempo["tomorrow_estimate"]
    assert estimate["energy"] == 12.0
    prices = TEMPO_PERIODS[1].prices
    assert estimate["cost"] == pytest.approx(
        8 * prices[Tranche.BLUE_HP] + 4 * prices[Tranche.BLUE_HC] + 189.98 / 365,
        abs=0.01,
    )
    costs = estimate["costs"]
    assert costs["blue"] == estimate["cost"]
    assert costs["red"] == pytest.approx(
        8 * prices[Tranche.RED_HP] + 4 * prices[Tranche.RED_HC] + 189.98 / 365,
        abs=0.01,
    )
    assert costs["blue"] < costs["white"] < costs["red"]


@pytest.mark.usefixtures("statistic", "sources")
async def test_insights_without_a_contract_in_force(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    entry = await setup_entry(hass, make_entry([BASE_CONTRACT]))
    insights = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/insights",
        entry_id=entry.entry_id,
        start="2026-03-01",
        end="2026-03-02",
    )
    assert insights == {
        "days": [],
        "daily": [],
        "profile": [],
        "previous": None,
        "tempo": None,
        "baseload": None,
        "weather": None,
    }


@pytest.mark.usefixtures("sources")
async def test_insights_weather(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    # From 2 March (midnight in Paris is 23:00 UTC), 16 days: day n is 18 - n °C
    # and consumes 6 kWh plus 2 kWh per degree day.
    days = 16
    energy = [(6 + 2 * day) * 1000 / 24 for day in range(days) for _ in range(24)]
    await add_statistic(hass, hours=24 * days, first=23, values=energy)
    await add_temperature(
        hass, [18.0 - day for day in range(days) for _ in range(24)], first=23
    )
    entry = await setup_entry(
        hass,
        make_entry([TEMPO_CONTRACT], options={CONF_TEMPERATURE: TEMPERATURE_ID}),
    )
    insights = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/insights",
        entry_id=entry.entry_id,
        start="2026-03-02",
        end="2026-03-17",
    )
    assert [day["temperature"] for day in insights["days"]] == [
        18.0 - day for day in range(days)
    ]
    degree_days = sum(range(days))
    total = sum(6 + 2 * day for day in range(days))
    assert insights["weather"] == {
        "base": 18.0,
        "base_fitted": True,
        "days": days,
        "degree_days": degree_days,
        "mean_temperature": 10.5,
        "slope": pytest.approx(2.0),
        "intercept": pytest.approx(6.0),
        # A straight line: no curve.
        "linear": pytest.approx(2.0),
        "square": pytest.approx(0.0, abs=1e-6),
        "reach": 15.0,
        "heating_share": pytest.approx(2 * degree_days / total, abs=1e-4),
    }
    # The quietest hour of the first night.
    assert insights["baseload"]["nights"][0] == {"date": "2026-03-02", "power": 250}
    # The second quietest of the 16 nights: 8 kWh over the day.
    assert insights["baseload"]["power"] == 333


@pytest.mark.usefixtures("statistic", "sources")
async def test_insights_weather_needs_days(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    entry = await setup_entry(
        hass,
        make_entry([TEMPO_CONTRACT], options={CONF_TEMPERATURE: TEMPERATURE_ID}),
    )
    insights = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/insights",
        entry_id=entry.entry_id,
        start="2026-03-01",
        end="2026-03-03",
    )
    # No temperature recorded, and too few days to fit anything.
    assert insights["weather"] == {
        "base": 18.0,
        "base_fitted": False,
        "days": 0,
        "degree_days": 0,
        "mean_temperature": None,
        "slope": None,
        "intercept": None,
        "linear": None,
        "square": None,
        "reach": None,
        "heating_share": None,
    }


@pytest.mark.usefixtures("statistic", "sources")
async def test_outlook(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    entry = await setup_entry(hass, make_entry([TEMPO_CONTRACT, BASE_CONTRACT]))
    outlook = await result(
        hass_ws_client, hass, type=f"{DOMAIN}/outlook", entry_id=entry.entry_id
    )
    assert outlook["contract"] == {"id": "tempo001", "name": "Tempo"}
    # Saturday 7 November, 10:00: a blue day; Sunday's color isn't published.
    prices = TEMPO_PERIODS[1].prices
    assert outlook["prices"] == [
        {
            "start": "2026-11-07T10:00:00+01:00",
            "end": "2026-11-07T22:00:00+01:00",
            "tranche": "blue_hp",
            "price": prices[Tranche.BLUE_HP],
        },
        {
            "start": "2026-11-07T22:00:00+01:00",
            "end": "2026-11-08T06:00:00+01:00",
            "tranche": "blue_hc",
            "price": prices[Tranche.BLUE_HC],
        },
        {
            "start": "2026-11-08T06:00:00+01:00",
            "end": "2026-11-08T10:00:00+01:00",
            "tranche": None,
            "price": None,
        },
    ]
    # The data stops in March, before the season: nothing spent, nothing known a
    # year before to project from.
    assert outlook["season"] == {
        "start": "2026-09-01",
        "end": "2027-08-31",
        # No hour of the new season yet: no day to say "spent up to".
        "until": None,
        "complete": True,
        "spent": {"cost": 0.0, "energy": 0.0},
        "projection": None,
        "total": None,
        "previous": None,
    }


@pytest.mark.usefixtures("sources")
async def test_outlook_spent_this_season(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    # The season's first two days, from midnight in Paris (22:00 UTC).
    first = (date(2026, 8, 31) - date(2026, 3, 1)).days * 24 + 22
    await add_statistic(hass, hours=48, first=first, values=[500.0] * 48)
    entry = await setup_entry(hass, make_entry([BASE_CONTRACT, TEMPO_CONTRACT]))
    outlook = await result(
        hass_ws_client, hass, type=f"{DOMAIN}/outlook", entry_id=entry.entry_id
    )
    action = await compare(hass, entry, "2026-09-01", "2026-09-02")
    season = outlook["season"]
    assert season["complete"] is True
    assert season["until"] == "2026-09-02"
    assert season["spent"] == {
        "cost": action["actual"]["total_cost"],
        "energy": 24.0,
    }


@pytest.mark.usefixtures("statistic", "sources")
async def test_outlook_without_a_contract_in_force(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    entry = await setup_entry(hass, make_entry([BASE_CONTRACT]))
    outlook = await result(
        hass_ws_client, hass, type=f"{DOMAIN}/outlook", entry_id=entry.entry_id
    )
    assert outlook == {"contract": None, "prices": [], "season": None}


LINKY_DAYS_ID = "linky:33333333333333"


async def add_linky_days(hass: HomeAssistant) -> None:
    """Import days the Linky only gave in total, then hours.

    27 and 28 February and 1 March hold 12 kWh each; 48 hours of 0.5 kWh follow
    from 2 March, French time.
    """
    first_hour = datetime(2026, 3, 2, tzinfo=FRANCE_TIME_ZONE).astimezone(UTC)
    starts = [
        datetime(2026, 2, 27, tzinfo=FRANCE_TIME_ZONE) + timedelta(days=days)
        for days in range(3)
    ]
    starts += [first_hour + timedelta(hours=hour) for hour in range(48)]
    values = [12000.0] * 3 + [500.0] * 48
    sums = [sum(values[: index + 1]) for index in range(len(values))]
    async_add_external_statistics(
        hass,
        {
            "mean_type": StatisticMeanType.NONE,
            "has_sum": True,
            "name": "Linky",
            "source": "linky",
            "statistic_id": LINKY_DAYS_ID,
            "unit_class": "energy",
            "unit_of_measurement": "Wh",
        },
        [
            StatisticData(start=start, state=value, sum=total)
            for start, value, total in zip(starts, values, sums, strict=True)
        ],
    )
    await async_wait_recording_done(hass)


@pytest.mark.usefixtures("sources")
async def test_linky_days_have_energy_without_cost(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    await add_linky_days(hass)
    entry = await setup_entry(
        hass, make_entry([TEMPO_CONTRACT], statistic_id=LINKY_DAYS_ID)
    )
    [listed] = await result(hass_ws_client, hass, type=f"{DOMAIN}/entries")
    assert listed["first_day"] == "2026-03-02"
    assert listed["energy_first_day"] == "2026-02-27"

    request = {"type": f"{DOMAIN}/compare", "entry_id": entry.entry_id}
    by_day = await result(
        hass_ws_client, hass, **request, start="2026-02-01", end="2026-03-31"
    )
    # The costs start with the hours.
    assert by_day["start"].startswith("2026-03-02")
    assert by_day["daily"] == {
        "first": "2026-02-27",
        "last": "2026-03-01",
        "days": 3,
        "energy": 36.0,
    }
    assert [
        (bucket["start"], bucket["energy"], bucket["actual"], bucket["daily"])
        for bucket in by_day["series"]
    ] == [
        ("2026-02-27", 12.0, None, True),
        ("2026-02-28", 12.0, None, True),
        ("2026-03-01", 12.0, None, True),
        ("2026-03-02", 12.0, by_day["series"][3]["contracts"]["tempo001"], False),
        ("2026-03-03", 12.0, by_day["series"][4]["contracts"]["tempo001"], False),
    ]
    assert by_day["series"][0]["contracts"] == {}

    # A month that holds such a day keeps the cost of its hours.
    by_month = await result(
        hass_ws_client, hass, **request, start="2026-01-01", end="2026-12-31"
    )
    february, march = by_month["series"]
    assert february == {
        "start": "2026-02-01",
        "energy": 24.0,
        "contracts": {},
        "actual": None,
        "daily": True,
        "daily_energy": 24.0,
    }
    hours_cost = (
        by_day["series"][3]["contracts"]["tempo001"]
        + by_day["series"][4]["contracts"]["tempo001"]
    )
    assert march["energy"] == 36.0
    assert march["daily_energy"] == 12.0
    assert march["daily"] is True
    assert march["contracts"]["tempo001"] == pytest.approx(hours_cost, abs=0.01)
    assert march["actual"] == march["contracts"]["tempo001"]

    # Before the first hour, only the days.
    before = await result(
        hass_ws_client, hass, **request, start="2026-02-01", end="2026-02-28"
    )
    assert before["start"] == before["end"]
    assert [bucket["start"] for bucket in before["series"]] == [
        "2026-02-27",
        "2026-02-28",
    ]

    insights = await result(
        hass_ws_client,
        hass,
        type=f"{DOMAIN}/insights",
        entry_id=entry.entry_id,
        start="2026-02-01",
        end="2026-03-31",
    )
    assert [(day["date"], day["energy"]) for day in insights["daily"]] == [
        ("2026-02-27", 12.0),
        ("2026-02-28", 12.0),
        ("2026-03-01", 12.0),
    ]
    # The hours alone make the other cards.
    assert [day["date"] for day in insights["days"]] == ["2026-03-02", "2026-03-03"]


@pytest.mark.usefixtures("statistic")
async def test_panel_leaves_with_a_disabled_retrying_entry(
    hass: HomeAssistant, sources: Sources
) -> None:
    sources.fail_prices()
    sources.fail_public()
    entry = make_entry([TEMPO_CONTRACT])
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert frontend.async_panel_exists(hass, PANEL_URL_PATH)
    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    assert not frontend.async_panel_exists(hass, PANEL_URL_PATH)
