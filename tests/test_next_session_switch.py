"""Turning the smart preheat plan off and on again with a switch."""
import datetime as dt

import pytest
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.harvia_sauna.const import DOMAIN

from .test_next_session_datetime import _entity, _prepare, _set
from .test_next_session_early_start import VIENNA, _starts, _tick
from .test_setup import DEVICE_ID


async def _switch(hass: HomeAssistant, action: str) -> str:
    entity_id = _entity(hass, "switch", "next_session")
    await hass.services.async_call(
        "switch", action, {"entity_id": entity_id}, blocking=True
    )
    return hass.states.get(entity_id).state


async def test_a_time_arms_directly_and_can_be_switched_off_and_on(
    hass: HomeAssistant,
) -> None:
    api, coordinator = await _prepare(hass)
    scheduler = coordinator.preheat
    ready_at = (dt_util.utcnow() + dt.timedelta(hours=12)).replace(microsecond=0)
    await _set(hass, ready_at)
    assert hass.states.get(_entity(hass, "switch", "next_session")).state == "on"

    await scheduler.async_set_schedule(ready_at, 90, DEVICE_ID)  # as ready_at does
    assert await _switch(hass, "turn_off") == "off"
    assert await _switch(hass, "turn_off") == "off"
    assert scheduler.ready_at is None and scheduler.planned_start is None
    assert scheduler._unsub_interval is None and scheduler._unsub_start is None
    assert await scheduler._store.async_load() is None, "a restart must not arm it"
    field = hass.states.get(_entity(hass, "datetime", "next_session"))
    assert dt_util.parse_datetime(field.state) == ready_at, "the time stays"

    assert await _switch(hass, "turn_on") == "on"
    assert await _switch(hass, "turn_on") == "on"
    assert scheduler.ready_at == ready_at
    assert scheduler._schedule["target_temp"] == 90
    assert api.writes == []
    scheduler.async_teardown()


@pytest.mark.parametrize("shown", ["nothing", "passed", "cancelled"])
async def test_no_usable_time_is_refused(hass: HomeAssistant, shown: str) -> None:
    api, coordinator = await _prepare(hass)
    if shown == "passed":
        await _set(hass, dt_util.utcnow() - dt.timedelta(hours=1))
    elif shown == "cancelled":
        await _set(hass, dt_util.utcnow() + dt.timedelta(hours=12))
        await _switch(hass, "turn_off")
        await hass.services.async_call(DOMAIN, "cancel_preheat", {}, blocking=True)
        field = hass.states.get(_entity(hass, "datetime", "next_session"))
        assert field.state == STATE_UNKNOWN
    with pytest.raises(HomeAssistantError):
        await _switch(hass, "turn_on")
    assert coordinator.preheat.ready_at is None
    assert api.writes == []


async def test_exactly_midnight_can_be_planned_with_the_switch(
    hass: HomeAssistant, freezer
) -> None:
    """The field only shows 00:00 (issue #26). The switch plans it, at once."""
    await hass.config.async_set_time_zone(VIENNA)
    freezer.move_to("2026-12-20T22:30:00+00:00")
    api, coordinator = await _prepare(hass)
    midnight = dt.datetime(2026, 12, 20, 23, tzinfo=dt.UTC)  # 21 Dec 00:00 local
    await _set(hass, midnight)
    assert hass.states.get(_entity(hass, "switch", "next_session")).state == "off"
    await _tick(hass, freezer, 2)
    assert api.writes == []

    assert await _switch(hass, "turn_on") == "on"
    assert coordinator.preheat.ready_at == midnight
    await _tick(hass, freezer, 2)
    assert len(_starts(api)) == 1, "no waiting time after the switch"
    coordinator.preheat.async_teardown()


async def test_switching_off_inside_the_waiting_time_prevents_the_start(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to("2026-12-20T17:50:00+00:00")
    api, coordinator = await _prepare(hass)
    await _set(hass, dt.datetime(2026, 12, 20, 18, tzinfo=dt.UTC))
    await _tick(hass, freezer, 10)
    assert await _switch(hass, "turn_off") == "off"
    await _tick(hass, freezer, 5 * 60)
    assert api.writes == []
    assert coordinator.preheat.ready_at is None
