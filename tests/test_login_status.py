"""How the login has gone so far, in the diagnostics (#30).

A renewal of the tokens that worked wrote nothing to the log, so a debug log
of eleven hours could not say whether one had happened. The diagnostics now
carry the number of logins and renewals and when the tokens expire. The
Xenio client is covered in test_cognito_http.py, where a login server
stands in.
"""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.harvia_sauna.api_base import describe_login
from custom_components.harvia_sauna.api_harviaio import HarviaIoApiClient
from custom_components.harvia_sauna.const import API_PROVIDER_HARVIAIO, DOMAIN
from custom_components.harvia_sauna.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.harvia_sauna.errors import HarviaConnectionError

from .test_setup import FakeApi, _setup

ENDPOINTS = {"RestApi": {"generics": {"https": "https://rest.example"}}}


def _fenix_client(hass: HomeAssistant, *answers) -> HarviaIoApiClient:
    client = HarviaIoApiClient(hass, "user@example.com", "secret")
    client._async_fetch_endpoints = AsyncMock(return_value=ENDPOINTS)
    client._async_raw_request = AsyncMock(side_effect=list(answers))
    return client


async def test_the_fenix_client_counts_logins_and_renewals(hass: HomeAssistant) -> None:
    client = _fenix_client(
        hass,
        {"idToken": "id-1", "refreshToken": "refresh-1", "expiresIn": 3600},
        {"idToken": "id-2", "expiresIn": 1800},
    )
    assert client.login_status() == describe_login(
        logins=0, renewals=0, failed_renewals=0,
        last_renewal=None, issued=None, expires=None,
    )

    assert await client._async_get_valid_id_token() == "id-1"
    status = client.login_status()
    assert (status["logins"], status["renewals"], status["failed_renewals"]) == (1, 0, 0)
    assert status["token_lifetime_s"] == 3600
    assert status["last_renewal_at"] is None

    client._token_expires_at = 0  # the token is due
    assert await client._async_get_valid_id_token() == "id-2"
    status = client.login_status()
    assert (status["logins"], status["renewals"], status["failed_renewals"]) == (1, 1, 0)
    assert status["token_lifetime_s"] == 1800
    assert status["last_renewal_at"] is not None
    assert status["token_issued_at"] < status["token_expires_at"]
    told = json.dumps(status)
    for secret in ("id-1", "id-2", "refresh-1"):
        assert secret not in told


def _slow_fenix_client(hass: HomeAssistant, *answers) -> tuple[HarviaIoApiClient, list[str]]:
    """A Fenix client whose cloud takes a moment to answer, as the real one
    does. That moment is what lets a second caller in."""
    client = HarviaIoApiClient(hass, "user@example.com", "secret")
    client._async_fetch_endpoints = AsyncMock(return_value=ENDPOINTS)
    waiting = list(answers)
    asked: list[str] = []

    async def _answer(method, url, json_data=None, include_auth=True):
        asked.append(url.rsplit("/", 1)[1])
        answer = waiting.pop(0)
        await asyncio.sleep(0.05)
        if isinstance(answer, Exception):
            raise answer
        return answer

    client._async_raw_request = _answer
    return client, asked


async def test_two_fenix_callers_at_once_log_in_and_renew_only_once(
    hass: HomeAssistant,
) -> None:
    """Found for the Xenio client in #30: two callers that found the token
    due at the same moment both renewed it."""
    client, asked = _slow_fenix_client(
        hass,
        {"idToken": "id-1", "refreshToken": "refresh-1", "expiresIn": 3600},
        {"idToken": "id-2", "expiresIn": 3600},
        {"idToken": "one too many", "expiresIn": 3600},
        {"idToken": "two too many", "expiresIn": 3600},
    )

    async with asyncio.timeout(10):
        got = await asyncio.gather(*(client.async_get_id_token() for _ in range(3)))
    assert got == ["id-1", "id-1", "id-1"]
    assert asked == ["token"]

    client._token_expires_at = 0  # the token is due
    async with asyncio.timeout(10):
        got = await asyncio.gather(*(client.async_get_id_token() for _ in range(3)))
    assert got == ["id-2", "id-2", "id-2"]
    assert asked == ["token", "refresh"]
    status = client.login_status()
    assert (status["logins"], status["renewals"], status["failed_renewals"]) == (1, 1, 0)


async def test_a_fenix_login_that_fails_does_not_keep_the_others_out(
    hass: HomeAssistant,
) -> None:
    client, asked = _slow_fenix_client(
        hass,
        HarviaConnectionError("the cloud does not answer"),
        {"idToken": "id-1", "refreshToken": "refresh-1", "expiresIn": 3600},
    )

    async with asyncio.timeout(10):
        first, second = await asyncio.gather(
            client.async_get_id_token(),
            client.async_get_id_token(),
            return_exceptions=True,
        )
    assert isinstance(first, HarviaConnectionError)
    assert second == "id-1"
    assert asked == ["token", "token"]
    assert client.login_status()["logins"] == 1


async def test_a_fenix_caller_that_is_cancelled_does_not_keep_the_others_out(
    hass: HomeAssistant,
) -> None:
    """Unloading cancels whatever is under way, also in the middle of a login."""
    client, asked = _slow_fenix_client(
        hass,
        {"idToken": "never used", "refreshToken": "refresh-0", "expiresIn": 3600},
        {"idToken": "id-1", "refreshToken": "refresh-1", "expiresIn": 3600},
    )

    under_way = asyncio.ensure_future(client.async_get_id_token())
    await asyncio.sleep(0.01)  # it has asked and waits for the answer
    assert asked == ["token"]
    under_way.cancel()
    with pytest.raises(asyncio.CancelledError):
        await under_way

    async with asyncio.timeout(10):
        assert await client.async_get_id_token() == "id-1"
    assert asked == ["token", "token"]


async def test_the_fenix_client_counts_a_failed_renewal(hass: HomeAssistant) -> None:
    client = _fenix_client(
        hass,
        {"idToken": "id-1", "refreshToken": "refresh-1", "expiresIn": 3600},
        RuntimeError("refresh refused"),
        {"idToken": "id-3", "refreshToken": "refresh-3", "expiresIn": 3600},
    )
    await client._async_get_valid_id_token()
    client._token_expires_at = 0
    assert await client._async_get_valid_id_token() == "id-3"
    status = client.login_status()
    assert (status["logins"], status["renewals"], status["failed_renewals"]) == (2, 0, 1)


async def test_no_expiry_is_reported_without_tokens(hass: HomeAssistant) -> None:
    client = _fenix_client(
        hass, {"idToken": "id-1", "refreshToken": "refresh-1", "expiresIn": 3600}
    )
    await client._async_get_valid_id_token()
    client.invalidate_tokens()
    status = client.login_status()
    assert status["token_expires_at"] is None
    assert status["token_lifetime_s"] is None
    assert status["logins"] == 1


def test_the_times_are_utc_and_the_lifetime_is_their_difference() -> None:
    status = describe_login(
        logins=1, renewals=2, failed_renewals=3,
        last_renewal=1798369269.4, issued=1798369200, expires=1798372800,
    )
    assert status == {
        "logins": 1,
        "renewals": 2,
        "failed_renewals": 3,
        "last_renewal_at": "2026-12-27T11:01:09+00:00",
        "token_issued_at": "2026-12-27T11:00:00+00:00",
        "token_expires_at": "2026-12-27T12:00:00+00:00",
        "token_lifetime_s": 3600,
    }


async def test_the_diagnostics_carry_it(hass: HomeAssistant, monkeypatch) -> None:
    told = describe_login(
        logins=1, renewals=4, failed_renewals=0,
        last_renewal=1798369269, issued=1798369200, expires=1798372800,
    )
    monkeypatch.setattr(FakeApi, "login_status", lambda self: told)
    entry, _ = await _setup(hass, API_PROVIDER_HARVIAIO)
    assert hass.data[DOMAIN][entry.entry_id]
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["login"] == told
