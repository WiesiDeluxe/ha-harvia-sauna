"""The keys that check the login tokens are fetched by Home Assistant (issue #30).

After a login pycognito checks the tokens against the public keys of the
user pool. It fetched them itself, with a connection of its own to the login
server that waits 15 s for every address that does not answer: 45 s more on a
network with three dead IPv6 addresses in front, on top of the login itself.
The keys are now fetched with Home Assistant's HTTP client, which moves on to
the next address after a quarter of a second, and handed to pycognito. The
tokens are checked exactly as before, and when the fetch fails pycognito gets
the keys the way it always did.
"""
import asyncio
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from homeassistant.core import HomeAssistant

from custom_components.harvia_sauna.api import COGNITO_KEYS_TIMEOUT, HarviaApiClient
from custom_components.harvia_sauna.errors import HarviaConnectionError

POOL_ID = "eu-west-1_AbCdEfGhI"
CLIENT_ID = "c" * 26
ENDPOINTS = {"users": {"userPoolId": POOL_ID, "clientId": CLIENT_ID}}
POOL_URL = f"https://cognito-idp.eu-west-1.amazonaws.com/{POOL_ID}"
KEYS_URL = f"{POOL_URL}/.well-known/jwks.json"
KEY_ID = "key-1"


@pytest.fixture(autouse=True)
def _no_instance_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """Building a boto3 client must not look for AWS credentials on the network."""
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture(scope="module")
def pool_key() -> rsa.RSAPrivateKey:
    """Stands in for the key the user pool signs its tokens with."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def keys(pool_key: rsa.RSAPrivateKey) -> dict:
    """The answer of the login server, in the form Cognito sends it."""
    public = jwt.algorithms.RSAAlgorithm.to_jwk(pool_key.public_key(), as_dict=True)
    return {"keys": [{**public, "kid": KEY_ID, "alg": "RS256", "use": "sig"}]}


def _tokens(key: rsa.RSAPrivateKey) -> dict:
    """What Cognito answers to a successful login."""
    expires = int(time.time()) + 3600
    access = {"iss": POOL_URL, "exp": expires, "token_use": "access"}
    identity = {"iss": POOL_URL, "exp": expires, "token_use": "id", "aud": CLIENT_ID}
    return {
        "AuthenticationResult": {
            "AccessToken": jwt.encode(access, key, "RS256", headers={"kid": KEY_ID}),
            "IdToken": jwt.encode(identity, key, "RS256", headers={"kid": KEY_ID}),
            "RefreshToken": "refresh",
            "TokenType": "Bearer",
        }
    }


def _client(hass: HomeAssistant) -> HarviaApiClient:
    client = HarviaApiClient(hass, "user@example.com", "secret")
    client.async_get_endpoints = AsyncMock(return_value=ENDPOINTS)
    return client


def _own_fetch_forbidden():
    """pycognito fetching the keys itself is the wait this is about."""
    return patch(
        "pycognito.requests.get",
        side_effect=AssertionError("pycognito fetched the keys itself"),
    )


def test_the_fetch_gives_up_after_ten_seconds() -> None:
    """Where the login server is not reachable at all, the login fails soon after."""
    assert COGNITO_KEYS_TIMEOUT.total <= 10


async def test_the_keys_are_fetched_with_home_assistants_client(
    hass: HomeAssistant, aioclient_mock, keys: dict
) -> None:
    aioclient_mock.get(KEYS_URL, json=keys)
    cognito = await _client(hass)._async_get_cognito_client()

    assert aioclient_mock.call_count == 1
    assert cognito.pool_jwk == keys
    with _own_fetch_forbidden():
        assert cognito.get_keys() == keys
        assert cognito.get_key(KEY_ID) == keys["keys"][0]


async def test_they_come_from_the_address_pycognito_would_ask(
    hass: HomeAssistant, aioclient_mock, keys: dict
) -> None:
    """Only that address is mocked; any other would fail the test."""
    aioclient_mock.get(KEYS_URL, json=keys)
    cognito = await _client(hass)._async_get_cognito_client()

    assert f"{cognito.user_pool_url}/.well-known/jwks.json" == KEYS_URL
    assert str(aioclient_mock.mock_calls[0][1]) == KEYS_URL
    assert cognito.pool_jwk == keys


async def test_a_login_is_checked_with_the_preloaded_keys(
    hass: HomeAssistant, aioclient_mock, keys: dict, pool_key: rsa.RSAPrivateKey
) -> None:
    """Real pycognito, real signature check, no fetch of its own."""
    aioclient_mock.get(KEYS_URL, json=keys)
    client = _client(hass)
    tokens = _tokens(pool_key)

    with (
        patch("pycognito.aws_srp.AWSSRP.authenticate_user", return_value=tokens),
        _own_fetch_forbidden(),
    ):
        assert await client.async_authenticate() is True

    result = tokens["AuthenticationResult"]
    assert client._token_data == {
        "access_token": result["AccessToken"],
        "refresh_token": "refresh",
        "id_token": result["IdToken"],
    }


async def test_tokens_signed_with_another_key_are_still_refused(
    hass: HomeAssistant, aioclient_mock, keys: dict, other_key: rsa.RSAPrivateKey
) -> None:
    """Handing over the keys must not switch the check off."""
    aioclient_mock.get(KEYS_URL, json=keys)
    client = _client(hass)

    with (
        patch(
            "pycognito.aws_srp.AWSSRP.authenticate_user",
            return_value=_tokens(other_key),
        ),
        _own_fetch_forbidden(),
        pytest.raises(HarviaConnectionError, match="could not be verified"),
    ):
        await client.async_authenticate()
    assert client._token_data is None


@pytest.mark.parametrize(
    "answer",
    [
        {"exc": TimeoutError()},
        {"exc": aiohttp.ClientConnectionError("no route")},
        {"status": 503, "text": "Service Unavailable"},
        {"text": "<html>not the keys</html>"},
        {"json": {"message": "something else"}},
        {"json": {"keys": []}},
        {"json": {"keys": "none"}},
        {"json": ["keys"]},
    ],
    ids=[
        "timeout",
        "no connection",
        "server error",
        "not JSON",
        "no keys in the answer",
        "empty key list",
        "keys are not a list",
        "answer is not an object",
    ],
)
async def test_pycognito_fetches_the_keys_itself_when_the_preload_fails(
    hass: HomeAssistant,
    aioclient_mock,
    keys: dict,
    pool_key: rsa.RSAPrivateKey,
    answer: dict,
) -> None:
    """The login then works as it did before, only without the shortcut."""
    aioclient_mock.get(KEYS_URL, **answer)
    client = _client(hass)
    cognito = await client._async_get_cognito_client()
    assert cognito.pool_jwk is None

    own_fetch = MagicMock()
    own_fetch.return_value.json.return_value = keys
    tokens = _tokens(pool_key)
    with (
        patch("pycognito.aws_srp.AWSSRP.authenticate_user", return_value=tokens),
        patch("pycognito.requests.get", own_fetch),
    ):
        assert await client.async_authenticate() is True

    assert own_fetch.call_count == 1
    assert own_fetch.call_args.args == (KEYS_URL,)
    assert client._token_data["id_token"] == tokens["AuthenticationResult"]["IdToken"]


async def test_keys_from_an_error_answer_are_not_used(
    hass: HomeAssistant, aioclient_mock, keys: dict
) -> None:
    """Whatever a failed request carries, it is not taken for the keys."""
    aioclient_mock.get(KEYS_URL, status=503, json=keys)
    cognito = await _client(hass)._async_get_cognito_client()
    assert cognito.pool_jwk is None


async def test_the_fetch_runs_with_its_time_limit(
    hass: HomeAssistant, keys: dict
) -> None:
    """Without it a login server that never answers would hold up the login."""
    response = MagicMock()
    response.json = AsyncMock(return_value=keys)
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=response)
    session.get.return_value.__aexit__ = AsyncMock(return_value=False)

    with patch(
        "custom_components.harvia_sauna.api.async_get_clientsession",
        return_value=session,
    ):
        cognito = await _client(hass)._async_get_cognito_client()

    session.get.assert_called_once_with(KEYS_URL, timeout=COGNITO_KEYS_TIMEOUT)
    assert cognito.pool_jwk == keys


async def test_the_client_is_handed_out_only_with_its_keys(
    hass: HomeAssistant, keys: dict
) -> None:
    """While the keys are on their way, nobody gets the half-finished client."""
    client = _client(hass)
    reached = asyncio.Event()
    release = asyncio.Event()

    async def _slow_preload(cognito) -> None:
        reached.set()
        await release.wait()
        cognito.pool_jwk = keys

    with patch.object(client, "_async_preload_signing_keys", _slow_preload):
        task = hass.async_create_task(client._async_get_cognito_client())
        await reached.wait()
        assert client._cognito is None
        release.set()
        cognito = await task

    assert client._cognito is cognito
    assert cognito.pool_jwk == keys
    assert await client._async_get_cognito_client() is cognito


async def test_the_debug_log_says_how_long_the_login_took(
    hass: HomeAssistant,
    aioclient_mock,
    keys: dict,
    pool_key: rsa.RSAPrivateKey,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A slow login can then be told apart from a slow start of the rest."""
    aioclient_mock.get(KEYS_URL, json=keys)
    client = _client(hass)
    tokens = _tokens(pool_key)
    clock = [100.0]
    build_client = client._async_get_cognito_client

    async def _client_after_2_5_s():
        clock[0] += 2.5
        return await build_client()

    def _login_after_31_5_s(*args, **kwargs) -> dict:
        clock[0] += 31.5
        return tokens

    with (
        caplog.at_level(logging.DEBUG, logger="custom_components.harvia_sauna.api"),
        patch.object(client, "_async_get_cognito_client", _client_after_2_5_s),
        patch(
            "pycognito.aws_srp.AWSSRP.authenticate_user",
            side_effect=_login_after_31_5_s,
        ),
        # Only the clock the API client reads, not the one of the event loop
        patch(
            "custom_components.harvia_sauna.api.time",
            MagicMock(monotonic=lambda: clock[0], time=time.time),
        ),
    ):
        await client.async_authenticate()

    assert (
        "MyHarvia authentication successful (preparation 2.5 s, login 31.5 s)"
        in caplog.text
    )
