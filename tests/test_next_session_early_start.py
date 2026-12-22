"""No heater start that nobody asked for (issue #26).

Home Assistant's datetime row sends one set_value per field. With nothing
planned, picking a date sends that date at 00:00 local time. Late in the
evening "tomorrow 00:00" is closer than the heat-up time, so up to 2.11.0b12
the start was due at once and the heater was switched on before the time
of day had been typed. The ready_at action started the heater the same way
when it was given a time in the past.
"""
import datetime as dt
from unittest.mock import patch

import pytest
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.harvia_sauna.const import DOMAIN, PREHEAT_FIELD_SETTLE_SEC
from custom_components.harvia_sauna.preheat import PreheatScheduler

from .test_next_session_datetime import _entity, _prepare, _set

VIENNA = "Europe/Vienna"  # UTC+1 in December: local midnight is 23:00 UTC


async def _tick(hass: HomeAssistant, freezer, seconds: float) -> None:
    freezer.tick(seconds)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


def _starts(api) -> list:
    return [payload for _, payload in api.writes if payload.get("active") == 1]


async def test_a_date_without_a_time_plans_nothing(hass: HomeAssistant, freezer) -> None:
    """23:30 local, tomorrow's date picked: shown in the field, not planned."""
    await hass.config.async_set_time_zone(VIENNA)
    freezer.move_to("2026-12-20T22:30:00+00:00")
    api, coordinator = await _prepare(hass)
    midnight = dt.datetime(2026, 12, 20, 23, tzinfo=dt.UTC)  # 21 Dec 00:00 local

    state = await _set(hass, midnight)
    assert dt_util.parse_datetime(state) == midnight, "the row needs a value to edit"
    assert coordinator.preheat.ready_at is None
    assert coordinator.preheat.planned_start is None
    await _tick(hass, freezer, 20 * 60)
    assert api.writes == []
    switch = hass.states.get(_entity(hass, "switch", "power"))
    assert switch.state == "off"

    ready_at = midnight + dt.timedelta(hours=18)  # the time field: 18:00
    await _set(hass, ready_at)
    assert coordinator.preheat.ready_at == ready_at
    assert api.writes == []
    coordinator.preheat.async_teardown()


async def test_midnight_means_local_midnight(hass: HomeAssistant, freezer) -> None:
    """00:00 UTC is 01:00 in Vienna: a typed time, so it is planned."""
    await hass.config.async_set_time_zone(VIENNA)
    freezer.move_to("2026-12-20T10:00:00+00:00")
    _, coordinator = await _prepare(hass)
    one_o_clock = dt.datetime(2026, 12, 21, tzinfo=dt.UTC)

    await _set(hass, one_o_clock)
    assert coordinator.preheat.ready_at == one_o_clock
    coordinator.preheat.async_teardown()


@pytest.mark.parametrize("second", [1, 60])
async def test_only_exactly_midnight_counts_as_no_time(
    hass: HomeAssistant, freezer, second: int
) -> None:
    await hass.config.async_set_time_zone(VIENNA)
    freezer.move_to("2026-12-20T10:00:00+00:00")
    _, coordinator = await _prepare(hass)
    value = dt.datetime(2026, 12, 20, 23, tzinfo=dt.UTC) + dt.timedelta(seconds=second)

    await _set(hass, value)
    assert coordinator.preheat.ready_at == value
    coordinator.preheat.async_teardown()


async def test_midnight_replaces_an_existing_plan(hass: HomeAssistant, freezer) -> None:
    """With a plan in the field the row sends the old time with the new date.

    A plan for 00:00 that exists was chosen, so moving it to another day at
    00:00 is a change of the date and must stay planned.
    """
    await hass.config.async_set_time_zone(VIENNA)
    freezer.move_to("2026-12-20T10:00:00+00:00")
    _, coordinator = await _prepare(hass)
    first = dt.datetime(2026, 12, 21, 17, tzinfo=dt.UTC)
    await _set(hass, first)
    assert coordinator.preheat.ready_at == first

    midnight = dt.datetime(2026, 12, 22, 23, tzinfo=dt.UTC)
    await _set(hass, midnight)
    assert coordinator.preheat.ready_at == midnight
    coordinator.preheat.async_teardown()


async def test_a_date_without_a_time_does_not_survive_a_cancel(
    hass: HomeAssistant, freezer
) -> None:
    await hass.config.async_set_time_zone(VIENNA)
    freezer.move_to("2026-12-20T22:30:00+00:00")
    await _prepare(hass)
    await _set(hass, dt.datetime(2026, 12, 20, 23, tzinfo=dt.UTC))

    await hass.services.async_call(DOMAIN, "cancel_preheat", {}, blocking=True)
    state = hass.states.get(_entity(hass, "datetime", "next_session")).state
    assert state == STATE_UNKNOWN


async def test_ready_at_in_the_past_is_refused(hass: HomeAssistant, freezer) -> None:
    freezer.move_to("2026-12-20T17:50:00+00:00")
    api, coordinator = await _prepare(hass)
    planned = dt.datetime(2026, 12, 21, 18, tzinfo=dt.UTC)
    await hass.services.async_call(
        DOMAIN, "ready_at", {"ready_at": planned.isoformat()}, blocking=True
    )

    for past in ("2026-12-20T10:00:00+00:00", "2026-12-20T17:50:00+00:00"):
        with pytest.raises(ServiceValidationError, match="in the past"):
            await hass.services.async_call(
                DOMAIN, "ready_at", {"ready_at": past}, blocking=True
            )
    await _tick(hass, freezer, 5)
    assert api.writes == []
    assert coordinator.preheat.ready_at == planned, "the existing plan is kept"
    coordinator.preheat.async_teardown()


async def test_ready_at_action_that_is_due_starts_at_once(
    hass: HomeAssistant, freezer
) -> None:
    """The action carries a full time, so it does not wait."""
    freezer.move_to("2026-12-20T17:50:00+00:00")
    api, coordinator = await _prepare(hass)
    await hass.services.async_call(
        DOMAIN, "ready_at", {"ready_at": "2026-12-20T18:00:00+00:00"}, blocking=True
    )
    await _tick(hass, freezer, 1)
    assert len(_starts(api)) == 1
    coordinator.preheat.async_teardown()


async def test_a_start_due_after_a_change_in_the_field_waits(
    hass: HomeAssistant, freezer
) -> None:
    """The field shows yesterday 18:00; at 17:50 today's date is picked.

    The row sends today 18:00, a real time, and the start is due. It waits
    PREHEAT_FIELD_SETTLE_SEC so the time can still be changed.
    """
    freezer.move_to("2026-12-20T17:50:00+00:00")
    api, coordinator = await _prepare(hass)
    await _set(hass, dt.datetime(2026, 12, 19, 18, tzinfo=dt.UTC))  # past: shown only
    assert coordinator.preheat.ready_at is None

    await _set(hass, dt.datetime(2026, 12, 20, 18, tzinfo=dt.UTC))  # the date field
    assert coordinator.preheat.ready_at is not None
    await _tick(hass, freezer, 2)
    assert api.writes == []
    await _tick(hass, freezer, PREHEAT_FIELD_SETTLE_SEC - 4)
    assert api.writes == [], "still inside the waiting time"
    await _tick(hass, freezer, 3)
    assert len(_starts(api)) == 1
    coordinator.preheat.async_teardown()


async def test_another_change_restarts_the_waiting_time(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to("2026-12-20T17:50:00+00:00")
    api, coordinator = await _prepare(hass)
    await _set(hass, dt.datetime(2026, 12, 20, 18, tzinfo=dt.UTC))
    await _tick(hass, freezer, 40)
    await _set(hass, dt.datetime(2026, 12, 20, 18, 5, tzinfo=dt.UTC))
    await _tick(hass, freezer, 40)
    assert api.writes == [], "80 s after the first change, 40 s after the last"
    await _tick(hass, freezer, 21)
    assert len(_starts(api)) == 1
    coordinator.preheat.async_teardown()


async def test_correcting_the_time_inside_the_waiting_time_prevents_the_start(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to("2026-12-20T17:50:00+00:00")
    api, coordinator = await _prepare(hass)
    await _set(hass, dt.datetime(2026, 12, 20, 18, tzinfo=dt.UTC))
    await _tick(hass, freezer, 10)
    later = dt.datetime(2026, 12, 20, 22, tzinfo=dt.UTC)
    await _set(hass, later)  # the time field: 22:00 was meant
    await _tick(hass, freezer, 10 * 60)
    assert api.writes == []
    assert coordinator.preheat.ready_at == later
    coordinator.preheat.async_teardown()


@pytest.mark.parametrize("how", ["past value", "cancel action"])
async def test_cancelling_inside_the_waiting_time_prevents_the_start(
    hass: HomeAssistant, freezer, how: str
) -> None:
    freezer.move_to("2026-12-20T17:50:00+00:00")
    api, coordinator = await _prepare(hass)
    await _set(hass, dt.datetime(2026, 12, 20, 18, tzinfo=dt.UTC))
    await _tick(hass, freezer, 10)
    if how == "past value":
        await _set(hass, dt.datetime(2026, 12, 20, 12, tzinfo=dt.UTC))
    else:
        await hass.services.async_call(DOMAIN, "cancel_preheat", {}, blocking=True)
    await _tick(hass, freezer, 10 * 60)
    assert api.writes == []
    assert coordinator.preheat.ready_at is None


async def test_the_waiting_time_does_not_delay_a_later_start(
    hass: HomeAssistant, freezer
) -> None:
    """A start a few minutes ahead fires at its own time, not later."""
    freezer.move_to("2026-12-20T17:10:00+00:00")
    api, coordinator = await _prepare(hass)
    await _set(hass, dt.datetime(2026, 12, 20, 18, tzinfo=dt.UTC))
    start_at = coordinator.preheat.planned_start
    wait = (start_at - dt_util.utcnow()).total_seconds()
    assert PREHEAT_FIELD_SETTLE_SEC < wait < 14 * 60, "test needs a start soon, after the wait"

    await _tick(hass, freezer, wait - 2)
    assert api.writes == []
    await _tick(hass, freezer, 3)
    assert len(_starts(api)) == 1
    coordinator.preheat.async_teardown()


async def test_the_action_after_the_field_does_not_wait(
    hass: HomeAssistant, freezer
) -> None:
    """A waiting time left by the field must not hold back a later action."""
    freezer.move_to("2026-12-20T17:50:00+00:00")
    api, coordinator = await _prepare(hass)
    await _set(hass, dt.datetime(2026, 12, 20, 18, tzinfo=dt.UTC))
    await _tick(hass, freezer, 5)
    await hass.services.async_call(
        DOMAIN, "ready_at", {"ready_at": "2026-12-20T18:10:00+00:00"}, blocking=True
    )
    await _tick(hass, freezer, 1)
    assert len(_starts(api)) == 1
    coordinator.preheat.async_teardown()


async def test_the_waiting_time_survives_a_restart(hass: HomeAssistant, freezer) -> None:
    """Reloading right after the change must not start the heater at once."""
    freezer.move_to("2026-12-20T17:50:00+00:00")
    api, coordinator = await _prepare(hass)
    await _set(hass, dt.datetime(2026, 12, 20, 18, tzinfo=dt.UTC))
    await _tick(hass, freezer, 5)
    coordinator.preheat.async_teardown()

    restarted = PreheatScheduler(hass, coordinator, coordinator.config_entry)
    await restarted.async_load()
    assert restarted.ready_at == dt.datetime(2026, 12, 20, 18, tzinfo=dt.UTC)
    await _tick(hass, freezer, PREHEAT_FIELD_SETTLE_SEC - 10)
    assert api.writes == [], "50 s after the change"
    await _tick(hass, freezer, 6)
    assert len(_starts(api)) == 1
    restarted.async_teardown()


async def test_a_plan_from_the_action_starts_at_once_after_a_restart(
    hass: HomeAssistant, freezer
) -> None:
    """Also when the stored plan is from before the waiting time existed."""
    freezer.move_to("2026-12-20T17:50:00+00:00")
    api, coordinator = await _prepare(hass)
    await hass.services.async_call(
        DOMAIN, "ready_at", {"ready_at": "2026-12-21T18:00:00+00:00"}, blocking=True
    )
    coordinator.preheat.async_teardown()
    stored = await coordinator.preheat._store.async_load()
    assert stored["hold_until"] is None
    del stored["hold_until"]  # as written by 2.11.0b12
    await coordinator.preheat._store.async_save(stored)

    freezer.move_to("2026-12-21T17:50:00+00:00")
    restarted = PreheatScheduler(hass, coordinator, coordinator.config_entry)
    await restarted.async_load()
    await _tick(hass, freezer, 1)
    assert len(_starts(api)) == 1
    restarted.async_teardown()


async def test_the_field_shows_the_plan_right_after_a_reload(
    hass: HomeAssistant, freezer
) -> None:
    """A reloaded plan must not look like an empty field.

    The entities are set up before the stored plan is loaded. Without an
    update afterwards the field stayed "unknown" until the next poll, and a
    date picked into it replaced the plan with midnight: the check for an
    idle field sees the plan and takes the value for a deliberate change.
    """
    await hass.config.async_set_time_zone("Europe/Vienna")
    freezer.move_to("2026-12-20T22:28:00+00:00")  # 23:28 local
    api, coordinator = await _prepare(hass)
    entry = coordinator.config_entry
    entity_id = _entity(hass, "datetime", "next_session")
    await hass.services.async_call(
        DOMAIN, "ready_at", {"ready_at": "2026-12-21T17:00:00+00:00"},
        blocking=True,
    )
    with patch(
        "custom_components.harvia_sauna.create_api_client", return_value=api
    ):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    reloaded = hass.data[DOMAIN][entry.entry_id]
    assert reloaded.preheat.ready_at is not None
    assert hass.states.get(entity_id).state == "2026-12-21T17:00:00+00:00"
    reloaded.preheat.async_teardown()
