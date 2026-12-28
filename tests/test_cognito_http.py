"""The Xenio login goes through Home Assistant's HTTP client (issue #30).

pycognito makes a login through a boto3 client, and boto3 waits for every
address of the login server that does not answer before it tries the next:
30 s with three dead IPv6 addresses in front, at every start and at every
renewal of the tokens. Home Assistant's HTTP client moves on after a quarter
of a second. pycognito now gets a client that sends the same requests with
it. These tests hold the requests against the ones botocore builds, and run
a whole login and a renewal through the real pycognito against a stand-in
for the login server.
"""
import asyncio
import json
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import boto3
import botocore.exceptions
import jwt
import pytest
from botocore import UNSIGNED
from botocore.awsrequest import AWSResponse
from botocore.config import Config
from cryptography.hazmat.primitives.asymmetric import rsa
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.harvia_sauna import cognito_http
from custom_components.harvia_sauna.api import HarviaApiClient
from custom_components.harvia_sauna.cognito_http import (
    COGNITO_CALL_LIMIT_SEC,
    COGNITO_MAX_ATTEMPTS,
    COGNITO_TIMEOUT,
    CognitoHttpClient,
    CognitoHttpSession,
)
from custom_components.harvia_sauna.const import (
    API_PROVIDER_MYHARVIA,
    CONF_API_PROVIDER,
    DOMAIN,
)
from custom_components.harvia_sauna.errors import HarviaAuthError, HarviaConnectionError

POOL_ID = "eu-west-1_AbCdEfGhI"
CLIENT_ID = "c" * 26
ENDPOINTS = {"users": {"userPoolId": POOL_ID, "clientId": CLIENT_ID}}
LOGIN_URL = "https://cognito-idp.eu-west-1.amazonaws.com/"
POOL_URL = f"{LOGIN_URL}{POOL_ID}"
KEYS_URL = f"{POOL_URL}/.well-known/jwks.json"
KEY_ID = "key-1"

SRP_LOGIN = {
    "AuthFlow": "USER_SRP_AUTH",
    "AuthParameters": {"USERNAME": "jürgen@example.com", "SRP_A": "ab" * 64},
    "ClientId": CLIENT_ID,
}
RENEWAL = {
    "ClientId": CLIENT_ID,
    "AuthFlow": "REFRESH_TOKEN_AUTH",
    "AuthParameters": {"REFRESH_TOKEN": "refresh"},
}
PROOF = {
    "ClientId": CLIENT_ID,
    "ChallengeName": "PASSWORD_VERIFIER",
    "ChallengeResponses": {
        "TIMESTAMP": "Fri Dec 25 10:00:00 UTC 2026",
        "USERNAME": "user-id",
        "PASSWORD_CLAIM_SECRET_BLOCK": "c2VjcmV0",
        "PASSWORD_CLAIM_SIGNATURE": "c2lnbmF0dXJl",
    },
    "ClientMetadata": {"key": "value"},
}
CHALLENGE = {
    "ChallengeName": "PASSWORD_VERIFIER",
    "ChallengeParameters": {
        "USER_ID_FOR_SRP": "user-id",
        "USERNAME": "user-id",
        "SALT": "ab" * 16,
        "SRP_B": "cd" * 128,
        "SECRET_BLOCK": "c2VjcmV0",
    },
}


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """The second attempt follows at once in the tests."""
    monkeypatch.setattr(cognito_http, "COGNITO_RETRY_PAUSE_SEC", 0)


@pytest.fixture(scope="module")
def pool_key() -> rsa.RSAPrivateKey:
    """Stands in for the key the user pool signs its tokens with."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def keys(pool_key: rsa.RSAPrivateKey) -> dict:
    public = jwt.algorithms.RSAAlgorithm.to_jwk(pool_key.public_key(), as_dict=True)
    return {"keys": [{**public, "kid": KEY_ID, "alg": "RS256", "use": "sig"}]}


def _tokens(key: rsa.RSAPrivateKey, valid_for: int = 3600, **extra: str) -> dict:
    """What the login server answers to a successful login or renewal."""
    expires = int(time.time()) + valid_for
    access = {"iss": POOL_URL, "exp": expires, "token_use": "access", **extra}
    identity = {
        "iss": POOL_URL,
        "exp": expires,
        "token_use": "id",
        "aud": CLIENT_ID,
        **extra,
    }
    return {
        "AuthenticationResult": {
            "AccessToken": jwt.encode(access, key, "RS256", headers={"kid": KEY_ID}),
            "IdToken": jwt.encode(identity, key, "RS256", headers={"kid": KEY_ID}),
            "ExpiresIn": valid_for,
            "TokenType": "Bearer",
        }
    }


def _error(code: str, message: str = "") -> tuple[int, dict]:
    return 400, {"__type": code, "message": message}


def _server(aioclient_mock, *answers) -> None:
    """Stand in for the login server: one answer per request, in this order.

    An answer is a dict (HTTP 200), a (status, body) pair or an exception.
    """
    waiting = list(answers)

    async def _answer(method, url, data):
        answer = waiting.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return AiohttpClientMockResponse(method, url, status=status, response=raw)

    aioclient_mock.post(LOGIN_URL, side_effect=_answer)


def _sent(aioclient_mock) -> list[tuple[str, dict]]:
    """(operation, body) of every request that reached the login server."""
    return [
        (headers["X-Amz-Target"].rsplit(".", 1)[1], json.loads(data))
        for method, url, data, headers in aioclient_mock.mock_calls
        if str(url) == LOGIN_URL
    ]


def _login_client(hass: HomeAssistant) -> CognitoHttpClient:
    return CognitoHttpSession(hass).client("cognito-idp", region_name="eu-west-1")


def _api(hass: HomeAssistant) -> HarviaApiClient:
    client = HarviaApiClient(hass, "user@example.com", "secret")
    client.async_get_endpoints = AsyncMock(return_value=ENDPOINTS)
    return client


def _no_boto3_and_no_requests():
    """Neither library may open a connection of its own."""
    return (
        patch("boto3.client", side_effect=AssertionError("a boto3 client was built")),
        patch("pycognito.requests.get", side_effect=AssertionError("requests was used")),
    )


# --- the requests are the ones boto3 sends ---------------------------------


def _what_botocore_sends(method_name: str, params: dict):
    """Let the real botocore build the request, and stop it before it is sent."""
    client = boto3.client(
        "cognito-idp",
        region_name="eu-west-1",
        config=Config(signature_version=UNSIGNED),
    )
    seen = []

    def _stop(request, **kwargs):
        seen.append(request)
        raw = MagicMock()
        raw.stream.return_value = iter([b"{}"])
        return AWSResponse(request.url, 200, {}, raw)

    client.meta.events.register("before-send.cognito-idp.*", _stop)
    getattr(client, method_name)(**params)
    return seen[0]


@pytest.mark.parametrize(
    ("method_name", "params"),
    [
        ("initiate_auth", SRP_LOGIN),
        ("initiate_auth", RENEWAL),
        ("respond_to_auth_challenge", PROOF),
    ],
    ids=["login", "renewal", "proof of the password"],
)
async def test_the_request_is_the_one_boto3_sends(
    hass: HomeAssistant, aioclient_mock, method_name: str, params: dict
) -> None:
    """Same address, same two headers, the same bytes in the body."""
    theirs = await hass.async_add_executor_job(_what_botocore_sends, method_name, params)
    _server(aioclient_mock, {"ok": True})

    await hass.async_add_executor_job(
        lambda: getattr(_login_client(hass), method_name)(**params)
    )

    method, url, data, headers = aioclient_mock.mock_calls[0]
    assert method.upper() == theirs.method == "POST"
    assert str(url) == theirs.url == LOGIN_URL
    assert data.encode() == theirs.body
    assert headers == {
        name: theirs.headers[name].decode()
        for name in ("X-Amz-Target", "Content-Type")
    }


def test_the_login_server_of_the_region_is_asked(hass: HomeAssistant) -> None:
    """pycognito passes the region and whatever else boto3 would take."""
    client = CognitoHttpSession(hass).client(
        "cognito-idp", region_name="eu-north-1", config=object()
    )
    assert client._url == "https://cognito-idp.eu-north-1.amazonaws.com/"


# --- the answers come back as from boto3 ------------------------------------


async def test_a_good_answer_comes_back_as_from_boto3(
    hass: HomeAssistant, aioclient_mock
) -> None:
    _server(aioclient_mock, CHALLENGE)
    answer = await hass.async_add_executor_job(
        lambda: _login_client(hass).initiate_auth(**SRP_LOGIN)
    )
    assert answer == {**CHALLENGE, "ResponseMetadata": {"HTTPStatusCode": 200}}


@pytest.mark.parametrize(
    ("status", "body", "code", "message"),
    [
        (
            400,
            {"__type": "NotAuthorizedException", "message": "Incorrect username or password."},
            "NotAuthorizedException",
            "Incorrect username or password.",
        ),
        (
            400,
            {"__type": "com.amazonaws.cognito#UserNotFoundException", "Message": "Gone."},
            "UserNotFoundException",
            "Gone.",
        ),
        (400, {"__type": "ForbiddenException:http://x/", "message": "No."}, "ForbiddenException", "No."),
        (403, b"<html>blocked</html>", "403", ""),
        (400, ["not", "an", "object"], "400", ""),
        (400, {"message": "no type"}, "400", "no type"),
    ],
    ids=["plain", "with namespace", "with address", "not JSON", "not an object", "no type"],
)
async def test_an_error_is_the_one_boto3_would_raise(
    hass: HomeAssistant, aioclient_mock, status: int, body, code: str, message: str
) -> None:
    """The rest of the integration reads the code to tell a wrong password."""
    _server(aioclient_mock, (status, body))

    with pytest.raises(botocore.exceptions.ClientError) as raised:
        await hass.async_add_executor_job(
            lambda: _login_client(hass).initiate_auth(**SRP_LOGIN)
        )

    error = raised.value
    assert error.response["Error"] == {"Code": code, "Message": message}
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status
    assert error.operation_name == "InitiateAuth"
    assert str(error) == (
        f"An error occurred ({code}) when calling the InitiateAuth operation: {message}"
    )
    assert len(aioclient_mock.mock_calls) == 1


@pytest.mark.parametrize(
    "answer",
    [(200, b"<html>not the answer</html>"), (200, ["not", "an", "object"])],
    ids=["not JSON", "not an object"],
)
async def test_a_good_status_with_a_useless_answer_is_an_error(
    hass: HomeAssistant, aioclient_mock, answer
) -> None:
    _server(aioclient_mock, answer)
    with pytest.raises(ValueError):
        await hass.async_add_executor_job(
            lambda: _login_client(hass).initiate_auth(**SRP_LOGIN)
        )


# --- a passing failure is tried once more ------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError(),
        aiohttp.ClientConnectionError("reset"),
        aiohttp.ClientPayloadError("cut off"),
        (500, b""),
        (502, b"<html>bad gateway</html>"),
        (503, {"message": "busy"}),
        (504, b""),
        (429, b""),
        _error("TooManyRequestsException", "Rate exceeded"),
        _error("ThrottlingException"),
    ],
    ids=[
        "timeout",
        "connection lost",
        "answer cut off",
        "500",
        "502",
        "503",
        "504",
        "429",
        "too many requests",
        "throttled",
    ],
)
async def test_a_passing_failure_is_tried_once_more(
    hass: HomeAssistant, aioclient_mock, failure
) -> None:
    _server(aioclient_mock, failure, CHALLENGE)
    answer = await hass.async_add_executor_job(
        lambda: _login_client(hass).initiate_auth(**SRP_LOGIN)
    )
    assert answer["ChallengeName"] == "PASSWORD_VERIFIER"
    assert [body for _, body in _sent(aioclient_mock)] == [SRP_LOGIN, SRP_LOGIN]


@pytest.mark.parametrize(
    ("failure", "raised"),
    [
        (TimeoutError(), TimeoutError),
        (aiohttp.ClientConnectionError("reset"), aiohttp.ClientConnectionError),
        ((503, b""), botocore.exceptions.ClientError),
        (_error("TooManyRequestsException"), botocore.exceptions.ClientError),
    ],
    ids=["timeout", "connection lost", "503", "too many requests"],
)
async def test_after_the_second_failure_it_gives_up(
    hass: HomeAssistant, aioclient_mock, failure, raised
) -> None:
    assert COGNITO_MAX_ATTEMPTS == 2
    _server(aioclient_mock, failure, failure, CHALLENGE)
    with pytest.raises(raised):
        await hass.async_add_executor_job(
            lambda: _login_client(hass).initiate_auth(**SRP_LOGIN)
        )
    assert len(aioclient_mock.mock_calls) == 2


@pytest.mark.parametrize(
    "code",
    [
        "NotAuthorizedException",
        "UserNotFoundException",
        "InvalidParameterException",
        "ResourceNotFoundException",
    ],
)
async def test_a_refusal_is_not_tried_again(
    hass: HomeAssistant, aioclient_mock, code: str
) -> None:
    """A wrong password sent twice only counts twice against the account."""
    _server(aioclient_mock, _error(code), CHALLENGE)
    with pytest.raises(botocore.exceptions.ClientError):
        await hass.async_add_executor_job(
            lambda: _login_client(hass).initiate_auth(**SRP_LOGIN)
        )
    assert len(aioclient_mock.mock_calls) == 1


async def test_the_second_attempt_waits_a_moment(
    hass: HomeAssistant, aioclient_mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cognito_http, "COGNITO_RETRY_PAUSE_SEC", 1)
    pauses = []

    async def _pause(seconds: float) -> None:
        pauses.append(seconds)

    _server(aioclient_mock, (503, b""), CHALLENGE)
    with patch.object(cognito_http.asyncio, "sleep", _pause):
        await _login_client(hass).async_call("InitiateAuth", SRP_LOGIN)
    assert pauses == [1]


# --- time limits --------------------------------------------------------------


def test_the_limits() -> None:
    """10 s to get a connection, all addresses together; 60 s for the answer."""
    assert COGNITO_TIMEOUT.connect == 10
    assert COGNITO_TIMEOUT.sock_read == 60
    assert COGNITO_TIMEOUT.total == 75
    # The asking thread outlasts both attempts
    assert COGNITO_CALL_LIMIT_SEC > COGNITO_MAX_ATTEMPTS * COGNITO_TIMEOUT.total


async def test_every_request_runs_with_the_limits(hass: HomeAssistant) -> None:
    response = MagicMock(status=200)
    response.read = AsyncMock(return_value=b"{}")
    session = MagicMock()
    session.post.return_value.__aenter__ = AsyncMock(return_value=response)
    session.post.return_value.__aexit__ = AsyncMock(return_value=False)

    with patch.object(cognito_http, "async_get_clientsession", return_value=session):
        await _login_client(hass).async_call("InitiateAuth", SRP_LOGIN)

    assert session.post.call_args.kwargs["timeout"] is COGNITO_TIMEOUT


# --- between the worker thread and the event loop --------------------------


async def test_a_call_from_the_event_loop_is_refused(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """It would wait for the event loop it is blocking."""
    _server(aioclient_mock, CHALLENGE)
    with pytest.raises(RuntimeError, match="event loop"):
        _login_client(hass).initiate_auth(**SRP_LOGIN)
    assert len(aioclient_mock.mock_calls) == 0


async def test_the_asking_thread_does_not_wait_for_ever(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the event loop never answers, the thread gives up and withdraws the call."""
    monkeypatch.setattr(cognito_http, "COGNITO_CALL_LIMIT_SEC", 0.05)
    client = _login_client(hass)
    started = asyncio.Event()
    withdrawn = asyncio.Event()

    async def _never(operation: str, params: dict) -> dict:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            withdrawn.set()

    with (
        patch.object(client, "async_call", _never),
        pytest.raises(TimeoutError),
    ):
        await hass.async_add_executor_job(lambda: client.initiate_auth(**SRP_LOGIN))

    assert started.is_set()
    await asyncio.wait_for(withdrawn.wait(), 1)


async def test_a_closed_event_loop_is_an_error_not_a_hang(hass: HomeAssistant) -> None:
    """And the call that could not be handed over is closed, not left behind."""
    client = _login_client(hass)
    call = MagicMock()
    with (
        patch.object(client, "async_call", MagicMock(return_value=call)),
        patch.object(
            cognito_http.asyncio,
            "run_coroutine_threadsafe",
            side_effect=RuntimeError("Event loop is closed"),
        ),
        pytest.raises(RuntimeError, match="closed"),
    ):
        await hass.async_add_executor_job(lambda: client.initiate_auth(**SRP_LOGIN))
    call.close.assert_called_once_with()


# --- the whole way, with the real pycognito ----------------------------------


async def test_pycognito_gets_this_client_and_no_boto3_client(
    hass: HomeAssistant, aioclient_mock, keys: dict
) -> None:
    aioclient_mock.get(KEYS_URL, json=keys)
    no_boto3, no_requests = _no_boto3_and_no_requests()
    with no_boto3, no_requests:
        cognito = await _api(hass)._async_get_cognito_client()

    assert isinstance(cognito.client, CognitoHttpClient)
    assert cognito.client._url == LOGIN_URL
    assert cognito.user_pool_id == POOL_ID
    assert cognito.client_id == CLIENT_ID
    assert cognito.username == "user@example.com"
    assert cognito.user_pool_region == "eu-west-1"


async def test_the_client_is_built_once_and_reused(
    hass: HomeAssistant, aioclient_mock, keys: dict
) -> None:
    aioclient_mock.get(KEYS_URL, json=keys)
    client = _api(hass)
    cognito = await client._async_get_cognito_client()
    assert await client._async_get_cognito_client() is cognito
    assert len(aioclient_mock.mock_calls) == 1  # the keys, once


async def test_a_whole_login(
    hass: HomeAssistant, aioclient_mock, keys: dict, pool_key: rsa.RSAPrivateKey
) -> None:
    """Real pycognito: SRP calculation, both requests, check of the tokens."""
    aioclient_mock.get(KEYS_URL, json=keys)
    tokens = _tokens(pool_key)
    tokens["AuthenticationResult"]["RefreshToken"] = "refresh"
    _server(aioclient_mock, CHALLENGE, tokens)
    client = _api(hass)

    no_boto3, no_requests = _no_boto3_and_no_requests()
    with no_boto3, no_requests:
        assert await client.async_authenticate() is True

    (first, login), (second, proof) = _sent(aioclient_mock)
    assert first == "InitiateAuth"
    assert login["AuthFlow"] == "USER_SRP_AUTH"
    assert login["ClientId"] == CLIENT_ID
    assert login["AuthParameters"]["USERNAME"] == "user@example.com"
    assert int(login["AuthParameters"]["SRP_A"], 16) > 0
    assert second == "RespondToAuthChallenge"
    assert proof["ClientId"] == CLIENT_ID
    assert proof["ChallengeName"] == "PASSWORD_VERIFIER"
    assert set(proof["ChallengeResponses"]) == {
        "TIMESTAMP",
        "USERNAME",
        "PASSWORD_CLAIM_SECRET_BLOCK",
        "PASSWORD_CLAIM_SIGNATURE",
    }
    assert proof["ChallengeResponses"]["USERNAME"] == "user-id"
    assert proof["ChallengeResponses"]["PASSWORD_CLAIM_SECRET_BLOCK"] == "c2VjcmV0"

    result = tokens["AuthenticationResult"]
    assert client._token_data == {
        "access_token": result["AccessToken"],
        "refresh_token": "refresh",
        "id_token": result["IdToken"],
    }


async def test_a_renewal(
    hass: HomeAssistant, aioclient_mock, keys: dict, pool_key: rsa.RSAPrivateKey
) -> None:
    """Tokens about to expire are renewed with the same client."""
    aioclient_mock.get(KEYS_URL, json=keys)
    first = _tokens(pool_key, valid_for=60, jti="first")
    first["AuthenticationResult"]["RefreshToken"] = "refresh"
    renewed = _tokens(pool_key, jti="renewed")
    _server(aioclient_mock, CHALLENGE, first, renewed)
    client = _api(hass)

    no_boto3, no_requests = _no_boto3_and_no_requests()
    with no_boto3, no_requests:
        await client.async_authenticate()
        assert await client.async_get_id_token() == renewed["AuthenticationResult"]["IdToken"]

    operation, renewal = _sent(aioclient_mock)[2]
    assert operation == "InitiateAuth"
    assert renewal == RENEWAL
    assert client._token_data == {
        "access_token": renewed["AuthenticationResult"]["AccessToken"],
        "refresh_token": "refresh",
        "id_token": renewed["AuthenticationResult"]["IdToken"],
    }
    assert len(aioclient_mock.mock_calls) == 4  # the keys, login, proof, renewal


async def test_a_renewal_is_counted_and_written_to_the_log(
    hass: HomeAssistant,
    aioclient_mock,
    keys: dict,
    pool_key: rsa.RSAPrivateKey,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A renewal that worked left no trace, so nobody could tell whether one
    had happened (#30)."""
    aioclient_mock.get(KEYS_URL, json=keys)
    now = int(time.time())
    first = _tokens(pool_key, valid_for=60, jti="first", iat=now)
    first["AuthenticationResult"]["RefreshToken"] = "refresh"
    renewed = _tokens(pool_key, valid_for=1800, jti="renewed", iat=now)
    _server(aioclient_mock, CHALLENGE, first, renewed)
    client = _api(hass)

    before = client.login_status()
    assert before["logins"] == before["renewals"] == before["failed_renewals"] == 0
    assert before["token_expires_at"] is None
    assert before["last_renewal_at"] is None

    await client.async_authenticate()
    status = client.login_status()
    assert (status["logins"], status["renewals"]) == (1, 0)
    assert status["token_lifetime_s"] == 60

    with caplog.at_level(logging.DEBUG, logger="custom_components.harvia_sauna.api"):
        await client.async_get_id_token()
        await client.async_get_id_token()  # nothing is due: not another one
    lines = [r.getMessage() for r in caplog.records if "renewed" in r.getMessage()]
    assert lines == ["MyHarvia tokens renewed, the new ones are valid for 30 min"]

    status = client.login_status()
    assert status["logins"] == 1
    assert status["renewals"] == 1
    assert status["failed_renewals"] == 0
    assert status["token_lifetime_s"] == 1800
    assert status["last_renewal_at"] is not None
    assert status["token_expires_at"].startswith("20")
    # Times and counts only
    told = json.dumps(status)
    for answer in (first, renewed):
        for name in ("AccessToken", "IdToken"):
            assert answer["AuthenticationResult"][name] not in told
    assert "refresh" not in told


async def test_a_failed_renewal_is_counted_and_followed_by_a_login(
    hass: HomeAssistant, aioclient_mock, keys: dict, pool_key: rsa.RSAPrivateKey
) -> None:
    aioclient_mock.get(KEYS_URL, json=keys)
    first = _tokens(pool_key, valid_for=60, jti="first")
    first["AuthenticationResult"]["RefreshToken"] = "refresh"
    second = _tokens(pool_key, jti="second")
    second["AuthenticationResult"]["RefreshToken"] = "refresh"
    _server(
        aioclient_mock,
        CHALLENGE, first,
        _error("NotAuthorizedException", "Refresh Token has expired"),
        CHALLENGE, second,
    )
    client = _api(hass)

    await client.async_authenticate()
    assert await client.async_get_id_token() == second["AuthenticationResult"]["IdToken"]

    status = client.login_status()
    assert status["logins"] == 2
    assert status["renewals"] == 0
    assert status["failed_renewals"] == 1
    assert status["last_renewal_at"] is None
    # These stand-in tokens carry no "iat": what is not known is not made up
    assert status["token_lifetime_s"] is None
    assert status["token_expires_at"] is not None


# --- callers that come together (#30) ---------------------------------------


def _slow_server(aioclient_mock, pool_key: rsa.RSAPrivateKey, first_valid_for: int) -> None:
    """A login server that answers by what is asked, after a moment.

    The moment is what lets a second caller in: the real server takes a few
    tenths of a second. The first login gets tokens valid for
    first_valid_for seconds, everything after it tokens valid for an hour.
    """
    issued = 0

    async def _answer(method, url, data):
        nonlocal issued
        await asyncio.sleep(0.05)
        asked = json.loads(data)
        if asked.get("AuthFlow") == "USER_SRP_AUTH":
            body = CHALLENGE
        else:
            issued += 1
            body = _tokens(
                pool_key,
                valid_for=first_valid_for if issued == 1 else 3600,
                jti=f"tokens-{issued}",
            )
            if asked.get("AuthFlow") != "REFRESH_TOKEN_AUTH":
                body["AuthenticationResult"]["RefreshToken"] = "refresh"
        return AiohttpClientMockResponse(
            method, url, status=200, response=json.dumps(body).encode()
        )

    aioclient_mock.post(LOGIN_URL, side_effect=_answer)


async def test_two_callers_at_once_renew_only_once(
    hass: HomeAssistant, aioclient_mock, keys: dict, pool_key: rsa.RSAPrivateKey
) -> None:
    """A diagnostics file of #30 showed one login and two renewals where one
    was due: two callers had found the tokens due at the same moment."""
    aioclient_mock.get(KEYS_URL, json=keys)
    _slow_server(aioclient_mock, pool_key, first_valid_for=60)
    client = _api(hass)
    await client.async_authenticate()

    async with asyncio.timeout(10):
        got = await asyncio.gather(
            client.async_get_id_token(),
            client.async_get_id_token(),
            client.async_get_id_token(),
        )

    renewals = [
        body for _, body in _sent(aioclient_mock)
        if body.get("AuthFlow") == "REFRESH_TOKEN_AUTH"
    ]
    assert len(renewals) == 1
    status = client.login_status()
    assert (status["logins"], status["renewals"], status["failed_renewals"]) == (1, 1, 0)
    # All three got the renewed token, none the one that was about to expire
    assert set(got) == {client._token_data["id_token"]}
    assert jwt.decode(got[0], options={"verify_signature": False})["jti"] == "tokens-2"


async def test_two_callers_at_once_log_in_only_once(
    hass: HomeAssistant, aioclient_mock, keys: dict, pool_key: rsa.RSAPrivateKey
) -> None:
    """After the tokens were dropped, the first caller logs in and the others
    use that login."""
    aioclient_mock.get(KEYS_URL, json=keys)
    _slow_server(aioclient_mock, pool_key, first_valid_for=3600)
    client = _api(hass)
    await client.async_authenticate()
    client.invalidate_tokens()

    async with asyncio.timeout(10):
        got = await asyncio.gather(
            client.async_get_id_token(),
            client.async_get_id_token(),
            client.async_get_id_token(),
        )

    logins = [
        body for _, body in _sent(aioclient_mock)
        if body.get("AuthFlow") == "USER_SRP_AUTH"
    ]
    assert len(logins) == 2  # the one of the start and one after the drop
    status = client.login_status()
    assert (status["logins"], status["renewals"], status["failed_renewals"]) == (2, 0, 0)
    assert set(got) == {client._token_data["id_token"]}
    assert jwt.decode(got[0], options={"verify_signature": False})["jti"] == "tokens-2"


async def test_a_login_that_fails_does_not_keep_the_others_out(
    hass: HomeAssistant, aioclient_mock, keys: dict, pool_key: rsa.RSAPrivateKey
) -> None:
    """Whoever waits behind a caller that failed gets a turn of its own."""
    aioclient_mock.get(KEYS_URL, json=keys)
    tokens = _tokens(pool_key, jti="after the failure")
    tokens["AuthenticationResult"]["RefreshToken"] = "refresh"
    _server(
        aioclient_mock,
        _error("InternalErrorException"),
        CHALLENGE, tokens,
    )
    client = _api(hass)

    async with asyncio.timeout(10):
        with pytest.raises(HarviaConnectionError):
            await client.async_get_id_token()
        assert await client.async_get_id_token() == tokens["AuthenticationResult"]["IdToken"]
    assert client.login_status()["logins"] == 1


async def test_a_wrong_password_asks_for_the_credentials(
    hass: HomeAssistant, aioclient_mock, keys: dict
) -> None:
    aioclient_mock.get(KEYS_URL, json=keys)
    _server(
        aioclient_mock,
        CHALLENGE,
        _error("NotAuthorizedException", "Incorrect username or password."),
    )
    with pytest.raises(HarviaAuthError, match="Incorrect username or password"):
        await _api(hass).async_authenticate()
    assert len(_sent(aioclient_mock)) == 2


@pytest.mark.parametrize(
    "answers",
    [
        (TimeoutError(), TimeoutError()),
        (aiohttp.ClientConnectionError("no route"),) * 2,
        ((503, b""), (503, b"")),
        (_error("TooManyRequestsException"),) * 2,
        (CHALLENGE, TimeoutError(), TimeoutError()),
    ],
    ids=[
        "timeout",
        "no connection",
        "server error",
        "too many requests",
        "timeout at the second step",
    ],
)
async def test_a_login_server_out_of_reach_is_a_connection_error(
    hass: HomeAssistant, aioclient_mock, keys: dict, answers
) -> None:
    """Not a wrong password: Home Assistant tries again later, no new login dialog."""
    aioclient_mock.get(KEYS_URL, json=keys)
    _server(aioclient_mock, *answers)
    client = _api(hass)
    with pytest.raises(HarviaConnectionError):
        await client.async_authenticate()
    assert client._token_data is None


@pytest.mark.parametrize(
    "failure",
    [TimeoutError(), aiohttp.ClientConnectionError("no route")],
    ids=["timeout", "no connection"],
)
async def test_the_setup_dialog_ends_with_cannot_connect(
    hass: HomeAssistant, aioclient_mock, keys: dict, failure: Exception
) -> None:
    """The whole way: dialog, API client, pycognito, this client, both attempts."""
    aioclient_mock.get(KEYS_URL, json=keys)
    _server(aioclient_mock, failure, failure)

    with patch.object(
        HarviaApiClient, "async_get_endpoints", AsyncMock(return_value=ENDPOINTS)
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
    assert len(_sent(aioclient_mock)) == 2


async def test_the_setup_dialog_reports_a_wrong_password(
    hass: HomeAssistant, aioclient_mock, keys: dict
) -> None:
    aioclient_mock.get(KEYS_URL, json=keys)
    _server(
        aioclient_mock,
        CHALLENGE,
        _error("NotAuthorizedException", "Incorrect username or password."),
    )

    with patch.object(
        HarviaApiClient, "async_get_endpoints", AsyncMock(return_value=ENDPOINTS)
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_API_PROVIDER: API_PROVIDER_MYHARVIA,
                CONF_USERNAME: "user@example.com",
                CONF_PASSWORD: "wrong",
            },
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_auth"}
