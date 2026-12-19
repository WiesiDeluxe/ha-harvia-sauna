"""Thermostat target with Home Assistant set to Fahrenheit (issue #23).

109 °F arrives as 42.78 °C. The integration cut the fraction off, so "+1 °F"
from 108 °F (42 °C) landed on 42 °C again: raising the target one step at a
time never changed it.
"""
import pytest
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_conversion import TemperatureConverter
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.harvia_sauna.climate import whole_degrees
from custom_components.harvia_sauna.const import API_PROVIDER_MYHARVIA, DOMAIN

from .test_setup import DEVICE_ID, _setup


def _f(celsius: float) -> int:
    """The whole Fahrenheit value Home Assistant shows for a Celsius target."""
    return round(
        TemperatureConverter.convert(
            celsius, UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT
        )
    )


def _c(fahrenheit: float) -> float:
    return TemperatureConverter.convert(
        fahrenheit, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS
    )


def test_reported_case() -> None:
    """42 °C shown as 108 °F, 109 °F asked for: 43 °C, not 42."""
    assert _f(42) == 108
    assert whole_degrees(_c(109), 42) == 43


@pytest.mark.parametrize("current", range(40, 110))
def test_one_step_up_always_raises(current: int) -> None:
    """+1 °F raises the target by one or two whole °C, never zero."""
    new = whole_degrees(_c(_f(current) + 1), current)
    assert new == current + 1


@pytest.mark.parametrize("current", range(41, 111))
def test_one_step_down_always_lowers(current: int) -> None:
    new = whole_degrees(_c(_f(current) - 1), current)
    assert new == current - 1


@pytest.mark.parametrize("current", range(40, 111))
def test_same_value_again_changes_nothing(current: int) -> None:
    """Sending the shown Fahrenheit value back keeps the target."""
    assert whole_degrees(_c(_f(current)), current) == current


@pytest.mark.parametrize("current", [40, 62, 75, 110])
@pytest.mark.parametrize("requested", range(40, 111))
def test_celsius_requests_are_passed_on_unchanged(current: int, requested: int) -> None:
    """A Celsius system sends whole degrees: no rounding, no extra step."""
    assert whole_degrees(float(requested), current) == requested
    assert whole_degrees(requested, None) == requested


@pytest.mark.parametrize(
    ("requested", "current", "expected"),
    [
        (65.56, 60, 66),  # 150 °F set directly: nearest whole degree
        (65.0, 60, 65),  # 149 °F
        (66.11, 60, 66),  # 151 °F
        (42.4, 60, 42),
        (42.5, 60, 43),  # halves go up, also on even numbers
        (43.5, 60, 44),
        (42.78, None, 43),  # no known target: plain rounding
        (42.1, 42, 42),  # closer than a Fahrenheit step: not a request to move
        (41.9, 42, 42),
        (42.3, 42, 43),
        (41.7, 42, 41),
    ],
)
def test_rounding(requested: float, current: float | None, expected: int) -> None:
    assert whole_degrees(requested, current) == expected


def test_result_is_an_int() -> None:
    assert type(whole_degrees(42.78, 42)) is int
    assert type(whole_degrees(42.0, None)) is int


async def test_thermostat_in_fahrenheit(hass: HomeAssistant) -> None:
    """End to end: Home Assistant in °F, target raised and lowered by 1 °F."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry, api = await _setup(hass, API_PROVIDER_MYHARVIA)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    device = coordinator.data.devices[DEVICE_ID]
    entity_id = er.async_get(hass).async_get_entity_id(
        "climate", DOMAIN, f"{DEVICE_ID}_thermostat"
    )

    device.target_temp = 42
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).attributes["temperature"] == 108

    await hass.services.async_call(
        "climate", "set_temperature",
        {"entity_id": entity_id, "temperature": 109}, blocking=True,
    )
    assert api.writes[-1] == (DEVICE_ID, {"targetTemp": 43})
    assert device.target_temp == 43
    assert hass.states.get(entity_id).attributes["temperature"] == 109

    # 43 °C is shown as 109 °F; 110 °F is 43.33 °C and would round back
    await hass.services.async_call(
        "climate", "set_temperature",
        {"entity_id": entity_id, "temperature": 110}, blocking=True,
    )
    assert api.writes[-1] == (DEVICE_ID, {"targetTemp": 44})

    await hass.services.async_call(
        "climate", "set_temperature",
        {"entity_id": entity_id, "temperature": 110}, blocking=True,
    )
    assert api.writes[-1] == (DEVICE_ID, {"targetTemp": 43})


async def test_thermostat_in_celsius_is_unchanged(hass: HomeAssistant) -> None:
    _, api = await _setup(hass, API_PROVIDER_MYHARVIA)
    entity_id = er.async_get(hass).async_get_entity_id(
        "climate", DOMAIN, f"{DEVICE_ID}_thermostat"
    )
    for value in (63, 62, 80, 40, 110):
        await hass.services.async_call(
            "climate", "set_temperature",
            {"entity_id": entity_id, "temperature": value}, blocking=True,
        )
        assert api.writes[-1] == (DEVICE_ID, {"targetTemp": value})
        assert type(api.writes[-1][1]["targetTemp"]) is int


@pytest.mark.parametrize("current", [None, "", "abc", [], "unknown"])
def test_unusable_current_target_falls_back_to_rounding(current) -> None:
    assert whole_degrees(42.78, current) == 43


def test_current_target_as_float_or_text() -> None:
    assert whole_degrees(43.33, 43.0) == 44
    assert whole_degrees(43.33, "43") == 44
