"""Planning a session from the "Next session" field and the actions.

Home Assistant's datetime row sends one set_value per field. With nothing
planned, picking today's date sends today 00:00. Up to 2.11.0b12 that was
dropped as a time in the past, the state stayed unknown, and the row then
could not send the time of day at all (RangeError in the browser).
"""
import datetime as dt

import pytest
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.harvia_sauna.const import API_PROVIDER_MYHARVIA, DOMAIN
from custom_components.harvia_sauna.coordinator import encode_timed_start

from .test_setup import DEVICE_ID, _setup


async def _prepare(hass: HomeAssistant):
    entry, api = await _setup(hass, API_PROVIDER_MYHARVIA)
    api.writes.clear()
    return api, hass.data[DOMAIN][entry.entry_id]


def _entity(hass: HomeAssistant, domain: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{DEVICE_ID}_{key}"
    )
    assert entity_id is not None
    return entity_id


async def _set(hass: HomeAssistant, value: dt.datetime) -> str:
    entity_id = _entity(hass, "datetime", "next_session")
    await hass.services.async_call(
        "datetime",
        "set_value",
        {"entity_id": entity_id, "datetime": value.isoformat()},
        blocking=True,
    )
    return hass.states.get(entity_id).state


async def test_today_can_be_entered_date_first(hass: HomeAssistant, freezer) -> None:
    freezer.move_to("2026-12-20T11:00:00+00:00")
    api, coordinator = await _prepare(hass)
    midnight = dt.datetime(2026, 12, 20, tzinfo=dt.UTC)

    state = await _set(hass, midnight)  # the date field
    assert dt_util.parse_datetime(state) == midnight, "the row needs a value to edit"
    assert coordinator.preheat.ready_at is None, "a past time plans nothing"
    assert coordinator.preheat.planned_start is None

    ready_at = midnight.replace(hour=20, minute=30)
    await _set(hass, ready_at)  # the time field
    assert coordinator.preheat.ready_at == ready_at
    assert api.writes == []
    coordinator.preheat.async_teardown()


async def test_the_planned_start_shows_the_target_of_the_plan(
    hass: HomeAssistant,
) -> None:
    """It is fixed when the plan is made, so the thermostat can differ."""
    _, coordinator = await _prepare(hass)
    device = coordinator.data.devices[DEVICE_ID]

    def shown() -> float | None:
        return hass.states.get(_entity(hass, "sensor", "planned_start")).attributes[
            "target_temp"
        ]

    assert shown() is None
    device.target_temp = 80
    ready_at = dt_util.utcnow() + dt.timedelta(hours=12)
    await _set(hass, ready_at)
    assert shown() == 80
    device.target_temp = 60
    coordinator.async_update_listeners()
    assert shown() == 80, "the start will send 80"

    await coordinator.preheat.async_set_schedule(ready_at, 90, DEVICE_ID)
    assert shown() == 90
    await coordinator.preheat.async_cancel()
    assert shown() is None


async def test_past_time_cancels_and_the_cancel_action_empties_the_field(
    hass: HomeAssistant,
) -> None:
    _, coordinator = await _prepare(hass)
    now = dt_util.utcnow()
    await _set(hass, now + dt.timedelta(hours=12))
    await _set(hass, now - dt.timedelta(hours=1))
    assert coordinator.preheat.ready_at is None

    await hass.services.async_call(DOMAIN, "cancel_preheat", {}, blocking=True)
    state = hass.states.get(_entity(hass, "datetime", "next_session")).state
    assert state == STATE_UNKNOWN


async def test_actions_show_in_the_entities_at_once(hass: HomeAssistant) -> None:
    """Without waiting for the next poll or push."""
    await _prepare(hass)
    entity_id = _entity(hass, "datetime", "next_session")
    ready_at = (dt_util.utcnow() + dt.timedelta(hours=12)).replace(microsecond=0)

    await hass.services.async_call(
        DOMAIN, "ready_at", {"ready_at": ready_at.isoformat()}, blocking=True
    )
    assert dt_util.parse_datetime(hass.states.get(entity_id).state) == ready_at

    await hass.services.async_call(DOMAIN, "cancel_preheat", {}, blocking=True)
    assert hass.states.get(entity_id).state == STATE_UNKNOWN


@pytest.mark.parametrize("stored", ["expired", "none"])
async def test_arming_without_a_usable_plan_is_refused(
    hass: HomeAssistant, stored: str
) -> None:
    api, coordinator = await _prepare(hass)
    if stored == "expired":
        coordinator.data.devices[DEVICE_ID].timed_start = encode_timed_start(
            False, dt_util.utcnow() - dt.timedelta(days=5), 180, 72
        )
    target = {"entity_id": _entity(hass, "switch", "scheduled_start")}
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("switch", "turn_on", target, blocking=True)
    assert api.writes == []


async def test_a_future_plan_can_still_be_armed(hass: HomeAssistant) -> None:
    api, coordinator = await _prepare(hass)
    coordinator.data.devices[DEVICE_ID].timed_start = encode_timed_start(
        False, dt_util.utcnow() + dt.timedelta(hours=5), 180, 72
    )
    target = {"entity_id": _entity(hass, "switch", "scheduled_start")}
    await hass.services.async_call("switch", "turn_on", target, blocking=True)
    assert "timedStart" in api.writes[0][1]
