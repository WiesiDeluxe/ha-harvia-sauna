"""Heater power can be typed in during setup and reconfigure (issue #25).

Only a fixed list could be picked; an EOS Cubo2 with 7.5 kW had no entry.
"""
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData

from custom_components.harvia_sauna.config_flow import parse_heater_power
from custom_components.harvia_sauna.const import (
    API_PROVIDER_HARVIAIO,
    API_PROVIDER_MYHARVIA,
    CONF_API_PROVIDER,
    CONF_HEATER_MODEL,
    CONF_HEATER_POWER,
    DOMAIN,
    HEATER_POWER_OPTIONS,
)

from .test_setup import DEVICE_ID, FakeApi, _setup

BAD = ["", " ", "abc", "0", "0.9", "50.1", "7500", "-7.5", "7.5.1", "nan", "inf", "1e1", "kW"]


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("7.5", "7.5"),
        ("7,5", "7.5"),
        (" 7.5 kW ", "7.5"),
        ("7.5KW", "7.5"),
        ("8", "8.0"),
        ("07.50", "7.5"),
        ("10.75", "10.75"),
        ("1", "1.0"),
        ("50", "50.0"),
    ],
)
def test_parse(typed: str, stored: str) -> None:
    assert parse_heater_power(typed) == stored


@pytest.mark.parametrize("typed", BAD)
def test_parse_refuses(typed: str) -> None:
    assert parse_heater_power(typed) is None


@pytest.mark.parametrize("value", HEATER_POWER_OPTIONS)
def test_listed_values_are_stored_as_before(value: str) -> None:
    assert parse_heater_power(value) == value


def _schema_default(result, key: str) -> str:
    return next(k for k in result["data_schema"].schema if k == key).default()


async def _to_heater_step(hass: HomeAssistant, api: FakeApi):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_API_PROVIDER: API_PROVIDER_HARVIAIO,
            CONF_USERNAME: "user@example.com",
            CONF_PASSWORD: "secret",
        },
    )
    assert result["step_id"] == "heater"
    return result


async def test_setup_with_a_typed_power(hass: HomeAssistant) -> None:
    api = FakeApi(API_PROVIDER_HARVIAIO)
    api.async_get_user_data = AsyncMock(return_value={"email": "user@example.com"})
    with (
        patch("custom_components.harvia_sauna.config_flow.create_api_client", return_value=api),
        patch("custom_components.harvia_sauna.create_api_client", return_value=api),
    ):
        result = await _to_heater_step(hass, api)
        assert _schema_default(result, CONF_HEATER_POWER) == "10.8"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HEATER_MODEL: "virta", CONF_HEATER_POWER: "7500"}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {CONF_HEATER_POWER: "invalid_power"}
        assert _schema_default(result, CONF_HEATER_MODEL) == "virta"
        assert _schema_default(result, CONF_HEATER_POWER) == "7500"
        assert not hass.config_entries.async_entries(DOMAIN)

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HEATER_MODEL: "other", CONF_HEATER_POWER: "7,5"}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Other / Unknown 7.5 kW"
    entry = result["result"]
    assert entry.data[CONF_HEATER_POWER] == "7.5"
    assert entry.data[CONF_USERNAME] == "user@example.com"
    device = hass.data[DOMAIN][entry.entry_id].data.devices[DEVICE_ID]
    assert device.heater_power == 7500


async def _reconfigure(hass: HomeAssistant, entry):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )


async def test_reconfigure_to_a_typed_power(hass: HomeAssistant) -> None:
    entry, api = await _setup(hass, API_PROVIDER_MYHARVIA)
    with patch("custom_components.harvia_sauna.create_api_client", return_value=api):
        result = await _reconfigure(hass, entry)
        assert _schema_default(result, CONF_HEATER_POWER) == "10.8"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_USERNAME: "user@example.com",
                CONF_HEATER_MODEL: "other",
                CONF_HEATER_POWER: "2.01 kW",
            },
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HEATER_POWER] == "2.01"
    assert entry.data[CONF_PASSWORD] == "secret"
    device = hass.data[DOMAIN][entry.entry_id].data.devices[DEVICE_ID]
    assert device.heater_power == 2010, "rounded, not cut off"

    # The typed value is offered again although it is not in the list
    result = await _reconfigure(hass, entry)
    assert _schema_default(result, CONF_HEATER_POWER) == "2.01"
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_reconfigure_refuses_and_keeps_the_entry(hass: HomeAssistant) -> None:
    entry, _ = await _setup(hass, API_PROVIDER_MYHARVIA)
    before = dict(entry.data)
    result = await _reconfigure(hass, entry)
    with patch(
        "custom_components.harvia_sauna.config_flow.create_api_client"
    ) as client:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_USERNAME: "new@example.com",
                CONF_PASSWORD: "new",
                CONF_HEATER_MODEL: "legend",
                CONF_HEATER_POWER: "abc",
            },
        )
    client.assert_not_called()
    assert result["errors"] == {CONF_HEATER_POWER: "invalid_power"}
    assert _schema_default(result, CONF_USERNAME) == "new@example.com"
    assert _schema_default(result, CONF_HEATER_MODEL) == "legend"
    assert _schema_default(result, CONF_HEATER_POWER) == "abc"
    assert dict(entry.data) == before
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_unknown_model_is_still_refused(hass: HomeAssistant) -> None:
    entry, _ = await _setup(hass, API_PROVIDER_MYHARVIA)
    result = await _reconfigure(hass, entry)
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_USERNAME: "user@example.com",
                CONF_HEATER_MODEL: "nope",
                CONF_HEATER_POWER: "7.5",
            },
        )
    hass.config_entries.flow.async_abort(result["flow_id"])
