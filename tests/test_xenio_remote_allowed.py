"""Xenio: "Remote control allowed" from two statusCodes bits (discussion #21).

A Xenio has no remoteAllowed field like a Fenix. On a panel where remote
control has to be switched on for every session, bit 3 of statusCodes
followed that setting in every test its owner made. The values below are the
readings posted in discussion #21 and issue #6. Two kinds are marked: the
door-open value of that panel was only described, not posted, and DrNiKa
never said how his unit is started, so his rows record what the sensor
shows, not something he confirmed.
"""
import json
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.harvia_sauna.const import (
    API_PROVIDER_HARVIAIO,
    API_PROVIDER_MYHARVIA,
    CONF_API_PROVIDER,
    CONF_HEATER_MODEL,
    CONF_HEATER_POWER,
    DOMAIN,
    STATUS_BIT_REMOTE_ALLOWED,
    STATUS_BITS_KNOWN,
)
from custom_components.harvia_sauna.coordinator import (
    decode_status_bits,
    status_remote_allowed,
)

from .test_setup import DEVICE_ID, FakeApi, _setup

# (reading, value, remote allowed)
CAPTURES: list[tuple[str, int, bool]] = [
    # distrob, discussion #21: remote has to be enabled at the panel
    ("distrob remote off", 0x80004, False),
    ("distrob remote on", 0x0C, True),
    ("distrob remote on, started at the panel", 0x2010C, True),
    # Described as "bit 3 off, bit 0 on, session_active and stopped true";
    # the number itself was not posted, bit 2 is assumed unchanged.
    ("distrob door open (as described)", 0x60005, False),
    # own CX110: remote permanently allowed
    ("CX110 idle", 4108, True),
    ("CX110 heating, light on", 137484, True),
    ("CX110 holding the target", 203052, True),
    ("CX110 door open", 399374, True),
    ("CX110 after the session", 331784, True),
    # MrVa55, issue #6
    ("MrVa55 idle", 12, True),
    ("MrVa55 heating", 131340, True),
    ("MrVa55 safety circuit open", 393230, True),
    # DrNiKa, issue #6: bit 3 clear in all four, remote setting not reported
    ("DrNiKa standby", 528388, False),
    ("DrNiKa heating", 528644, False),
    ("DrNiKa holding the target", 530724, False),
    ("DrNiKa heater off, light on", 530436, False),
]


def test_bit_position() -> None:
    """The bit is 3, as measured; bit 19 stays undecoded."""
    assert STATUS_BIT_REMOTE_ALLOWED == 8
    assert STATUS_BITS_KNOWN[3] == "remote_allowed"
    assert 19 not in STATUS_BITS_KNOWN


@pytest.mark.parametrize(
    ("value", "expected"),
    [(value, expected) for _, value, expected in CAPTURES],
    ids=[name for name, _, _ in CAPTURES],
)
def test_posted_readings(value: int, expected: bool) -> None:
    """The sensor state for every reading posted so far."""
    assert status_remote_allowed(value) is expected
    # statusCodes is kept as a string on the device
    assert status_remote_allowed(str(value)) is expected


@pytest.mark.parametrize("value", [None, "", "not a number"])
def test_unknown_without_a_status(value: Any) -> None:
    """Unknown only while there is no readable status."""
    assert status_remote_allowed(value) is None


def test_only_bit_3_decides() -> None:
    """No other bit changes the answer, bit 19 included."""
    others = 0xFFFFFFFF & ~STATUS_BIT_REMOTE_ALLOWED
    assert status_remote_allowed(others) is False
    assert status_remote_allowed(0) is False
    assert status_remote_allowed(STATUS_BIT_REMOTE_ALLOWED) is True
    assert status_remote_allowed(0xFFFFFFFF) is True
    assert status_remote_allowed(0x80008) is True  # bit 3 and bit 19


def test_decoded_attributes_name_the_bit() -> None:
    """Bit 3 is decoded by name; bit 19 stays listed as unknown."""
    off = decode_status_bits(0x80004)
    assert off["remote_allowed"] is False
    assert "remote_disabled" not in off
    assert off["unknown_bits"] == [2, 19]

    on = decode_status_bits(4108)
    assert on["remote_allowed"] is True
    assert on["unknown_bits"] == [2, 12]

    # The bits known before are still decoded as before
    door = decode_status_bits(399374)
    assert door["door_open"] is True
    assert door["light"] is True
    assert door["session_active"] is True
    assert door["stopped"] is True
    assert door["heat_demand"] is False
    assert door["target_reached"] is False
    assert door["raw_hex"] == "0x6180e"


def _entity_id(hass: HomeAssistant) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, f"{DEVICE_ID}_remote_allowed"
    )
    assert entity_id is not None
    return entity_id


async def _push_status(hass: HomeAssistant, entry, status_codes: int) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator._async_handle_ws_update(
        {
            "onStateUpdated": {
                "reported": json.dumps(
                    {"deviceId": DEVICE_ID, "statusCodes": status_codes}
                )
            }
        }
    )
    await hass.async_block_till_done()


async def test_xenio_entity_follows_the_status_bits(hass: HomeAssistant) -> None:
    """The Xenio gets the entity, and it follows pushed status codes."""
    entry, _ = await _setup(hass, API_PROVIDER_MYHARVIA)
    entity_id = _entity_id(hass)

    # The fake shadow starts with 4108 (bit 3)
    assert hass.states.get(entity_id).state == "on"

    await _push_status(hass, entry, 0x80004)
    assert hass.states.get(entity_id).state == "off"

    await _push_status(hass, entry, 0x0C)
    assert hass.states.get(entity_id).state == "on"

    # door opened on that panel: neither bit 3 nor bit 19
    await _push_status(hass, entry, 0x60005)
    assert hass.states.get(entity_id).state == "off"


async def test_xenio_entity_is_unknown_without_status(hass: HomeAssistant) -> None:
    """No statusCodes in the shadow: unknown, not off."""
    api = FakeApi(API_PROVIDER_MYHARVIA)
    real = api.async_get_device_state

    async def without_status(device_id: str) -> dict:
        state = await real(device_id)
        state.pop("statusCodes", None)
        return state

    api.async_get_device_state = without_status  # type: ignore[method-assign]
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_API_PROVIDER: API_PROVIDER_MYHARVIA,
            CONF_HEATER_MODEL: "other",
            CONF_HEATER_POWER: "10.8",
        },
        options={},
        unique_id="user@example.com",
    )
    entry.add_to_hass(hass)
    with patch("custom_components.harvia_sauna.create_api_client", return_value=api):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert hass.states.get(_entity_id(hass)).state == "unknown"


async def test_status_sensor_and_diagnostics_show_the_bit(hass: HomeAssistant) -> None:
    """The decoded bit reaches the status codes sensor and the diagnostics."""
    from custom_components.harvia_sauna.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    entry, api = await _setup(hass, API_PROVIDER_MYHARVIA)
    registry = er.async_get(hass)
    status_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DEVICE_ID}_status_codes"
    )
    assert status_id is not None
    registry.async_update_entity(status_id, disabled_by=None)
    with patch("custom_components.harvia_sauna.create_api_client", return_value=api):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    await _push_status(hass, entry, 0x80004)
    attrs = hass.states.get(status_id).attributes
    assert attrs["remote_allowed"] is False
    assert attrs["unknown_bits"] == [2, 19]

    await _push_status(hass, entry, 0x0C)
    attrs = hass.states.get(status_id).attributes
    assert attrs["remote_allowed"] is True
    assert attrs["unknown_bits"] == [2]

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert '"remote_allowed": true' in json.dumps(diag)


async def test_xenio_entity_is_one_diagnostic_entity(hass: HomeAssistant) -> None:
    """Exactly one entity per device, in the diagnostic category."""
    entry, _ = await _setup(hass, API_PROVIDER_MYHARVIA)
    registry = er.async_get(hass)
    matches = [
        e
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if e.unique_id == f"{DEVICE_ID}_remote_allowed"
    ]
    assert len(matches) == 1
    assert matches[0].domain == "binary_sensor"
    assert matches[0].entity_category == "diagnostic"
    assert matches[0].disabled_by is None
    assert matches[0].translation_key == "remote_allowed"


async def test_fenix_entity_still_reads_its_own_field(hass: HomeAssistant) -> None:
    """On a Fenix the entity comes from remoteAllowed, never from status bits."""
    entry, api = await _setup(hass, API_PROVIDER_HARVIAIO)
    registry = er.async_get(hass)
    matches = [
        e
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if e.unique_id == f"{DEVICE_ID}_remote_allowed"
    ]
    assert len(matches) == 1
    entity_id = matches[0].entity_id
    assert hass.states.get(entity_id).state == "off"

    coordinator = hass.data[DOMAIN][entry.entry_id]
    # remoteAllowed on, together with a status value that would say "off"
    api.state_overrides = {"remoteAllowed": 1, "statusCodes": 0x80004}
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "on"

    # and the other way round
    api.state_overrides = {"remoteAllowed": 0, "statusCodes": 0x0C}
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "off"


@pytest.mark.parametrize("provider", [API_PROVIDER_MYHARVIA, API_PROVIDER_HARVIAIO])
def test_one_description_per_key_and_controller(provider: str) -> None:
    """Xenio and Fenix share the key, so each must see exactly one description.

    Two descriptions with one key for the same controller would ask Home
    Assistant for the same unique ID twice; it keeps the first and logs an
    error for the second.
    """
    from custom_components.harvia_sauna.binary_sensor import (
        BINARY_SENSOR_DESCRIPTIONS,
    )

    keys = [
        d.key
        for d in BINARY_SENSOR_DESCRIPTIONS
        if d.providers is None or provider in d.providers
    ]
    assert keys.count("remote_allowed") == 1
    assert len(keys) == len(set(keys))
