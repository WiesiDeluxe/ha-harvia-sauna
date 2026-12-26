"""The calls of a Cognito login, sent with Home Assistant's HTTP client.

pycognito makes a login through a boto3 client, and boto3 opens its own
connections. It tries the addresses of the login server one after the other
and waits for each: on a network that hands out IPv6 addresses it cannot
reach, three dead addresses came before the first working one. That was three
and a half minutes at boto3's defaults and still 30 s with a limit of 10 s per
address (issue #30), at every start and again whenever the tokens were
renewed, because the login server closes an unused connection within a
minute.

Home Assistant's HTTP client starts the next address a quarter of a second
after the previous one and takes whichever answers first. pycognito only ever
calls two methods of its client for a login and a renewal, so this module
gives it an object with those two methods. The requests are the ones boto3
sends, byte for byte; the SRP calculation and the check of the tokens stay
with pycognito.

Not building a boto3 client also ends its search for AWS credentials, which
asked an address that only exists inside Amazon's cloud and took one to two
seconds at every start.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any

import aiohttp
import botocore.exceptions
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

# Opening the connection: 10 s for all addresses together ("connect"; with
# "sock_connect" aiohttp would start over with the remaining addresses after
# each timeout, 30 s and more where none answers). The time the server gets to
# answer is the 60 s boto3 allowed: nobody has reported a problem there, and a
# slow login is better than a failed one.
COGNITO_CONNECT_TIMEOUT_SEC = 10
COGNITO_READ_TIMEOUT_SEC = 60
COGNITO_TIMEOUT = aiohttp.ClientTimeout(
    total=COGNITO_CONNECT_TIMEOUT_SEC + COGNITO_READ_TIMEOUT_SEC + 5,
    connect=COGNITO_CONNECT_TIMEOUT_SEC,
    sock_read=COGNITO_READ_TIMEOUT_SEC,
)

# As with boto3 before: a call that fails for a passing reason is made once
# more, anything else is reported at once.
COGNITO_MAX_ATTEMPTS = 2
COGNITO_RETRY_PAUSE_SEC = 1
_PASSING_STATUS = frozenset({429, 500, 502, 503, 504})
_PASSING_CODES = frozenset({
    "Throttling",
    "ThrottlingException",
    "ThrottledException",
    "RequestThrottledException",
    "TooManyRequestsException",
})

# How long the thread that asked waits for the event loop: both attempts, the
# pause between them and some room. Without it a call during a shutdown could
# hold its thread for ever.
COGNITO_CALL_LIMIT_SEC = (
    COGNITO_MAX_ATTEMPTS * COGNITO_TIMEOUT.total + COGNITO_RETRY_PAUSE_SEC + 9
)

_TARGET = "AWSCognitoIdentityProviderService."
_CONTENT_TYPE = "application/x-amz-json-1.1"


class CognitoHttpClient:
    """Stands in for the boto3 client pycognito expects.

    pycognito calls it from a worker thread, the request itself runs in the
    event loop.
    """

    def __init__(self, hass: HomeAssistant, region: str) -> None:
        self._hass = hass
        self._url = f"https://cognito-idp.{region}.amazonaws.com/"

    def initiate_auth(self, **params: Any) -> dict:
        """First step of a login, and the whole of a token renewal."""
        return self._call("InitiateAuth", params)

    def respond_to_auth_challenge(self, **params: Any) -> dict:
        """Second step of a login: the proof of the password."""
        return self._call("RespondToAuthChallenge", params)

    def _call(self, operation: str, params: dict) -> dict:
        if threading.get_ident() == self._hass.loop_thread_id:
            # Waiting here for the event loop would stop it for good.
            raise RuntimeError("A Cognito call was made from the event loop")
        call = self.async_call(operation, params)
        try:
            future = asyncio.run_coroutine_threadsafe(call, self._hass.loop)
        except RuntimeError:  # the event loop is closed
            call.close()
            raise
        try:
            return future.result(COGNITO_CALL_LIMIT_SEC)
        except TimeoutError:
            future.cancel()
            raise

    async def async_call(self, operation: str, params: dict) -> dict:
        """Send one call, a second time if the first fails for a passing reason."""
        session = async_get_clientsession(self._hass)
        headers = {"X-Amz-Target": _TARGET + operation, "Content-Type": _CONTENT_TYPE}
        body = json.dumps(params)

        for attempt in range(1, COGNITO_MAX_ATTEMPTS + 1):
            last = attempt == COGNITO_MAX_ATTEMPTS
            try:
                async with session.post(
                    self._url, data=body, headers=headers, timeout=COGNITO_TIMEOUT
                ) as response:
                    status = response.status
                    answer = await response.read()
            except (aiohttp.ClientError, TimeoutError) as err:
                if last:
                    raise
                _LOGGER.debug("Cognito %s failed, trying once more: %r", operation, err)
            else:
                if status == 200:
                    result = json.loads(answer)
                    if not isinstance(result, dict):
                        raise ValueError(f"Unexpected answer to {operation}")
                    result.setdefault("ResponseMetadata", {"HTTPStatusCode": status})
                    return result
                error = _client_error(operation, status, answer)
                code = error.response["Error"]["Code"]
                if last or not (status in _PASSING_STATUS or code in _PASSING_CODES):
                    raise error
                _LOGGER.debug("Cognito %s failed, trying once more: %s", operation, code)
            await asyncio.sleep(COGNITO_RETRY_PAUSE_SEC)

        raise AssertionError("unreachable")  # pragma: no cover


class CognitoHttpSession:
    """What pycognito asks for its client, in place of a boto3 session."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    def client(self, service_name: str, region_name: str, **_: Any) -> CognitoHttpClient:
        """Return the client for the login server of that region."""
        return CognitoHttpClient(self._hass, region_name)


def _client_error(
    operation: str, status: int, answer: bytes
) -> botocore.exceptions.ClientError:
    """The error boto3 would have raised for this answer.

    The code is read the way botocore reads it, so the rest of the
    integration tells a wrong password from a passing problem as before.
    """
    try:
        body = json.loads(answer)
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    code = body.get("__type") or str(status)
    code = code.split(":", 1)[0].rsplit("#", 1)[-1]
    message = body.get("message", body.get("Message", ""))
    return botocore.exceptions.ClientError(
        {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        operation,
    )
