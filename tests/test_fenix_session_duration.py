"""set_session with a duration on Fenix (follow-up to #9 and #10).

The Fenix cloud has no duration command. The duration is stored in the
heating profile (profiles.<n>.duration) and is written there, as the whole
profile object, the way it was tested on an FX1104WO.
"""
import json
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.harvia_sauna.api_harviaio import HarviaIoApiClient
from custom_components.harvia_sauna.const import (
    API_PROVIDER_HARVIAIO,
    API_PROVIDER_MYHARVIA,
    DOMAIN,
)
from custom_components.harvia_sauna.errors import (
    HarviaAuthError,
    HarviaConnectionError,
    HarviaLimitError,
)

from .test_setup import DEVICE_ID, FENIX_PROFILES, _setup

SENSOR = "sensor.sauna_session_time"


def _client(state: dict) -> HarviaIoApiClient:
    client = HarviaIoApiClient.__new__(HarviaIoApiClient)
    client._async_rest_request = AsyncMock(return_value=state)
    client._async_graphql_request = AsyncMock(return_value={})
    return client


@pytest.mark.parametrize("wrapped", [True, False])
async def test_client_writes_the_whole_profile(wrapped: bool) -> None:
    state = {"activeProfile": 2, "profiles": FENIX_PROFILES}
    client = _client({"state": state} if wrapped else state)
    await client.async_set_profile_duration("dev", 2, 75)

    service, query, variables = client._async_graphql_request.await_args.args
    assert service == "device"
    assert "devicesStatesUpdate(" in query
    assert variables["deviceId"] == "dev"
    assert variables["shadowName"] == "C1"
    # AWSJSON: a JSON string, without a "desired" wrapper
    assert json.loads(variables["state"]) == {
        "profiles": {"2": {**FENIX_PROFILES["2"], "duration": 75}}
    }
    assert FENIX_PROFILES["2"]["duration"] == 150, "the input is not modified"


@pytest.mark.parametrize(
    "state",
    [
        {"activeProfile": 1, "profiles": FENIX_PROFILES},  # changed on the panel
        {"profiles": FENIX_PROFILES},
        {"activeProfile": 2},
        {"activeProfile": 2, "profiles": {}},
        {"activeProfile": 2, "profiles": {"2": {}}},
        {"activeProfile": 2, "profiles": {"2": None}},
    ],
)
async def test_client_writes_nothing_without_the_expected_profile(state: dict) -> None:
    client = _client({"state": state})
    with pytest.raises(HarviaConnectionError):
        await client.async_set_profile_duration("dev", 2, 75)
    client._async_graphql_request.assert_not_awaited()


async def _fenix(hass: HomeAssistant, **state):
    """Return (api, coordinator); every write lands in api.writes, in order."""
    entry, api = await _setup(hass, API_PROVIDER_HARVIAIO)

    async def write(device_id: str, index: int, minutes: int) -> None:
        api.writes.append((device_id, {"profile": index, "duration": minutes}))

    api.async_set_profile_duration = write
    coordinator = hass.data[DOMAIN][entry.entry_id]
    if state:
        api.state_overrides = state
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    return api, coordinator


async def _call(hass: HomeAssistant, **data) -> None:
    await hass.services.async_call(
        DOMAIN, "set_session", {"device_id": DEVICE_ID, **data}, blocking=True
    )
    await hass.async_block_till_done()


@pytest.mark.parametrize("minutes", [30, 75, 90, 720])
async def test_duration_goes_to_the_active_profile(
    hass: HomeAssistant, minutes: int
) -> None:
    """Not rounded to whole hours: that rounding is a Xenio measurement.

    The upper limit is the panel's own and is checked where the state is
    read, see test_client_refuses_a_duration_above_the_panel_limit.
    """
    api, _ = await _fenix(hass)
    await _call(hass, duration=minutes)
    assert api.writes == [(DEVICE_ID, {"profile": 2, "duration": minutes})]


async def test_new_duration_is_shown_at_once(hass: HomeAssistant) -> None:
    _, coordinator = await _fenix(hass)
    assert hass.states.get(SENSOR).state == "150"
    await _call(hass, duration=75)
    assert hass.states.get(SENSOR).state == "75"
    profiles = coordinator.data.devices[DEVICE_ID].profiles
    assert profiles["2"] == {**FENIX_PROFILES["2"], "duration": 75}
    assert profiles["1"] == FENIX_PROFILES["1"]


async def test_duration_is_written_before_target_and_start(hass: HomeAssistant) -> None:
    api, _ = await _fenix(hass)
    await _call(hass, duration=75, target_temp=80, active=True)
    assert api.writes[0][1] == {"profile": 2, "duration": 75}
    assert api.writes[1][1] == {"targetTemp": 80, "active": 1}
    assert len(api.writes) == 2


async def test_refused_start_leaves_the_duration_alone(hass: HomeAssistant) -> None:
    api, _ = await _fenix(hass, remoteAllowed=0)
    with pytest.raises(HomeAssistantError, match="Nothing was changed"):
        await _call(hass, duration=75, active=True)
    assert api.writes == []
    assert hass.states.get(SENSOR).state == "150"


async def test_duration_alone_is_no_start(hass: HomeAssistant) -> None:
    api, _ = await _fenix(hass, remoteAllowed=0)
    await _call(hass, duration=75)
    assert len(api.writes) == 1


@pytest.mark.parametrize(
    ("error", "text"),
    [(HarviaConnectionError("boom"), "failed: boom"), (HarviaAuthError("no"), "auth")],
)
async def test_failed_write_is_reported_and_stops_the_call(
    hass: HomeAssistant, error: Exception, text: str
) -> None:
    api, _ = await _fenix(hass)
    api.async_set_profile_duration = AsyncMock(side_effect=error)
    with pytest.raises(HomeAssistantError, match=text):
        await _call(hass, duration=75, target_temp=80, active=True)
    assert api.writes == [], "no start with the old duration"
    assert hass.states.get(SENSOR).state == "150"


async def test_xenio_keeps_its_own_command(hass: HomeAssistant) -> None:
    _, api = await _setup(hass, API_PROVIDER_MYHARVIA)
    api.async_set_profile_duration = AsyncMock()
    await _call(hass, duration=90, target_temp=80)
    assert api.writes[-1] == (DEVICE_ID, {"targetTemp": 80, "onTime": 60})
    api.async_set_profile_duration.assert_not_awaited()


# --- what the panel itself would not take (review of #34) -------------------
#
# The panel's editor starts at 30 minutes and steps by 5, and the panel
# reports its longest on-time as settings.maxOnTime (360 on two panels).


@pytest.mark.parametrize("wrapped", [True, False])
async def test_client_refuses_a_duration_above_the_panel_limit(wrapped: bool) -> None:
    state = {
        "activeProfile": 2,
        "profiles": FENIX_PROFILES,
        "settings": {"maxOnTime": 360},
    }
    client = _client({"state": state} if wrapped else state)
    with pytest.raises(HarviaLimitError, match="365 minutes .* limit of 360"):
        await client.async_set_profile_duration("dev", 2, 365)
    client._async_graphql_request.assert_not_awaited()


@pytest.mark.parametrize("limit", [360, 360.0, "360"])
async def test_client_writes_up_to_the_panel_limit(limit: object) -> None:
    client = _client(
        {
            "activeProfile": 2,
            "profiles": FENIX_PROFILES,
            "settings": {"maxOnTime": limit},
        }
    )
    await client.async_set_profile_duration("dev", 2, 360)
    state = json.loads(client._async_graphql_request.await_args.args[2]["state"])
    assert state["profiles"]["2"]["duration"] == 360

    with pytest.raises(HarviaLimitError):
        await client.async_set_profile_duration("dev", 2, 361)
    assert client._async_graphql_request.await_count == 1


async def test_the_limit_is_named_before_a_changed_profile() -> None:
    """A retry does not help against the limit, so that is what is reported."""
    client = _client(
        {
            "activeProfile": 1,
            "profiles": FENIX_PROFILES,
            "settings": {"maxOnTime": 360},
        }
    )
    with pytest.raises(HarviaLimitError):
        await client.async_set_profile_duration("dev", 2, 400)
    client._async_graphql_request.assert_not_awaited()


@pytest.mark.parametrize(
    "settings",
    [
        None,  # no settings in the state at all
        {},
        {"maxOnTime": None},
        {"maxOnTime": 0},
        {"maxOnTime": -5},
        {"maxOnTime": True},
        {"maxOnTime": "six hours"},
        {"maxOnTime": [360]},
        "settings",
    ],
)
async def test_client_without_a_usable_limit_writes(settings: object) -> None:
    """A panel that reports no limit is not held to one we made up."""
    state: dict = {"activeProfile": 2, "profiles": FENIX_PROFILES}
    if settings is not None:
        state["settings"] = settings
    client = _client({"state": state})
    await client.async_set_profile_duration("dev", 2, 720)
    client._async_graphql_request.assert_awaited_once()


@pytest.mark.parametrize("minutes", [1, 15, 29, 31, 77, 359])
async def test_fenix_refuses_what_the_panel_editor_does_not_offer(
    hass: HomeAssistant, minutes: int
) -> None:
    api, _ = await _fenix(hass)
    with pytest.raises(ServiceValidationError, match="steps of 5.*Nothing was changed"):
        await _call(hass, duration=minutes, target_temp=80, active=True)
    assert api.writes == [], "no duration, no target and no start"
    assert hass.states.get(SENSOR).state == "150"


async def test_duration_above_the_panel_limit_stops_the_call(
    hass: HomeAssistant,
) -> None:
    """The refusal is the caller's value, not a fault, and nothing follows it."""
    api, _ = await _fenix(hass)
    api.async_set_profile_duration = AsyncMock(
        side_effect=HarviaLimitError(
            "400 minutes is above the panel's limit of 360 (settings.maxOnTime)"
        )
    )
    with pytest.raises(
        ServiceValidationError, match="limit of 360.*Nothing was changed"
    ):
        await _call(hass, duration=400, target_temp=80, active=True)
    assert api.writes == [], "no start with the old duration"
    assert hass.states.get(SENSOR).state == "150"


async def test_xenio_is_not_held_to_the_fenix_steps(hass: HomeAssistant) -> None:
    _, api = await _setup(hass, API_PROVIDER_MYHARVIA)
    await _call(hass, duration=77)
    assert api.writes[-1] == (DEVICE_ID, {"onTime": 60})
