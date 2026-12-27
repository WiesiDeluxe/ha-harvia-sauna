"""A MyHarvia sauna sensor is a device of its own, not a controller (#18).

Up to 2.11.0b17 a sensor that could be read was added like a Fenix: with a
thermostat and switches for a heater, a light and a fan it does not have,
and its battery, Wi-Fi signal and "target reached" were dropped.

The payloads are the ones a real sensor sent (firmware 3.0.138, diagnostics
of 27 Dec 2026 in #18), with an invented device ID and Wi-Fi name.
"""
import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from custom_components.harvia_sauna import light_sync
from custom_components.harvia_sauna.ambilight import HarviaAmbilight
from custom_components.harvia_sauna.api_harviaio import (
    _normalize_state_payload,
    _normalize_telemetry_payload,
)
from custom_components.harvia_sauna.const import (
    AMBI_CURVE_FULL,
    API_PROVIDER_HARVIAIO,
    CONF_AMBI_ZONE1_CURVE,
    CONF_AMBI_ZONE1_LIGHTS,
    CONF_API_PROVIDER,
    CONF_HEATER_MODEL,
    CONF_HEATER_POWER,
    CONF_LIGHT_SYNC_MODE,
    CONF_LINKED_LIGHTS,
    DOMAIN,
    LIGHT_SYNC_BIDIRECTIONAL,
    SAUNA_SENSOR_ENTITIES,
    SERVICE_READY_AT,
)
from custom_components.harvia_sauna.coordinator import (
    DEVICE_STALE_TIMEOUT,
    HarviaDeviceData,
    _apply_telemetry_data,
)
from custom_components.harvia_sauna.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.harvia_sauna.errors import HarviaNotFoundError
from custom_components.harvia_sauna.websocket_harviaio import HarviaIoWebSocketManager

from .test_setup import DEVICE_ID, FakeApi

SENSOR_ID = "5e11507a-0000-4000-8000-0000000018aa"
CONTROLLER_DOMAINS = {"climate", "switch", "number", "select", "datetime"}

# What the sensor reported as its state while the sauna was heating up
SENSOR_REPORTED = {
    "resetReason": 4, "resetCount": 5, "deviceFwVersion": "3.0.138",
    "wifissid": "HomeNet", "subStateIds": ["C1"],
    "heatingCurve": [240, 240, 240, 240, 240, 270, 300, 360, 420, 510, 630, 780, 960],
    "updateInterval": 60, "stage": "prod", "modem": "wifi", "saunaStatus": 1,
    "wakeUpTemp": 40, "sleepTempDrop": 20, "targetTemp": 75,
    "sleepNoPresenceTime": 60, "PIRThreshold": 20, "PIRTest": False,
    "cloudLogging": 0, "batteryWarningThreshold": 8.5, "batteryOkThreshold": 9.9,
    "displayName": "",
    "heater": {"type": "", "continuous": False, "model": "", "power": 0, "stones": 0},
}
# One frame of its measurement feed (devicesMeasurementsUpdateFeed.item.data)
SENSOR_MEASUREMENT = {
    "tempEsp": 39, "temp": 45.22100067138672, "hum": 24.6879997253418,
    "resetCnt": 5, "targetTemp": 75, "saunaStatus": 1, "totalHours": 0,
    "presence": 258, "batteryVoltage": 10.377599716186523,
    "batteryLoadV": 9.83940029144287, "batteryMedianV": 9.85319995880127,
    "heapSize": 85200, "rssi": -80, "targetReached": False, "timeToTarget": 20,
}
NO_LATEST_DATA = HarviaNotFoundError(
    'HTTP 404: {"error":"Not Found","message":"Latest data for device '
    f"'{SENSOR_ID}' and cabin 'C1' not found\"}}"
)
NO_STATE = HarviaNotFoundError(
    'HTTP 404: {"error":"Not Found","message":"Shadow \'C1\' for device '
    f"'{SENSOR_ID}' not found\"}}"
)


def _frame(timestamp: str = "1798369269800", **changes) -> dict:
    """A measurement frame as the API client hands it to the coordinator."""
    return _normalize_telemetry_payload(
        {
            "deviceId": SENSOR_ID,
            "timestamp": timestamp,
            "type": "SaunaSensor",
            "data": {**SENSOR_MEASUREMENT, **changes},
        }
    )


class SensorAccountApi(FakeApi):
    """A harvia.io account with a sauna sensor, alone or next to a Fenix."""

    def __init__(self, device_ids: list[str]) -> None:
        super().__init__(API_PROVIDER_HARVIAIO)
        self.device_ids = device_ids
        self.sensor_has_measured = True
        self.sensor_state_missing = False

    async def async_get_devices(self):
        return [
            {
                "device_id": i,
                "raw": {
                    "deviceId": i,
                    "type": "SaunaSensor" if i == SENSOR_ID else "Fenix",
                },
            }
            for i in self.device_ids
        ]

    async def async_get_device_state(self, device_id: str) -> dict:
        if device_id != SENSOR_ID:
            return await super().async_get_device_state(device_id)
        if self.sensor_state_missing:
            raise NO_STATE
        raw = {
            "state": SENSOR_REPORTED,
            "connectionState": {"connected": False, "updatedTimestamp": "1798369270740"},
        }
        self._raw_state[device_id] = raw
        return _normalize_state_payload(device_id, raw)

    async def async_get_latest_device_data(self, device_id: str) -> dict:
        if device_id != SENSOR_ID:
            return await super().async_get_latest_device_data(device_id)
        if not self.sensor_has_measured:
            raise NO_LATEST_DATA
        self._raw_telemetry[device_id] = {"data": SENSOR_MEASUREMENT}
        return _frame()


def _entry(options: dict | None = None) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_API_PROVIDER: API_PROVIDER_HARVIAIO,
            CONF_HEATER_MODEL: "other",
            CONF_HEATER_POWER: "9.0",
        },
        options=options or {},
        unique_id="user@example.com",
    )


async def _setup_account(
    hass: HomeAssistant,
    device_ids: list[str],
    entry: MockConfigEntry | None = None,
    api: SensorAccountApi | None = None,
) -> tuple[MockConfigEntry, SensorAccountApi]:
    api = api or SensorAccountApi(device_ids)
    entry = entry or _entry()
    if entry.entry_id not in {e.entry_id for e in hass.config_entries.async_entries()}:
        entry.add_to_hass(hass)
    with patch("custom_components.harvia_sauna.create_api_client", return_value=api):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, api


async def _push(hass: HomeAssistant, coordinator, **changes) -> None:
    """A frame of the measurement feed, as the websocket manager forwards it."""
    frame = _frame(**changes)
    await coordinator._async_handle_ws_update(
        {
            "onDataUpdates": {
                "item": {
                    "deviceId": SENSOR_ID,
                    "timestamp": frame.get("timestamp"),
                    "data": json.dumps(frame),
                }
            }
        }
    )
    await hass.async_block_till_done()


async def _poll(hass: HomeAssistant, coordinator) -> None:
    await coordinator.async_refresh()
    await hass.async_block_till_done()


def _own(hass: HomeAssistant, entry: MockConfigEntry, device_id: str) -> set:
    """(domain, key) of every entity a device has in the registry."""
    prefix = f"{device_id}_"
    return {
        (e.domain, e.unique_id[len(prefix):])
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.unique_id.startswith(prefix)
    }


def _state(hass: HomeAssistant, domain: str, key: str, device_id: str = SENSOR_ID):
    entity_id = er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{device_id}_{key}"
    )
    assert entity_id, f"{domain} {key} was not created"
    return hass.states.get(entity_id)


# --- its entities ------------------------------------------------------------


async def test_a_sensor_gets_what_a_sensor_has_and_nothing_of_a_controller(
    hass: HomeAssistant,
) -> None:
    entry, _ = await _setup_account(hass, [SENSOR_ID])
    assert entry.state is ConfigEntryState.LOADED
    coordinator = hass.data[DOMAIN][entry.entry_id]

    assert _own(hass, entry, SENSOR_ID) == set(SAUNA_SENSOR_ENTITIES)
    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert not {e.domain for e in entries} & CONTROLLER_DOMAINS
    assert all(e.disabled_by is None for e in entries), "humidity and Wi-Fi are on"
    assert not hass.config_entries.flow.async_progress()

    # The cloud says not connected and nothing has arrived yet: asleep
    assert _state(hass, "sensor", "current_temperature").state == STATE_UNAVAILABLE

    await _push(hass, coordinator)
    assert _state(hass, "sensor", "current_temperature").state == "45.2"
    assert _state(hass, "sensor", "sauna_sensor_humidity").state == "24.7"
    assert _state(hass, "sensor", "target_temperature").state == "75"
    assert _state(hass, "sensor", "time_to_ready").state == "20.0"
    assert _state(hass, "sensor", "battery_voltage").state == "10.38"
    assert _state(hass, "sensor", "sauna_sensor_wifi_rssi").state == "-80"
    assert _state(hass, "binary_sensor", "ready").state == "off"

    device = next(
        d
        for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if (DOMAIN, SENSOR_ID) in d.identifiers
    )
    assert device.model == "Sauna sensor", "not the heater chosen at setup"
    assert device.name == "Harvia Sauna Sensor", "the cloud reports an empty name"
    assert device.sw_version == "3.0.138"


async def test_ready_and_the_time_follow_what_the_sensor_reports(
    hass: HomeAssistant,
) -> None:
    entry, _ = await _setup_account(hass, [SENSOR_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await _push(hass, coordinator, targetReached=True, timeToTarget=0, temp=75.4)
    assert _state(hass, "binary_sensor", "ready").state == "on"
    assert _state(hass, "sensor", "time_to_ready").state == "0.0"
    assert _state(hass, "sensor", "current_temperature").state == "75.4"


async def test_its_own_messages_arrive_through_the_websocket(
    hass: HomeAssistant,
) -> None:
    """The two messages of one wake-up, shaped as the cloud sent them."""
    entry, api = await _setup_account(hass, [SENSOR_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    manager = HarviaIoWebSocketManager(api, coordinator._async_handle_ws_update)

    await manager._handle_message("data", {"payload": {"data": {
        "devicesMeasurementsUpdateFeed": {"receiver": SENSOR_ID, "item": {
            "deviceId": SENSOR_ID,
            "subId": "C1",
            "timestamp": "1798369269800",
            "sessionId": f"{SENSOR_ID}_1798369186",
            "type": "SaunaSensor",
            "data": json.dumps(SENSOR_MEASUREMENT),
        }},
    }}})
    await manager._handle_message("device", {"payload": {"data": {
        "devicesStatesUpdateFeed": {"receiver": SENSOR_ID, "item": {
            "deviceId": SENSOR_ID,
            "desired": json.dumps({"timezone": "Europe/Helsinki"}),
            "reported": json.dumps(SENSOR_REPORTED),
            "connectionState": {
                "connected": False, "updatedTimestamp": "1798369270740",
            },
        }},
    }}})
    await hass.async_block_till_done()

    assert _state(hass, "sensor", "current_temperature").state == "45.2"
    assert _state(hass, "sensor", "sauna_sensor_humidity").state == "24.7"
    assert _state(hass, "sensor", "battery_voltage").state == "10.38"
    assert _state(hass, "sensor", "sauna_sensor_wifi_rssi").state == "-80"
    assert _state(hass, "sensor", "time_to_ready").state == "20.0"
    assert _state(hass, "binary_sensor", "ready").state == "off"
    assert _state(hass, "binary_sensor", "cloud_connection").state == "off"
    assert coordinator.data.devices[SENSOR_ID].firmware_version == "3.0.138"


async def test_a_warm_sensor_is_not_a_running_heater(hass: HomeAssistant) -> None:
    """Its saunaStatus is 1 the whole time, which on a Fenix means heating."""
    started: list = []
    hass.bus.async_listen(f"{DOMAIN}_session_start", started.append)
    entry, _ = await _setup_account(hass, [SENSOR_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    for temperature in (50, 60, 70, 76):
        await _push(hass, coordinator, temp=temperature)
        await _poll(hass, coordinator)
    sensor = coordinator.data.devices[SENSOR_ID]
    assert sensor.sauna_status == 1
    assert not sensor.active
    assert not sensor._session_active
    assert sensor.energy_kwh == 0.0
    assert started == []


async def test_a_state_message_does_not_blank_the_time(hass: HomeAssistant) -> None:
    """A controller's estimate is cleared by every state while it is off."""
    entry, api = await _setup_account(hass, [SENSOR_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await _push(hass, coordinator)
    state = await api.async_get_device_state(SENSOR_ID)
    await coordinator._async_handle_ws_update(
        {"onStateUpdated": {"reported": json.dumps(state)}}
    )
    await hass.async_block_till_done()
    assert _state(hass, "sensor", "time_to_ready").state == "20.0"


async def test_a_sensor_that_went_back_to_sleep_is_unavailable(
    hass: HomeAssistant,
) -> None:
    entry, _ = await _setup_account(hass, [SENSOR_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await _push(hass, coordinator)
    assert _state(hass, "sensor", "sauna_sensor_humidity").state == "24.7"
    coordinator.data.devices[SENSOR_ID]._device_frame_ts -= DEVICE_STALE_TIMEOUT + 1
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert _state(hass, "sensor", "sauna_sensor_humidity").state == STATE_UNAVAILABLE


# --- next to a heater ---------------------------------------------------------


async def test_a_heater_next_to_the_sensor_keeps_everything_of_its_own(
    hass: HomeAssistant,
) -> None:
    entry, _ = await _setup_account(hass, [SENSOR_ID, DEVICE_ID])
    assert entry.state is ConfigEntryState.LOADED
    assert _own(hass, entry, SENSOR_ID) == set(SAUNA_SENSOR_ENTITIES)
    of_the_heater = _own(hass, entry, DEVICE_ID)
    assert {domain for domain, _ in of_the_heater} >= CONTROLLER_DOMAINS
    assert ("climate", "thermostat") in of_the_heater
    assert ("sensor", "battery_voltage") not in of_the_heater


async def test_a_plan_without_a_device_is_for_the_heater(hass: HomeAssistant) -> None:
    """The sensor is listed first; "the first device" used to be the default."""
    entry, _ = await _setup_account(hass, [SENSOR_ID, DEVICE_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert list(coordinator.data.devices) == [SENSOR_ID, DEVICE_ID]
    assert coordinator.preheat._default_device_id() == DEVICE_ID

    ready_at = dt_util.now().replace(microsecond=0) + dt_util.dt.timedelta(hours=12)
    await hass.services.async_call(
        DOMAIN, SERVICE_READY_AT, {"ready_at": ready_at.isoformat()}, blocking=True
    )
    assert coordinator.preheat._schedule["device_id"] == DEVICE_ID
    await coordinator.preheat.async_cancel()


async def test_no_session_can_be_planned_for_a_sensor(hass: HomeAssistant) -> None:
    entry, api = await _setup_account(hass, [SENSOR_ID, DEVICE_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    ready_at = dt_util.now().replace(microsecond=0) + dt_util.dt.timedelta(hours=12)
    with pytest.raises(ServiceValidationError, match="no heater"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_READY_AT,
            {"ready_at": ready_at.isoformat(), "device_id": SENSOR_ID},
            blocking=True,
        )
    assert coordinator.preheat._schedule is None
    assert api.writes == []


async def test_a_sensor_alone_has_nothing_to_plan(hass: HomeAssistant) -> None:
    entry, api = await _setup_account(hass, [SENSOR_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert coordinator.preheat._default_device_id() is None
    ready_at = dt_util.now().replace(microsecond=0) + dt_util.dt.timedelta(hours=12)
    with pytest.raises(ServiceValidationError, match="no heater"):
        await hass.services.async_call(
            DOMAIN, SERVICE_READY_AT, {"ready_at": ready_at.isoformat()}, blocking=True
        )
    assert coordinator.preheat._schedule is None
    assert api.writes == []


# --- nothing is sent to a sensor ---------------------------------------------


async def test_no_command_is_sent_to_a_sensor(hass: HomeAssistant) -> None:
    entry, api = await _setup_account(hass, [SENSOR_ID, DEVICE_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    with pytest.raises(HomeAssistantError, match="sauna sensor"):
        await coordinator.async_request_state_change(SENSOR_ID, {"light": 1})
    with pytest.raises(HomeAssistantError, match="sauna sensor"):
        await coordinator.async_set_active_profile(SENSOR_ID, 1)
    assert api.writes == []

    await coordinator.async_request_state_change(DEVICE_ID, {"light": 1})
    assert api.writes == [(DEVICE_ID, {"light": 1})], "the heater still takes them"


async def test_light_sync_leaves_the_sensor_alone(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A linked light used to be mirrored to every device, "light off" included."""
    monkeypatch.setattr(light_sync, "LIGHT_SYNC_DEBOUNCE_SEC", 0)
    hass.states.async_set("light.cabin", "off")
    entry = _entry(
        {
            CONF_LINKED_LIGHTS: ["light.cabin"],
            CONF_LIGHT_SYNC_MODE: LIGHT_SYNC_BIDIRECTIONAL,
        }
    )
    entry, api = await _setup_account(hass, [SENSOR_ID, DEVICE_ID], entry)

    with caplog.at_level(logging.WARNING, logger="custom_components.harvia_sauna"):
        hass.states.async_set("light.cabin", "on")
        await hass.async_block_till_done()
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()

    assert api.writes == [(DEVICE_ID, {"light": 1})]
    assert "Failed to update panel light" not in caplog.text


async def test_ambilight_does_not_look_at_the_sensor(hass: HomeAssistant) -> None:
    """The sensor never has a session; it used to end the heater's each time."""
    heater = SimpleNamespace(
        _session_active=True, _cooldown_active=False, ambilight_enabled=True,
        current_temp=60.0, _ext_sensor_holding=False,
    )
    sensor = SimpleNamespace(_session_active=False, _cooldown_active=False)
    listeners: list = []
    coordinator = SimpleNamespace(
        data=SimpleNamespace(
            devices={"d": heater, "s": sensor}, controllers={"d": heater}
        ),
        async_add_listener=lambda cb: listeners.append(cb) or (lambda: None),
        _get_external_temp_c=lambda device: None,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={CONF_AMBI_ZONE1_LIGHTS: ["light.strip"], CONF_AMBI_ZONE1_CURVE: AMBI_CURVE_FULL},
    )
    async_mock_service(hass, "light", "turn_on")
    hass.states.async_set("light.strip", "on", {"hs_color": [30.0, 80.0]})
    ambilight = HarviaAmbilight(hass, coordinator, entry)
    await ambilight.async_setup()

    listeners[0]()
    await hass.async_block_till_done()
    ambilight.manual_override = True  # the user chose a colour
    for _ in range(4):  # the session goes on, update after update
        listeners[0]()
        await hass.async_block_till_done()
        assert ambilight._session_was_active, "the sensor ended the session"
        assert ambilight.manual_override, "taken for the start of a new session"
    ambilight.async_teardown()


# --- what 2.11.0b17 left in the registry -------------------------------------


async def test_the_entities_it_got_as_a_controller_are_removed(
    hass: HomeAssistant,
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)

    def _old(domain: str, device_id: str, key: str, **kwargs) -> str:
        return registry.async_get_or_create(
            domain, DOMAIN, f"{device_id}_{key}", config_entry=entry, **kwargs
        ).entity_id

    thermostat = _old("climate", SENSOR_ID, "thermostat")
    power = _old("switch", SENSOR_ID, "power")
    energy = _old("sensor", SENSOR_ID, "energy")
    # A sensor's key in a domain where it is not a sensor's entity
    wrong_domain = _old("switch", SENSOR_ID, "ready")
    temperature = _old(
        "sensor", SENSOR_ID, "current_temperature", suggested_object_id="cabin_now"
    )
    # On a controller these two start disabled, and Home Assistant keeps
    # that for a unique ID even across a removal. So a sensor has its own.
    humidity = _old(
        "sensor", SENSOR_ID, "humidity",
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )
    wifi = _old(
        "sensor", SENSOR_ID, "wifi_rssi",
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )
    ready = _old(
        "binary_sensor", SENSOR_ID, "ready",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    heater_power = _old(
        "switch", DEVICE_ID, "power", suggested_object_id="my_heater"
    )
    removed: list[str] = []

    @callback
    def _note(event) -> None:
        if event.data["action"] == "remove":
            removed.append(event.data["entity_id"])

    hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _note)

    await _setup_account(hass, [SENSOR_ID, DEVICE_ID], entry)

    stale = [thermostat, power, energy, wrong_domain, humidity, wifi]
    # Nothing else: Home Assistant gives a removed entity its old ID back
    # when it is created again, so a look at the registry would not notice
    assert sorted(removed) == sorted(stale)
    for gone in stale:
        assert registry.async_get(gone) is None, gone
    assert registry.async_get(temperature).entity_id == "sensor.cabin_now"
    assert _own(hass, entry, SENSOR_ID) == set(SAUNA_SENSOR_ENTITIES)
    for key in ("sauna_sensor_humidity", "sauna_sensor_wifi_rssi"):
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{SENSOR_ID}_{key}")
        assert registry.async_get(entity_id).disabled_by is None, key
    # What the user disabled stays disabled
    assert registry.async_get(ready).disabled_by is er.RegistryEntryDisabler.USER
    # The heater's entities are not touched
    assert registry.async_get(heater_power).entity_id == "switch.my_heater"


# --- reading it ---------------------------------------------------------------


async def test_a_sensor_that_has_not_measured_yet_is_added_all_the_same(
    hass: HomeAssistant,
) -> None:
    """#18, first diagnostics: the state was there, the latest data was 404."""
    api = SensorAccountApi([SENSOR_ID])
    api.sensor_has_measured = False
    entry, _ = await _setup_account(hass, [SENSOR_ID], api=api)
    assert entry.state is ConfigEntryState.LOADED
    coordinator = hass.data[DOMAIN][entry.entry_id]

    assert list(coordinator.data.devices) == [SENSOR_ID]
    assert coordinator.unreadable_devices == {}
    assert _own(hass, entry, SENSOR_ID) == set(SAUNA_SENSOR_ENTITIES)
    assert _state(hass, "sensor", "current_temperature").state == STATE_UNAVAILABLE
    assert SENSOR_ID not in coordinator.raw_payloads.get("last_telemetry", {})

    # It wakes up: no reload is needed, its entities are there already
    api.sensor_has_measured = True
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _poll(hass, coordinator)
        await _push(hass, coordinator)
    reload.assert_not_called()
    assert _state(hass, "sensor", "current_temperature").state == "45.2"


async def test_an_old_raw_frame_is_not_recorded_as_a_new_one(
    hass: HomeAssistant,
) -> None:
    entry, api = await _setup_account(hass, [SENSOR_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    recorded = coordinator.raw_payloads["last_telemetry"][SENSOR_ID]["captured_at"]
    api.sensor_has_measured = False
    await _poll(hass, coordinator)
    assert coordinator._poll_failures == 0
    assert (
        coordinator.raw_payloads["last_telemetry"][SENSOR_ID]["captured_at"] == recorded
    )


async def test_a_sensor_that_cannot_be_read_does_not_fail_the_heater(
    hass: HomeAssistant,
) -> None:
    """Nobody has seen what the cloud answers for a sleeping sensor."""
    entry, api = await _setup_account(hass, [DEVICE_ID, SENSOR_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await _push(hass, coordinator)
    sensor = coordinator.data.devices[SENSOR_ID]

    api.sensor_state_missing = True
    api.telemetry_overrides = {"temperature": 33}
    await _poll(hass, coordinator)

    assert coordinator._poll_failures == 0
    assert coordinator.last_update_success
    assert coordinator.data.devices[DEVICE_ID].current_temp == 33
    assert coordinator.data.devices[SENSOR_ID] is sensor
    assert sensor.battery_voltage == SENSOR_MEASUREMENT["batteryVoltage"]
    assert coordinator.unreadable_devices == {}


async def test_a_sensor_paired_later_is_added_by_a_reload(hass: HomeAssistant) -> None:
    entry, api = await _setup_account(hass, [DEVICE_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    api.device_ids = [DEVICE_ID, SENSOR_ID]
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _poll(hass, coordinator)
        await _poll(hass, coordinator)
    reload.assert_called_once_with(entry.entry_id)
    assert coordinator.data.devices[SENSOR_ID].is_sensor


async def test_a_controller_added_later_is_handled_as_before(
    hass: HomeAssistant,
) -> None:
    """Only a sensor is new here; a heater added later still needs a reload
    by hand, as it always did."""
    other = "0f1e2d3c-0000-4000-8000-000000000001"
    entry, api = await _setup_account(hass, [DEVICE_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    api.device_ids = [DEVICE_ID, other]
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _poll(hass, coordinator)
    reload.assert_not_called()
    assert list(coordinator.data.devices) == [DEVICE_ID, other]


async def test_the_setup_itself_does_not_reload(hass: HomeAssistant) -> None:
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        entry, _ = await _setup_account(hass, [SENSOR_ID, DEVICE_ID])
        await _poll(hass, hass.data[DOMAIN][entry.entry_id])
    reload.assert_not_called()


# --- the frames ---------------------------------------------------------------


def test_a_sensor_frame_keeps_battery_signal_and_target_reached() -> None:
    frame = _frame()
    assert frame["temperature"] == SENSOR_MEASUREMENT["temp"]
    assert frame["humidity"] == SENSOR_MEASUREMENT["hum"]
    assert frame["wifiRSSI"] == -80
    assert frame["batteryVoltage"] == SENSOR_MEASUREMENT["batteryVoltage"]
    assert frame["targetReached"] is False
    assert frame["timeToTarget"] == 20
    assert frame["targetTemp"] == 75


@pytest.mark.parametrize("frame_type", ["Fenix", None])
def test_a_fenix_frame_without_a_measurement_stays_one(frame_type) -> None:
    """Its "ESP" sub-feed carries rssi too; the websocket manager tells such a
    frame from a measurement by its having nothing but timestamp and type."""
    payload = {"timestamp": "1798369269800", "data": {"heapSize": 85200, "rssi": -61}}
    if frame_type:
        payload["type"] = frame_type
    assert set(_normalize_telemetry_payload(payload)) <= {"timestamp", "type"}


@pytest.mark.parametrize(
    ("field", "sent", "attribute", "expected"),
    [
        ("batteryVoltage", 9.85, "battery_voltage", 9.85),
        ("batteryVoltage", "9.85", "battery_voltage", None),
        ("batteryVoltage", float("nan"), "battery_voltage", None),
        ("targetReached", True, "target_reached", True),
        ("targetReached", 1, "target_reached", None),
        ("targetReached", None, "target_reached", None),
        ("timeToTarget", 0, "reported_time_to_target", 0.0),
        ("timeToTarget", -1, "reported_time_to_target", None),
        ("timeToTarget", True, "reported_time_to_target", None),
        ("timeToTarget", None, "reported_time_to_target", None),
    ],
)
def test_only_plain_values_are_taken(field, sent, attribute, expected) -> None:
    sensor = HarviaDeviceData(device_id=SENSOR_ID, device_type="SaunaSensor")
    _apply_telemetry_data(sensor, {field: sent})
    assert getattr(sensor, attribute) == expected


def test_a_controller_takes_none_of_it() -> None:
    fenix = HarviaDeviceData(device_id=DEVICE_ID, device_type="Fenix")
    _apply_telemetry_data(
        fenix, {"batteryVoltage": 9.85, "targetReached": True, "timeToTarget": 20}
    )
    assert fenix.battery_voltage is None
    assert fenix.target_reached is None
    assert fenix.reported_time_to_target is None


# --- diagnostics --------------------------------------------------------------


async def test_diagnostics_say_what_kind_of_device_it_is(hass: HomeAssistant) -> None:
    entry, _ = await _setup_account(hass, [SENSOR_ID, DEVICE_ID])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await _push(hass, coordinator)

    devices = (await async_get_config_entry_diagnostics(hass, entry))["devices"]
    sensor = devices[SENSOR_ID]
    assert sensor["device_type"] == "SaunaSensor"
    assert sensor["battery_voltage"] == SENSOR_MEASUREMENT["batteryVoltage"]
    assert sensor["target_reached"] is False
    assert sensor["reported_time_to_target"] == 20.0
    assert sensor["wifi_rssi"] == -80
    assert devices[DEVICE_ID]["device_type"] == "Fenix"
    assert "battery_voltage" not in devices[DEVICE_ID]
