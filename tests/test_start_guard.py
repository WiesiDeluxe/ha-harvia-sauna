"""A start is refused while the controller reports an unsafe state (issue #22).

Measured on a Fenix: door open, remote use not activated on the panel, power
switch turned on in Home Assistant - the heater ran at about 10.4 kW. The
Harvia cloud does not check, so the integration has to. Every way to start
goes through coordinator.async_request_state_change, where the check sits.
"""
import datetime as dt
import logging
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.harvia_sauna.const import (
    API_PROVIDER_HARVIAIO,
    API_PROVIDER_MYHARVIA,
    CONF_START_GUARD,
    DEFAULT_START_GUARD,
    DOMAIN,
    EVENT_PREHEAT_FAILED,
    PREHEAT_START_MAX_RETRIES,
    START_VERIFY_DELAY_SEC,
)
from custom_components.harvia_sauna.coordinator import _is_start

from .test_setup import DEVICE_ID, _setup

# Real Xenio readings (discussion #21, issue #6)
XENIO_OK = 4108  # idle, bit 3 set, door closed
XENIO_REMOTE_OFF = 0x80004  # remote not enabled at the panel
XENIO_DOOR_OPEN = 399374  # door open, bit 3 still set (own CX110)


async def _prepare(
    hass: HomeAssistant, provider: str, state: dict[str, Any]
) -> tuple[Any, Any, Any]:
    """Set up, then let the controller report the given state."""
    entry, api = await _setup(hass, provider)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    api.state_overrides = dict(state)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    api.writes.clear()
    return entry, api, coordinator


def _entity(hass: HomeAssistant, domain: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{DEVICE_ID}_{key}"
    )
    assert entity_id is not None
    return entity_id


async def _switch_on(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": _entity(hass, "switch", "power")},
        blocking=True,
    )


async def _climate_heat(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        "climate", "set_hvac_mode",
        {"entity_id": _entity(hass, "climate", "thermostat"), "hvac_mode": "heat"},
        blocking=True,
    )


async def _set_session_start(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        DOMAIN, "set_session",
        {"device_id": DEVICE_ID, "target_temp": 80, "active": True},
        blocking=True,
    )


STARTS = [_switch_on, _climate_heat, _set_session_start]
START_IDS = ["switch", "thermostat", "set_session"]

# (controller, reported state, part of the expected reason)
BLOCKED = [
    (API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_REMOTE_OFF}, "remote control is not enabled"),
    (API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_DOOR_OPEN}, "door is open"),
    (API_PROVIDER_HARVIAIO, {"remoteAllowed": 0}, "does not allow a remote start"),
    (API_PROVIDER_HARVIAIO, {"remoteAllowed": 0, "doorOpen": True}, "does not allow a remote start"),
    (API_PROVIDER_HARVIAIO, {"remoteAllowed": 1, "doorOpen": True}, "door is open"),
]
BLOCKED_IDS = [
    "xenio remote off", "xenio door open", "fenix remote off",
    "fenix remote off and door open", "fenix door open",
]

# States in which nothing speaks against a start
ALLOWED = [
    (API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_OK}),
    (API_PROVIDER_HARVIAIO, {"remoteAllowed": 1, "doorOpen": False}),
    (API_PROVIDER_HARVIAIO, {"remoteAllowed": 1}),
    # Reports nothing at all: must not be locked out for good
    (API_PROVIDER_HARVIAIO, {}),
]
ALLOWED_IDS = ["xenio ok", "fenix ok", "fenix no door field", "fenix reports nothing"]


def test_default_is_on() -> None:
    assert DEFAULT_START_GUARD is True


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"active": 1}, True),
        ({"active": True}, True),
        ({"active": "1"}, True),
        ({"active": 1, "targetTemp": 80}, True),
        ({"active": 0}, False),
        ({"active": False}, False),
        ({"targetTemp": 80}, False),
        ({"light": 1}, False),
        ({}, False),
        ({"active": None}, False),
        ({"active": "x"}, False),
    ],
)
def test_what_counts_as_a_start(payload: dict[str, Any], expected: bool) -> None:
    assert _is_start(payload) is expected


@pytest.mark.parametrize(("provider", "state", "reason"), BLOCKED, ids=BLOCKED_IDS)
@pytest.mark.parametrize("start", STARTS, ids=START_IDS)
async def test_start_is_refused(
    hass: HomeAssistant, provider: str, state: dict[str, Any], reason: str, start
) -> None:
    """Every way to start is refused, names the reason and writes nothing."""
    _, api, coordinator = await _prepare(hass, provider, state)
    with pytest.raises(ServiceValidationError, match=reason):
        await start(hass)
    await hass.async_block_till_done()
    assert api.writes == []
    assert coordinator.data.devices[DEVICE_ID].active is False
    assert hass.states.get(_entity(hass, "switch", "power")).state == "off"
    assert hass.states.get(_entity(hass, "climate", "thermostat")).state == "off"
    assert coordinator._start_verify_unsub is None


@pytest.mark.parametrize(("provider", "state"), ALLOWED, ids=ALLOWED_IDS)
@pytest.mark.parametrize("start", STARTS, ids=START_IDS)
async def test_start_is_sent(
    hass: HomeAssistant, provider: str, state: dict[str, Any], start
) -> None:
    """Nothing reported against it: the start goes out as before."""
    _, api, coordinator = await _prepare(hass, provider, state)
    await start(hass)
    await hass.async_block_till_done()
    assert len(api.writes) == 1
    assert api.writes[0][1]["active"] == 1
    assert coordinator.start_blocked_reason(DEVICE_ID) is None


async def test_xenio_without_status_is_not_blocked(hass: HomeAssistant) -> None:
    """No statusCodes read yet: unknown, so the start goes out."""
    _, api, coordinator = await _prepare(hass, API_PROVIDER_MYHARVIA, {})
    device = coordinator.data.devices[DEVICE_ID]
    device.status_codes = None
    device.door_open = None
    assert coordinator.start_blocked_reason(DEVICE_ID) is None
    with patch.object(coordinator, "async_refresh") as refresh:
        await coordinator.async_request_state_change(DEVICE_ID, {"active": 1})
    refresh.assert_not_called()
    assert api.writes == [(DEVICE_ID, {"active": 1})]


@pytest.mark.parametrize(("provider", "state", "reason"), BLOCKED, ids=BLOCKED_IDS)
async def test_switching_off_and_other_commands_always_pass(
    hass: HomeAssistant, provider: str, state: dict[str, Any], reason: str
) -> None:
    """Only a start is refused. Off, light and target still work."""
    _, api, coordinator = await _prepare(hass, provider, state)
    await coordinator.async_request_state_change(DEVICE_ID, {"active": 0})
    await coordinator.async_request_state_change(DEVICE_ID, {"light": 1})
    await coordinator.async_request_state_change(DEVICE_ID, {"targetTemp": 70})
    assert [w[1] for w in api.writes] == [
        {"active": 0}, {"light": 1}, {"targetTemp": 70},
    ]
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": _entity(hass, "switch", "power")},
        blocking=True,
    )
    assert api.writes[-1][1] == {"active": 0}


@pytest.mark.parametrize(("provider", "state", "reason"), BLOCKED, ids=BLOCKED_IDS)
async def test_running_heater_is_left_alone(
    hass: HomeAssistant, provider: str, state: dict[str, Any], reason: str
) -> None:
    """A heater that already runs accepts "on" again, e.g. door opened mid-session."""
    _, api, coordinator = await _prepare(hass, provider, {**state, "active": 1})
    assert coordinator.data.devices[DEVICE_ID].active
    with patch.object(coordinator, "async_refresh") as refresh:
        await _switch_on(hass)
    refresh.assert_not_called()  # no start, so nothing to check or read
    assert api.writes == [(DEVICE_ID, {"active": 1})]


@pytest.mark.parametrize(("provider", "state", "reason"), BLOCKED, ids=BLOCKED_IDS)
@pytest.mark.parametrize("start", STARTS, ids=START_IDS)
async def test_option_off_restores_the_old_behaviour(
    hass: HomeAssistant, provider: str, state: dict[str, Any], reason: str, start
) -> None:
    entry, api, coordinator = await _prepare(hass, provider, state)
    # The options listener reloads the entry
    with patch("custom_components.harvia_sauna.create_api_client", return_value=api):
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_START_GUARD: False}
        )
        await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][entry.entry_id]
    api.writes.clear()
    await start(hass)
    await hass.async_block_till_done()
    assert len(api.writes) == 1
    assert api.writes[0][1]["active"] == 1
    # The reason is still reported, it is just not enforced
    assert reason in coordinator.start_blocked_reason(DEVICE_ID)


async def test_set_session_without_start_is_not_affected(hass: HomeAssistant) -> None:
    """set_session that only changes the target is no start."""
    _, api, _ = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_REMOTE_OFF}
    )
    await hass.services.async_call(
        DOMAIN, "set_session", {"device_id": DEVICE_ID, "target_temp": 80},
        blocking=True,
    )
    assert api.writes == [(DEVICE_ID, {"targetTemp": 80})]


async def test_refused_set_session_changes_nothing(hass: HomeAssistant) -> None:
    """The target in the same call is not written either."""
    _, api, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_REMOTE_OFF}
    )
    before = coordinator.data.devices[DEVICE_ID].target_temp
    with pytest.raises(HomeAssistantError, match="Nothing was changed"):
        await _set_session_start(hass)
    assert api.writes == []
    assert coordinator.data.devices[DEVICE_ID].target_temp == before


async def test_refusal_over_rest_is_a_400_and_no_error_in_the_log(
    hass: HomeAssistant, hass_client, caplog: pytest.LogCaptureFixture
) -> None:
    """A state the user fixes at the panel is no server error (issue #22).

    The refusal used to answer a REST call with HTTP 500 and an ERROR line
    from homeassistant.components.api.
    """
    await _prepare(hass, API_PROVIDER_HARVIAIO, {"remoteAllowed": 0})
    assert await async_setup_component(hass, "api", {})
    client = await hass_client()
    caplog.clear()
    response = await client.post(
        "/api/services/switch/turn_on",
        json={"entity_id": _entity(hass, "switch", "power")},
    )
    assert response.status == 400
    body = await response.json()
    assert "The sauna was not started" in body["message"]
    assert "does not allow a remote start" in body["message"]
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_fenix_default_remote_value_is_not_a_report(hass: HomeAssistant) -> None:
    """remote_allowed defaults to False; only a reported 0 blocks."""
    _, api, coordinator = await _prepare(hass, API_PROVIDER_HARVIAIO, {})
    device = coordinator.data.devices[DEVICE_ID]
    assert device.remote_allowed is False
    assert device._remote_allowed_seen is False
    assert coordinator.start_blocked_reason(DEVICE_ID) is None

    api.state_overrides = {"remoteAllowed": 0}
    await coordinator.async_refresh()
    assert device._remote_allowed_seen is True
    assert "does not allow" in coordinator.start_blocked_reason(DEVICE_ID)

    api.state_overrides = {"remoteAllowed": 1}
    await coordinator.async_refresh()
    assert coordinator.start_blocked_reason(DEVICE_ID) is None


async def test_fenix_ignores_xenio_status_bits(hass: HomeAssistant) -> None:
    """A Fenix is judged by remoteAllowed, never by a statusCodes value."""
    _, _, coordinator = await _prepare(
        hass, API_PROVIDER_HARVIAIO,
        {"remoteAllowed": 1, "statusCodes": XENIO_REMOTE_OFF},
    )
    assert coordinator.start_blocked_reason(DEVICE_ID) is None


async def test_unknown_device_is_not_blocked(hass: HomeAssistant) -> None:
    _, _, coordinator = await _prepare(hass, API_PROVIDER_MYHARVIA, {})
    assert coordinator.start_blocked_reason("no-such-device") is None


async def test_preheat_start_is_refused_without_raising(hass: HomeAssistant) -> None:
    """The preheat start runs into the check and goes on to its retry."""
    _, api, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_REMOTE_OFF}
    )
    scheduler = coordinator.preheat
    scheduler._schedule = {
        "device_id": DEVICE_ID,
        "target_temp": 80,
        "ready_at": dt_util.utcnow() + dt.timedelta(minutes=5),
    }
    await scheduler._async_attempt_start()
    assert api.writes == []
    assert scheduler._unsub_start is not None, "the verification must be armed"
    scheduler.async_teardown()

    # Remote enabled at the panel meanwhile: the next attempt goes out
    api.state_overrides = {"statusCodes": 0x0C}
    await coordinator.async_refresh()
    scheduler._schedule = {
        "device_id": DEVICE_ID,
        "target_temp": 80,
        "ready_at": dt_util.utcnow() + dt.timedelta(minutes=5),
    }
    await scheduler._async_attempt_start()
    assert api.writes == [(DEVICE_ID, {"active": 1, "targetTemp": 80})]
    scheduler.async_teardown()


async def test_state_is_read_again_after_a_start(hass: HomeAssistant) -> None:
    """A heater that did not come on is shown off after the verify delay."""
    _, api, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_OK}
    )
    await _switch_on(hass)
    switch_id = _entity(hass, "switch", "power")
    assert hass.states.get(switch_id).state == "on"  # optimistic
    assert coordinator._start_verify_unsub is not None

    reads = 0
    real = api.async_get_device_state

    async def counting(device_id: str) -> dict:
        nonlocal reads
        reads += 1
        return await real(device_id)

    with patch.object(api, "async_get_device_state", counting):
        async_fire_time_changed(
            hass, dt_util.utcnow() + dt.timedelta(seconds=START_VERIFY_DELAY_SEC - 5)
        )
        await hass.async_block_till_done()
        assert reads == 0, "not before the delay"

        async_fire_time_changed(
            hass, dt_util.utcnow() + dt.timedelta(seconds=START_VERIFY_DELAY_SEC + 15)
        )
        await hass.async_block_till_done()
    assert reads == 1
    assert coordinator._start_verify_unsub is None
    # The fake cloud still reports active 0: the heater never came on
    assert hass.states.get(switch_id).state == "off"


async def test_switching_off_does_not_schedule_a_read(hass: HomeAssistant) -> None:
    _, _, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_OK}
    )
    await coordinator.async_request_state_change(DEVICE_ID, {"active": 0})
    await coordinator.async_request_state_change(DEVICE_ID, {"light": 1})
    assert coordinator._start_verify_unsub is None


async def test_second_start_replaces_the_pending_read(hass: HomeAssistant) -> None:
    _, _, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_OK}
    )
    await coordinator.async_request_state_change(DEVICE_ID, {"active": 1})
    first = coordinator._start_verify_unsub
    await coordinator.async_request_state_change(DEVICE_ID, {"active": 1})
    assert coordinator._start_verify_unsub is not None
    assert coordinator._start_verify_unsub is not first


async def test_unload_cancels_the_pending_read(hass: HomeAssistant) -> None:
    entry, _, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_OK}
    )
    await coordinator.async_request_state_change(DEVICE_ID, {"active": 1})
    assert coordinator._start_verify_unsub is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert coordinator._start_verify_unsub is None


async def test_option_is_offered_and_kept(hass: HomeAssistant) -> None:
    """The options dialog shows the switch, on by default, and stores a change."""
    entry, _, _ = await _prepare(hass, API_PROVIDER_MYHARVIA, {})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    keys = {str(k): k for k in result["data_schema"].schema}
    assert CONF_START_GUARD in keys
    assert keys[CONF_START_GUARD].default() is True

    api = hass.data[DOMAIN][entry.entry_id].api
    with patch("custom_components.harvia_sauna.create_api_client", return_value=api):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={CONF_START_GUARD: False}
        )
        await hass.async_block_till_done()
    assert entry.options[CONF_START_GUARD] is False

    result = await hass.config_entries.options.async_init(entry.entry_id)
    keys = {str(k): k for k in result["data_schema"].schema}
    assert keys[CONF_START_GUARD].default() is False
    hass.config_entries.options.async_abort(result["flow_id"])


# Real Xenio readings and the verdict for a start in that state
# (issue #6, discussion #21). 528388 is the class of unit that never
# showed bit 3; it is refused, and the option is the way out.
@pytest.mark.parametrize(
    ("status", "blocked"),
    [
        (12, None),
        (4108, None),
        (0x2010C, None),
        (137480, None),
        (203052, None),
        (333864, None),  # after a stop: bits 16 and 18 linger
        (393230, "door is open"),
        (399374, "door is open"),
        (0x80004, "remote control is not enabled"),
        (528388, "remote control is not enabled"),
    ],
)
async def test_verdict_for_real_xenio_readings(
    hass: HomeAssistant, status: int, blocked: str | None
) -> None:
    _, _, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": status}
    )
    reason = coordinator.start_blocked_reason(DEVICE_ID)
    if blocked is None:
        assert reason is None
    else:
        assert blocked in reason


async def test_state_is_read_once_more_before_refusing(hass: HomeAssistant) -> None:
    """A lost push must not block: the door was closed a moment ago."""
    _, api, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_DOOR_OPEN}
    )
    assert coordinator.start_blocked_reason(DEVICE_ID) is not None
    api.state_overrides = {"statusCodes": XENIO_OK}  # not pushed, not polled yet
    await _switch_on(hass)
    assert api.writes == [(DEVICE_ID, {"active": 1})]


async def test_no_extra_read_when_nothing_speaks_against_a_start(
    hass: HomeAssistant,
) -> None:
    _, api, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_OK}
    )
    with patch.object(coordinator, "async_refresh") as refresh:
        await _switch_on(hass)
    refresh.assert_not_called()
    assert api.writes == [(DEVICE_ID, {"active": 1})]


async def test_heater_found_running_on_the_extra_read_is_left_alone(
    hass: HomeAssistant,
) -> None:
    """Started at the panel meanwhile: "on" is no start any more."""
    _, api, _ = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_DOOR_OPEN}
    )
    api.state_overrides = {"statusCodes": XENIO_DOOR_OPEN, "active": 1}
    await _switch_on(hass)
    assert api.writes == [(DEVICE_ID, {"active": 1})]


async def test_started_heater_stays_on_after_the_read(hass: HomeAssistant) -> None:
    _, api, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_OK}
    )
    await _switch_on(hass)
    api.state_overrides = {"statusCodes": 0x2010C, "active": 1}
    async_fire_time_changed(
        hass, dt_util.utcnow() + dt.timedelta(seconds=START_VERIFY_DELAY_SEC + 15)
    )
    await hass.async_block_till_done()
    assert coordinator._start_verify_unsub is None
    assert hass.states.get(_entity(hass, "switch", "power")).state == "on"


async def test_failed_write_schedules_no_read(hass: HomeAssistant) -> None:
    _, api, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_OK}
    )
    with (
        patch.object(
            api, "async_request_state_change", side_effect=RuntimeError("boom")
        ),
        pytest.raises(RuntimeError),
    ):
        await coordinator.async_request_state_change(DEVICE_ID, {"active": 1})
    assert coordinator._start_verify_unsub is None



async def _verify_fires(scheduler) -> None:
    """Stand in for the verification timer firing."""
    scheduler._unsub_start()  # the real timer is spent when it fires
    await scheduler._handle_verify(dt_util.utcnow())


async def test_preheat_gives_up_after_three_refusals(hass: HomeAssistant) -> None:
    """All attempts refused: the failure event fires, nothing was sent."""
    _, api, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_REMOTE_OFF}
    )
    events = []
    hass.bus.async_listen(EVENT_PREHEAT_FAILED, events.append)
    notes = async_mock_service(hass, "persistent_notification", "create")
    scheduler = coordinator.preheat
    scheduler._schedule = {
        "device_id": DEVICE_ID,
        "target_temp": 80,
        "ready_at": dt_util.utcnow() + dt.timedelta(minutes=5),
    }
    await scheduler._async_attempt_start()
    for _ in range(PREHEAT_START_MAX_RETRIES):
        await _verify_fires(scheduler)
    await hass.async_block_till_done()
    assert api.writes == []
    assert len(events) == 1
    assert len(notes) == 1
    scheduler.async_teardown()


async def test_preheat_starts_once_the_refusal_clears(hass: HomeAssistant) -> None:
    """Remote enabled between two attempts: the second one goes out."""
    _, api, coordinator = await _prepare(
        hass, API_PROVIDER_MYHARVIA, {"statusCodes": XENIO_REMOTE_OFF}
    )
    scheduler = coordinator.preheat
    scheduler._schedule = {
        "device_id": DEVICE_ID,
        "target_temp": 80,
        "ready_at": dt_util.utcnow() + dt.timedelta(minutes=5),
    }
    await scheduler._async_attempt_start()
    assert api.writes == []
    api.state_overrides = {"statusCodes": 0x0C}  # no push, no poll
    await _verify_fires(scheduler)
    assert api.writes == [(DEVICE_ID, {"active": 1, "targetTemp": 80})]
    scheduler.async_teardown()
