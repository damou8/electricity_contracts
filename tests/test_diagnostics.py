"""Tests of the diagnostics."""

import json
from unittest.mock import patch

import pytest
from elec_tariffs import ContractKind
from homeassistant.components.diagnostics import REDACTED
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import get_instance
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.electricity_contracts.const import (
    CONF_HEATING_STATISTICS,
    CONF_INDOOR_TEMPERATURES,
    CONF_PRICE_ENTITY,
    CONF_RTE_CLIENT_ID,
    CONF_RTE_CLIENT_SECRET,
    CONF_TEMPERATURE,
    CONF_WATER_STATISTIC,
    PRICING_ENTITY,
    SECTION_HEATING,
    SECTION_WATER,
)

from .conftest import (
    MANUAL_CONTRACT,
    TEMPO_CONTRACT,
    busy_recorder,
    contract_subentry,
    make_entry,
)


@pytest.mark.usefixtures("statistic", "sources")
async def test_diagnostics_hide_personal_data(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    entry = make_entry(
        [TEMPO_CONTRACT],
        options={CONF_RTE_CLIENT_ID: "my-id", CONF_RTE_CLIENT_SECRET: "my-secret"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    text = json.dumps(result)
    for secret in ("00000000000000", "my-id", "my-secret"):
        assert secret not in text
    assert result["entry"]["title"] == REDACTED
    assert result["entry"]["data"] == {"statistic_id": REDACTED}
    assert result["entry"]["subentries"][0]["title"] == "Tempo"
    sources = result["sources"]
    assert sources["first_day"] == "2026-03-01"
    assert sources["tempo_sources"] == "rte_public+rte_official"
    # Whole seasons: from 1 September 2025 to today.
    assert sources["calendar"]["days"] == 433
    assert sources["calendar"]["last"] == "2026-11-07"
    assert sources["prices"]["tempo:6"]["periods"] == 2
    costing = sources["costing"]
    assert costing["contracts"]["tempo001"] == {
        "first_hour": "2026-03-01T00:00:00+00:00",
        "last_hour": "2026-03-02T23:00:00+00:00",
        "waiting": None,
    }
    assert costing["actual"]["last_hour"] == "2026-03-02T23:00:00+00:00"


@pytest.mark.usefixtures("statistic", "sources")
async def test_diagnostics_hide_the_names_of_the_home(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    entry = make_entry(
        [
            contract_subentry(
                "Spot",
                uid="sensor001",
                kind=ContractKind.BASE,
                pricing=PRICING_ENTITY,
                price_entity="sensor.kitchen_price",
            )
        ],
        options={
            CONF_TEMPERATURE: "sensor.garden_temperature",
            CONF_INDOOR_TEMPERATURES: ["sensor.bedroom_temperature"],
            SECTION_HEATING: {CONF_HEATING_STATISTICS: ["sensor.living_room_heater"]},
            SECTION_WATER: {CONF_WATER_STATISTIC: "sensor.bathroom_boiler"},
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    options = result["entry"]["options"]
    assert options[CONF_TEMPERATURE] == REDACTED
    assert options[CONF_INDOOR_TEMPERATURES] == REDACTED
    assert options[SECTION_HEATING][CONF_HEATING_STATISTICS] == REDACTED
    assert options[SECTION_WATER][CONF_WATER_STATISTIC] == REDACTED
    assert result["entry"]["subentries"][0]["data"][CONF_PRICE_ENTITY] == REDACTED
    text = json.dumps(result)
    for room in ("kitchen", "garden", "bedroom", "living_room", "bathroom"):
        assert room not in text


@pytest.mark.usefixtures("statistic", "sources")
async def test_diagnostics_of_a_waiting_contract(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    entry = make_entry([MANUAL_CONTRACT])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    costing = result["sources"]["costing"]
    assert costing["contracts"]["offer001"] == {
        "first_hour": None,
        "last_hour": None,
        "waiting": {"reason": "price", "day": "2026-03-01"},
    }
    assert costing["actual"] is None


@pytest.mark.usefixtures("statistic", "sources")
async def test_diagnostics_of_an_entry_not_loaded(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    entry = make_entry([TEMPO_CONTRACT])
    entry.add_to_hass(hass)
    with patch.object(
        get_instance(hass), "async_get_commit_future", return_value=busy_recorder(hass)
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert result["sources"] is None
    assert result["entry"]["title"] == REDACTED
