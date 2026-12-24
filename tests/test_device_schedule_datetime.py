"""The ready time of the schedule stored in the heater, set from a field."""
import datetime as dt

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.harvia_sauna.const import (
    API_PROVIDER_HARVIAIO,
    API_PROVIDER_MYHARVIA,
    DOMAIN,
)
from custom_components.harvia_sauna.coordinator import (
    _apply_state_data,
    decode_timed_start,
    encode_timed_start,
)

from .test_setup import DEVICE_ID, _setup


def _entity(hass: HomeAssistant, domain: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{DEVICE_ID}_scheduled_start"
    )


async def _set(hass: HomeAssistant, value: dt.datetime) -> None:
    entity_id = _entity(hass, "datetime")
    await hass.services.async_call(
        "datetime",
        "set_value",
        {"entity_id": entity_id, "datetime": value.isoformat()},
        blocking=True,
    )
    assert dt_util.parse_datetime(hass.states.get(entity_id).state) == value


@pytest.mark.parametrize("stored", ["none", "passed", "armed"])
async def test_set_the_time_field_by_field_then_arm(
    hass: HomeAssistant, freezer, stored: str
) -> None:
    freezer.move_to("2026-12-20T22:30:00+00:00")
    _, api = await _setup(hass, API_PROVIDER_MYHARVIA)
    device = next(iter(hass.data[DOMAIN].values())).data.devices[DEVICE_ID]
    expected = (180, 62)  # the heater's own session time and target
    if stored != "none":
        at = dt_util.utcnow() + dt.timedelta(days=1 if stored == "armed" else -5)
        device.timed_start = encode_timed_start(True, at, 90, 72)
        expected = (90, 72)  # kept from the stored schedule
    api.writes.clear()

    midnight = dt.datetime(2026, 12, 21, tzinfo=dt.UTC)
    ready_at = midnight.replace(hour=18, minute=30)
    for value in (midnight, midnight.replace(hour=18), ready_at):
        await _set(hass, value)
    written = [decode_timed_start(p["timedStart"]) for _, p in api.writes]
    assert [w["enabled"] for w in written] == [False] * 3, "never armed by the field"
    assert hass.states.get(_entity(hass, "switch")).state == "off"

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": _entity(hass, "switch")}, blocking=True
    )
    armed = decode_timed_start(api.writes[-1][1]["timedStart"])
    assert armed["enabled"] is True
    assert dt.datetime.fromisoformat(armed["ready_at"]) == ready_at
    assert (armed["duration_min"], armed["target_temp"]) == expected
    assert not any("active" in p for _, p in api.writes)


@pytest.mark.parametrize("missing", ["onTime", "targetTemp"])
async def test_unknown_settings_are_refused_with_a_message(
    hass: HomeAssistant, missing: str
) -> None:
    """No stored schedule, and the cloud reports null for the setting."""
    _, api = await _setup(hass, API_PROVIDER_MYHARVIA)
    coordinator = next(iter(hass.data[DOMAIN].values()))
    api.state_overrides[missing] = None
    await coordinator.async_refresh()
    api.writes.clear()
    with pytest.raises(HomeAssistantError, match="not reported its settings"):
        await _set(hass, dt_util.utcnow() + dt.timedelta(days=1))
    assert api.writes == []


async def test_fenix_has_no_such_field(hass: HomeAssistant) -> None:
    await _setup(hass, API_PROVIDER_HARVIAIO)
    assert _entity(hass, "datetime") is None


async def test_the_replaced_schedule_does_not_come_back(hass: HomeAssistant) -> None:
    """The cloud sent the old schedule once more 2 s after a write (measured)."""
    _, api = await _setup(hass, API_PROVIDER_MYHARVIA)
    device = next(iter(hass.data[DOMAIN].values())).data.devices[DEVICE_ID]
    now = dt_util.utcnow().replace(second=0, microsecond=0)
    old, app = (encode_timed_start(True, now + dt.timedelta(days=d), 90, 72) for d in (1, 3))
    device.timed_start = old
    await _set(hass, now + dt.timedelta(days=2))
    written = api.writes[-1][1]["timedStart"]

    _apply_state_data(device, {"timedStart": old})
    assert device.timed_start == written
    _apply_state_data(device, {"timedStart": app})
    assert device.timed_start == app, "a change made in the app still shows"
    device._timed_start_hold_until = 0
    _apply_state_data(device, {"timedStart": old})
    assert device.timed_start == old, "only held for a moment"


async def test_the_hold_only_covers_what_the_last_writes_replaced(
    hass: HomeAssistant,
) -> None:
    await _setup(hass, API_PROVIDER_MYHARVIA)
    device = next(iter(hass.data[DOMAIN].values())).data.devices[DEVICE_ID]
    day = dt_util.utcnow().replace(second=0, microsecond=0) + dt.timedelta(days=1)
    first, second, app = (
        encode_timed_start(False, day + dt.timedelta(days=d), 90, 72) for d in range(3)
    )
    device.timed_start = first
    await _set(hass, day + dt.timedelta(days=1))
    await _set(hass, day)  # back to the first one, inside the hold
    assert device.timed_start == first
    for sent in (app, first):  # changed in the app, and changed back
        _apply_state_data(device, {"timedStart": sent})
        assert device.timed_start == sent

    device._timed_start_hold_until = 0
    device.timed_start = first
    await _set(hass, day + dt.timedelta(days=2))  # a new hold, replaces the first
    _apply_state_data(device, {"timedStart": first})
    assert device.timed_start == app
    _apply_state_data(device, {"timedStart": second})
    assert device.timed_start == second, "replaced in an earlier hold"


async def test_a_disarm_the_heater_did_not_take_shows_when_the_hold_ends(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to("2026-12-20T12:00:00+00:00")
    _, api = await _setup(hass, API_PROVIDER_MYHARVIA)
    coordinator = next(iter(hass.data[DOMAIN].values()))
    armed = encode_timed_start(True, dt_util.utcnow() + dt.timedelta(days=1), 90, 72)
    api.state_overrides["timedStart"] = armed  # the cloud keeps the old schedule
    await coordinator.async_refresh()
    switch = _entity(hass, "switch")
    assert hass.states.get(switch).state == "on"

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": switch}, blocking=True
    )
    for seconds, state in ((29, "off"), (2, "on")):  # 30 s in total
        freezer.tick(seconds)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(switch).state == state
