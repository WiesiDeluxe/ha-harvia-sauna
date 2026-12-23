"""A heater switched off right after a planned start stays off.

A minute after a start the scheduler checks that the heater runs, and starts
it again if not. Up to 2.11.0b13 a heater that somebody had switched off
within that minute looked like a failed start and was switched on again.
"""
import datetime as dt

import pytest
from homeassistant.core import HomeAssistant

from custom_components.harvia_sauna.const import (
    EVENT_PREHEAT_FAILED,
    PREHEAT_START_MAX_RETRIES,
)

from .test_next_session_datetime import _entity, _prepare, _set
from .test_next_session_early_start import _starts, _tick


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


async def _switch_off(hass: HomeAssistant, how: str) -> None:
    if how == "power switch":
        call = ("switch", "turn_off", {"entity_id": _entity(hass, "switch", "power")})
    else:
        thermostat = hass.states.async_all("climate")[0].entity_id
        call = ("climate", "set_hvac_mode",
                {"entity_id": thermostat, "hvac_mode": "off"})
    await hass.services.async_call(*call, blocking=True)


@pytest.mark.parametrize("how", ["power switch", "thermostat", "app or panel"])
async def test_switched_off_before_the_check_is_not_started_again(
    hass: HomeAssistant, freezer, how: str
) -> None:
    api, coordinator = await _started(hass, freezer)
    await _report(hass, api, coordinator, 1)
    await _tick(hass, freezer, 20)
    if how != "app or panel":
        await _switch_off(hass, how)
    await _report(hass, api, coordinator, 0)
    for _ in range(PREHEAT_START_MAX_RETRIES + 1):
        await _tick(hass, freezer, 61)
    assert len(_starts(api)) == 1
    assert coordinator.preheat.ready_at is None


async def test_switched_off_before_the_heater_was_seen_running(
    hass: HomeAssistant, freezer
) -> None:
    """The message that it came on can get lost; the command here is enough."""
    api, coordinator = await _started(hass, freezer)
    await _switch_off(hass, "power switch")
    for _ in range(PREHEAT_START_MAX_RETRIES + 1):
        await _tick(hass, freezer, 61)
    assert len(_starts(api)) == 1
    assert coordinator.preheat.ready_at is None


async def test_a_heater_that_never_came_on_is_still_retried(
    hass: HomeAssistant, freezer
) -> None:
    failed = []
    hass.bus.async_listen(EVENT_PREHEAT_FAILED, failed.append)
    hass.services.async_register("persistent_notification", "create", lambda _: None)
    api, coordinator = await _started(hass, freezer)
    await _report(hass, api, coordinator, 0)
    for _ in range(PREHEAT_START_MAX_RETRIES + 1):
        await _tick(hass, freezer, 61)
    assert len(_starts(api)) == PREHEAT_START_MAX_RETRIES
    assert len(failed) == 1


async def test_switching_off_does_not_touch_a_later_plan(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to("2026-12-20T17:50:00+00:00")
    _, coordinator = await _prepare(hass)
    tomorrow = dt.datetime(2026, 12, 21, 18, tzinfo=dt.UTC)
    await _set(hass, tomorrow)
    await _switch_off(hass, "power switch")
    await _tick(hass, freezer, 61)
    assert coordinator.preheat.ready_at == tomorrow
    coordinator.preheat.async_teardown()
