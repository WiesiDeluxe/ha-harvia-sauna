"""A heater switched off right after a planned start stays off.

A minute after a start the scheduler checks that the heater runs, and starts
it again if not. Up to 2.11.0b13 a heater that somebody had switched off
within that minute looked like a failed start and was switched on again.
"""
import datetime as dt
import json

import pytest
from homeassistant.core import HomeAssistant

from custom_components.harvia_sauna.const import (
    EVENT_PREHEAT_FAILED,
    EVENT_PREHEAT_STARTED,
    PREHEAT_START_MAX_RETRIES,
)

from .test_next_session_datetime import _entity, _prepare, _set
from .test_next_session_early_start import _starts, _tick
from .test_setup import DEVICE_ID


async def _started(hass: HomeAssistant, freezer):
    freezer.move_to("2026-12-20T17:50:00+00:00")
    api, coordinator = await _prepare(hass)
    await _set(hass, dt.datetime(2026, 12, 20, 18, tzinfo=dt.UTC))
    await _tick(hass, freezer, 61)
    assert len(_starts(api)) == 1
    return api, coordinator


async def _report(hass: HomeAssistant, api, coordinator, active: int) -> None:
    api.state_overrides["active"] = active
    await coordinator.async_refresh()
    await hass.async_block_till_done()


async def _push(hass: HomeAssistant, coordinator, active: int | None) -> None:
    state = {"deviceId": DEVICE_ID}
    if active is not None:
        state["active"] = active
    reported = json.dumps(state)
    await coordinator._async_handle_ws_update({"onStateUpdated": {"reported": reported}})
    await hass.async_block_till_done()


async def _switch(hass: HomeAssistant, how: str, to: str) -> None:
    if how == "power switch":
        power = _entity(hass, "switch", "power")
        call = ("switch", f"turn_{to}", {"entity_id": power})
    else:
        thermostat = hass.states.async_all("climate")[0].entity_id
        mode = {"on": "heat", "off": "off"}[to]
        call = ("climate", "set_hvac_mode", {"entity_id": thermostat, "hvac_mode": mode})
    await hass.services.async_call(*call, blocking=True)


async def _checks(hass: HomeAssistant, freezer) -> None:
    for _ in range(PREHEAT_START_MAX_RETRIES + 1):
        await _tick(hass, freezer, 61)


def _failures(hass: HomeAssistant) -> list:
    failed = []
    hass.bus.async_listen(EVENT_PREHEAT_FAILED, failed.append)
    hass.services.async_register("persistent_notification", "create", lambda _: None)
    return failed


@pytest.mark.parametrize("how", ["power switch", "thermostat", "app or panel"])
async def test_switched_off_before_the_check_is_not_started_again(
    hass: HomeAssistant, freezer, how: str
) -> None:
    api, coordinator = await _started(hass, freezer)
    await _report(hass, api, coordinator, 1)
    await _tick(hass, freezer, 20)
    if how != "app or panel":
        await _switch(hass, how, "off")
    await _report(hass, api, coordinator, 0)
    await _checks(hass, freezer)
    assert len(_starts(api)) == 1
    assert coordinator.preheat.ready_at is None


async def test_switched_off_before_the_heater_was_seen_running(
    hass: HomeAssistant, freezer
) -> None:
    """The message that it came on can get lost; the command here is enough."""
    api, coordinator = await _started(hass, freezer)
    await _switch(hass, "power switch", "off")
    await _checks(hass, freezer)
    assert len(_starts(api)) == 1
    assert coordinator.preheat.ready_at is None


async def test_a_heater_that_never_came_on_is_still_retried(
    hass: HomeAssistant, freezer
) -> None:
    failed = _failures(hass)
    api, coordinator = await _started(hass, freezer)
    await _report(hass, api, coordinator, 0)
    await _checks(hass, freezer)
    assert len(_starts(api)) == PREHEAT_START_MAX_RETRIES
    assert len(failed) == 1


async def test_switching_off_does_not_touch_a_later_plan(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to("2026-12-20T17:50:00+00:00")
    _, coordinator = await _prepare(hass)
    tomorrow = dt.datetime(2026, 12, 21, 18, tzinfo=dt.UTC)
    await _set(hass, tomorrow)
    await _switch(hass, "power switch", "off")
    await _tick(hass, freezer, 61)
    assert coordinator.preheat.ready_at == tomorrow
    coordinator.preheat.async_teardown()


async def test_a_push_that_it_came_on_counts(hass: HomeAssistant, freezer) -> None:
    api, coordinator = await _started(hass, freezer)
    await _push(hass, coordinator, 1)
    await _push(hass, coordinator, 0)
    await _checks(hass, freezer)
    assert len(_starts(api)) == 1
    assert coordinator.preheat.ready_at is None


@pytest.mark.parametrize("how", ["power switch", "thermostat"])
async def test_an_unconfirmed_on_from_here_is_not_the_heater_coming_on(
    hass: HomeAssistant, freezer, how: str
) -> None:
    """Both show "on" right after their command, before the cloud reports it."""
    failed = _failures(hass)
    api, coordinator = await _started(hass, freezer)
    await _switch(hass, how, "on")
    coordinator.async_update_listeners()  # any telemetry frame does this
    await _push(hass, coordinator, None)  # a state that says nothing about it
    await _push(hass, coordinator, 0)
    api.writes.clear()
    await _checks(hass, freezer)
    assert len(_starts(api)) == PREHEAT_START_MAX_RETRIES - 1
    assert len(failed) == 1


async def test_the_next_plan_is_retried_again(hass: HomeAssistant, freezer) -> None:
    failed = _failures(hass)
    api, _ = await _started(hass, freezer)
    await _switch(hass, "power switch", "off")
    await _checks(hass, freezer)
    assert failed == []

    api.writes.clear()
    await _set(hass, dt.datetime(2026, 12, 20, 18, 30, tzinfo=dt.UTC))
    await _tick(hass, freezer, 61)
    await _checks(hass, freezer)
    assert len(_starts(api)) == PREHEAT_START_MAX_RETRIES
    assert len(failed) == 1


async def test_switching_off_another_heater_does_not_count(
    hass: HomeAssistant, freezer
) -> None:
    failed = _failures(hass)
    api, coordinator = await _started(hass, freezer)
    await coordinator.async_request_state_change("another-heater", {"active": 0})
    await _checks(hass, freezer)
    assert len(_starts(api)) == PREHEAT_START_MAX_RETRIES
    assert len(failed) == 1


async def test_a_heater_running_at_the_check_is_still_announced(
    hass: HomeAssistant, freezer
) -> None:
    """The report that it came on must not end the plan before the check."""
    started = []
    hass.bus.async_listen(EVENT_PREHEAT_STARTED, started.append)
    api, coordinator = await _started(hass, freezer)
    await _report(hass, api, coordinator, 1)
    await _checks(hass, freezer)
    assert len(started) == 1
    assert len(_starts(api)) == 1
    assert coordinator.preheat.ready_at is None


async def test_another_command_is_not_a_switch_off(hass: HomeAssistant, freezer) -> None:
    """Switching the light during that minute says nothing about the heater."""
    failed = _failures(hass)
    api, coordinator = await _started(hass, freezer)
    await coordinator.async_request_state_change(DEVICE_ID, {"light": 1})
    await _report(hass, api, coordinator, 0)
    await _checks(hass, freezer)
    assert len(_starts(api)) == PREHEAT_START_MAX_RETRIES
    assert len(failed) == 1
