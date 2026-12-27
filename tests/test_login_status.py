"""How the login has gone so far, in the diagnostics (#30).

A renewal of the tokens that worked wrote nothing to the log, so a debug log
of eleven hours could not say whether one had happened. The diagnostics now
carry the number of logins and renewals and when the tokens expire. The
Xenio client is covered in test_cognito_http.py, where a login server
stands in.
"""
import json
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant

from custom_components.harvia_sauna.api_base import describe_login
from custom_components.harvia_sauna.api_harviaio import HarviaIoApiClient
from custom_components.harvia_sauna.const import API_PROVIDER_HARVIAIO, DOMAIN
from custom_components.harvia_sauna.diagnostics import (
    async_get_config_entry_diagnostics,
)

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
