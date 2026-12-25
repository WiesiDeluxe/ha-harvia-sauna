"""The Xenio login must not keep the setup dialog spinning (issue #30).

The login runs through boto3, which tries the addresses of the login server
one after the other and at its defaults waits 60 s for each. Where the first
ones do not answer, the login took minutes. The client is now built with a
short limit per address, the time for the answer is left alone, and a
timeout ends the dialog with "cannot connect".
"""
from unittest.mock import AsyncMock, patch

import botocore.exceptions
import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from custom_components.harvia_sauna.api import (
    COGNITO_CONNECT_TIMEOUT_SEC,
    COGNITO_MAX_ATTEMPTS,
    HarviaApiClient,
)
from custom_components.harvia_sauna.const import (
    API_PROVIDER_MYHARVIA,
    CONF_API_PROVIDER,
    DOMAIN,
)
from custom_components.harvia_sauna.errors import HarviaConnectionError

ENDPOINTS = {
    "users": {"userPoolId": "eu-west-1_AbCdEfGhI", "clientId": "c" * 26},
}


@pytest.fixture(autouse=True)
def _no_instance_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """Building a boto3 client looks for AWS credentials on the network.

    The login calls are unsigned and need none; the lookup of the EC2
    metadata service is switched off so the tests open no socket.
    """
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture(autouse=True)
def _signing_keys(aioclient_mock) -> None:
    """Building the client also fetches the keys of the user pool.

    That fetch has its own tests in test_cognito_signing_keys.py; here it is
    answered so that no test reaches for the network.
    """
    aioclient_mock.get(
        "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_AbCdEfGhI"
        "/.well-known/jwks.json",
        json={"keys": [{"kid": "key-1"}]},
    )


async def _cognito(hass: HomeAssistant):
    client = HarviaApiClient(hass, "user@example.com", "secret")
    with patch.object(client, "async_get_endpoints", AsyncMock(return_value=ENDPOINTS)):
        return client, await client._async_get_cognito_client()


def test_the_limits_stay_short() -> None:
    """Per address that does not answer, and per attempt."""
    assert COGNITO_CONNECT_TIMEOUT_SEC <= 10
    assert COGNITO_MAX_ATTEMPTS == 2


async def test_the_real_client_gets_the_short_limits(hass: HomeAssistant) -> None:
    """Built with the real pycognito and boto3, nothing is sent."""
    _, cognito = await _cognito(hass)
    config = cognito.client.meta.config
    assert config.connect_timeout == COGNITO_CONNECT_TIMEOUT_SEC
    assert config.retries["total_max_attempts"] == COGNITO_MAX_ATTEMPTS


async def test_the_time_for_the_answer_is_not_shortened(hass: HomeAssistant) -> None:
    """A slow answer must stay a slow login, not become a failed one."""
    _, cognito = await _cognito(hass)
    assert cognito.client.meta.config.read_timeout == 60


async def test_the_client_is_otherwise_built_as_before(hass: HomeAssistant) -> None:
    client, cognito = await _cognito(hass)
    assert cognito.user_pool_id == "eu-west-1_AbCdEfGhI"
    assert cognito.client_id == "c" * 26
    assert cognito.username == "user@example.com"
    assert cognito.user_pool_region == "eu-west-1"
    assert cognito.client.meta.region_name == "eu-west-1"
    assert cognito.client.meta.endpoint_url == "https://cognito-idp.eu-west-1.amazonaws.com"
    # Built once, then reused
    assert await client._async_get_cognito_client() is cognito


@pytest.mark.parametrize(
    "error",
    [
        botocore.exceptions.ConnectTimeoutError(endpoint_url="https://x"),
        botocore.exceptions.ReadTimeoutError(endpoint_url="https://x"),
        botocore.exceptions.EndpointConnectionError(endpoint_url="https://x"),
    ],
    ids=["connect timeout", "read timeout", "no connection"],
)
async def test_a_timeout_is_a_connection_error(
    hass: HomeAssistant, error: Exception
) -> None:
    """Not a wrong password: the dialog shows "cannot connect"."""
    client, cognito = await _cognito(hass)
    with (
        patch.object(cognito, "authenticate", side_effect=error),
        pytest.raises(HarviaConnectionError),
    ):
        await client.async_authenticate()


async def test_the_setup_dialog_ends_with_cannot_connect(hass: HomeAssistant) -> None:
    """The whole way: dialog, real API client, real pycognito, timeout."""
    with (
        patch.object(
            HarviaApiClient, "async_get_endpoints", AsyncMock(return_value=ENDPOINTS)
        ),
        patch(
            "pycognito.Cognito.authenticate",
            side_effect=botocore.exceptions.ConnectTimeoutError(endpoint_url="https://x"),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_API_PROVIDER: API_PROVIDER_MYHARVIA,
                CONF_USERNAME: "user@example.com",
                CONF_PASSWORD: "secret",
            },
        )
    assert result["type"] == "form"
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}
