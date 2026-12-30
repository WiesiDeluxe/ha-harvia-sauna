"""API client for documented Harvia REST/GraphQL endpoints."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any
from urllib.parse import quote, urlencode

from homeassistant.core import HomeAssistant
from aiohttp import ClientTimeout
from homeassistant.helpers.aiohttp_client import async_get_clientsession

HTTP_TIMEOUT = ClientTimeout(total=30)

from .api_base import HarviaApiClientBase, describe_login
from .const import DEVICE_TYPE_SAUNA_SENSOR
from .errors import (
    HarviaAuthError,
    HarviaConnectionError,
    HarviaLimitError,
    HarviaNotFoundError,
)

_LOGGER = logging.getLogger(__name__)

HARVIA_ENDPOINTS_URL = "https://api.harvia.io/endpoints"


class HarviaIoApiClient(HarviaApiClientBase):
    """Client for Harvia documented REST/GraphQL API."""

    supports_push_updates = True
    # Measured on a Fenix (issue #9): POST /devices/command with
    # ADJUST_DURATION answers HTTP 400 "Command 'ADJUST_DURATION' is not
    # supported for device type 'Fenix'". The shadow has no top-level onTime
    # either - the duration lives in profiles.<n>.duration.
    supports_session_duration = False

    def __init__(self, hass: HomeAssistant, username: str, password: str) -> None:
        """Initialize the API client."""
        self._hass = hass
        self._username = username
        self._password = password
        self._endpoints: dict[str, Any] | None = None
        self._token_data: dict[str, Any] | None = None
        self._token_expires_at: float = 0.0
        # For the diagnostics, see login_status()
        self._token_issued_at: float | None = None
        self._token_lifetime: int | None = None
        self._logins = 0
        self._renewals = 0
        self._failed_renewals = 0
        self._last_renewal: float | None = None
        # One caller at a time, see _async_get_valid_id_token()
        self._token_lock = asyncio.Lock()
        self._user_data: dict[str, Any] | None = None
        self._ws_manager = None
        self._devices: list[dict[str, Any]] = []  # Store device list for receiver selection
        # Raw payload buffers for diagnostics (lets users share a single
        # diagnostics download instead of enabling debug logging)
        self._last_raw_state: dict[str, Any] = {}      # device_id -> raw payload
        self._last_raw_telemetry: dict[str, Any] = {}  # device_id -> raw payload
        self._ignored_device_ids: set[str] = set()

    async def async_authenticate(self) -> bool:
        """Authenticate using REST token endpoint."""
        await self._async_fetch_endpoints()
        await self._async_get_valid_id_token()
        return True

    async def async_get_user_data(self) -> dict:
        """Get user metadata from ID token claims."""
        if self._user_data is not None:
            return self._user_data

        id_token = await self._async_get_valid_id_token()
        claims = _decode_jwt_payload(id_token)
        self._user_data = {
            "email": claims.get("email") or self._username,
            "organizationId": claims.get("custom:organizationId", ""),
            "username": claims.get("cognito:username", ""),
        }
        return self._user_data

    async def async_get_id_token(self) -> str:
        """Return a valid ID token."""
        return await self._async_get_valid_id_token()

    async def async_get_devices(self) -> list[dict[str, Any]]:
        """List devices from REST API."""
        devices: list[dict[str, Any]] = []
        next_token: str | None = None

        try:
            while True:
                params: dict[str, Any] = {"maxResults": 100}
                if next_token:
                    params["nextToken"] = next_token
                data = await self._async_rest_request("device", "GET", "/devices", params=params)
                _LOGGER.debug("Raw devices page response: %s", data)
                device_items = _extract_device_items(data)
                _LOGGER.debug("Extracted %d device items from page", len(device_items))
                for item in device_items:
                    device_id = _extract_device_id(item)
                    if device_id:
                        devices.append({"device_id": device_id, "raw": item})
                next_token = data.get("nextToken")
                if not next_token:
                    break

            if devices:
                _LOGGER.debug("async_get_devices: extracted %d devices (REST)", len(devices))
                self._devices = devices
                return devices

            # Fallback: query GraphQL device list if REST payload shape differs.
            try:
                gql_data = await self._async_graphql_request(
                    "device",
                    (
                        "query ListMyDevices {\n"
                        "  devicesMeList(maxResults: 100) {\n"
                        "    devices {\n"
                        "      deviceId\n"
                        "      type\n"
                        "      via\n"
                        "    }\n"
                        "    nextToken\n"
                        "  }\n"
                        "}\n"
                    ),
                )
                _LOGGER.debug("GraphQL device list response: %s", gql_data)
                gql_devices = (
                    gql_data.get("data", {})
                    .get("devicesMeList", {})
                    .get("devices", [])
                )
                _LOGGER.debug("GraphQL returned %d devices in list", len(gql_devices))
                for item in gql_devices:
                    device_id = _extract_device_id(item)
                    if device_id:
                        devices.append({"device_id": device_id, "raw": item})
            except HarviaAuthError as err:
                _LOGGER.debug("GraphQL device fallback unauthorized: %s", err)
            except HarviaConnectionError as err:
                _LOGGER.debug("GraphQL device fallback failed: %s", err)

            _LOGGER.debug("async_get_devices: extracted %d devices (final)", len(devices))
            self._devices = devices
            return devices
        except Exception as err:
            _LOGGER.exception("Unexpected error in async_get_devices: %s", err)
            raise

    async def async_get_device_state(self, device_id: str) -> dict:
        """Get normalized device state."""
        data = await self._async_rest_request(
            "device",
            "GET",
            "/devices/state",
            params={"deviceId": device_id, "subId": "C1"},
        )
        self._last_raw_state[device_id] = data
        return _normalize_state_payload(device_id, data)

    async def async_get_latest_device_data(self, device_id: str) -> dict:
        """Get normalized latest telemetry for a device."""
        data = await self._async_rest_request(
            "data",
            "GET",
            "/data/latest-data",
            params={"deviceId": device_id, "cabinId": "C1"},
        )
        self._last_raw_telemetry[device_id] = data
        return _normalize_telemetry_payload(data)

    def ignore_device(self, device_id: str) -> None:
        """Keep a device without a cabin from being picked as push receiver."""
        self._ignored_device_ids.add(device_id)

    async def async_probe_device(self, device_id: str) -> dict[str, Any]:
        """Read a device that has no cabin 'C1', for the diagnostics only.

        Harvia's API reference (v0.5.0) says GET /devices/state without a
        subId returns the classic shadow for sauna sensors. Nobody has
        measured that or the telemetry of such a device yet (#18), so the
        answers are kept raw and nothing is derived from them.
        """
        result: dict[str, Any] = {}
        for name, service, path in (
            ("state", "device", "/devices/state"),
            ("latest_data", "data", "/data/latest-data"),
        ):
            try:
                result[name] = await self._async_rest_request(
                    service, "GET", path, params={"deviceId": device_id}
                )
            except (HarviaAuthError, HarviaConnectionError) as err:
                result[name] = {"error": str(err)}
        return result

    @property
    def last_raw_state(self) -> dict[str, Any]:
        """Return last raw state payloads per device (for diagnostics)."""
        return self._last_raw_state

    @property
    def last_raw_telemetry(self) -> dict[str, Any]:
        """Return last raw telemetry payloads per device (for diagnostics)."""
        return self._last_raw_telemetry

    @property
    def last_ws_messages(self) -> list[dict[str, Any]]:
        """Return recent raw WebSocket messages (for diagnostics)."""
        if self._ws_manager is not None:
            return list(getattr(self._ws_manager, "raw_messages", []))
        return []

    async def async_set_active_profile(self, device_id: str, index: int) -> None:
        """Activate one of the panel's profiles via PATCH /devices/profile.

        The documented payload uses the profile identifier as a string; the
        device reflects the change in state["activeProfile"] a few seconds
        later (measured 10-15 s, issue #9).
        """
        await self._async_rest_request(
            "device",
            "PATCH",
            "/devices/profile",
            json_data={
                "deviceId": device_id,
                "cabin": {"id": "C1"},
                "profile": str(index),
            },
        )

    async def async_set_profile_duration(
        self, device_id: str, index: int, minutes: int
    ) -> None:
        """Write profiles.<index>.duration through the device shadow.

        The panel expects the whole profile object, so it is read right
        before the write and only the duration is replaced: an edit made on
        the panel or in the app a moment ago is kept. If another profile has
        become active meanwhile, nothing is written. Nor is a duration above
        the limit the panel reports in the same state (settings.maxOnTime).
        """
        raw = await self._async_rest_request(
            "device",
            "GET",
            "/devices/state",
            params={"deviceId": device_id, "subId": "C1"},
        )
        state = raw.get("state") if isinstance(raw.get("state"), dict) else raw
        limit = _max_on_time(state)
        if limit is not None and minutes > limit:
            raise HarviaLimitError(
                f"{minutes} minutes is above the panel's limit of {limit:g} "
                "(settings.maxOnTime)"
            )
        active = state.get("activeProfile")
        if str(active) != str(index):
            raise HarviaConnectionError(
                f"the active profile is {active}, not {index} any more"
            )
        profiles = state.get("profiles")
        profile = profiles.get(str(index)) if isinstance(profiles, dict) else None
        if not isinstance(profile, dict) or not profile:
            raise HarviaConnectionError(f"profile {index} is missing in the state")
        await self._async_graphql_request(
            "device",
            (
                "mutation UpdateDeviceState($deviceId: ID!, $state: AWSJSON!, "
                "$shadowName: String) {\n"
                "  devicesStatesUpdate(deviceId: $deviceId, state: $state, "
                "shadowName: $shadowName)\n"
                "}\n"
            ),
            {
                "deviceId": device_id,
                "state": json.dumps(
                    {"profiles": {str(index): {**profile, "duration": minutes}}}
                ),
                "shadowName": "C1",
            },
        )

    async def async_request_state_change(
        self, device_id: str, payload: dict
    ) -> dict:
        """Map normalized state payload to Harvia REST commands."""
        results: list[dict[str, Any]] = []

        # Command mappings for switch-like controls.
        command_keys = [
            ("active", "SAUNA"),
            ("light", "LIGHTS"),
            ("fan", "FAN"),
            ("steamEn", "STEAMER"),
            ("steamOn", "STEAMER"),
        ]
        for key, cmd in command_keys:
            if key not in payload:
                continue
            value = payload[key]
            state = "on" if bool(value) else "off"
            res = await self._async_rest_request(
                "device",
                "POST",
                "/devices/command",
                json_data={
                    "deviceId": device_id,
                    "cabin": {"id": "C1"},
                    "command": {"type": cmd, "state": state},
                },
            )
            results.append(res)

        # Target updates are handled by dedicated endpoint.
        target_patch: dict[str, Any] = {"deviceId": device_id, "cabin": {"id": "C1"}}
        if "targetTemp" in payload:
            target_patch["temperature"] = payload["targetTemp"]
        if "targetRh" in payload:
            target_patch["humidity"] = payload["targetRh"]
        if len(target_patch) > 2:
            res = await self._async_rest_request(
                "device", "PATCH", "/devices/target", json_data=target_patch
            )
            results.append(res)

        # No duration command: ADJUST_DURATION is rejected for device type
        # 'Fenix' whatever its shape (see supports_session_duration). The
        # coordinator refuses onTime before it gets here.

        if not results:
            _LOGGER.warning("No supported command mapping for payload keys: %s", list(payload))
            return {"handled": False, "reason": "unsupported_payload"}

        return {"handled": True, "results": results}

    async def async_start_push_updates(self, on_device_update) -> None:
        """Start GraphQL websocket subscriptions for realtime updates."""
        if self._ws_manager is not None:
            return
        from .websocket_harviaio import HarviaIoWebSocketManager

        manager = HarviaIoWebSocketManager(
            api=self,
            on_device_update=on_device_update,
        )
        await manager.async_start()  # set only once started, so a retry can start it
        self._ws_manager = manager

    async def async_stop_push_updates(self) -> None:
        """Stop realtime subscriptions."""
        if self._ws_manager is None:
            return
        await self._ws_manager.async_stop()
        self._ws_manager = None

    @property
    def push_connected(self) -> bool:
        """Return True if any subscription websocket is connected."""
        if not self._ws_manager:
            return False
        return any(ws._websocket is not None for ws in self._ws_manager._connections)

    @property
    def push_connections_info(self) -> list[dict[str, Any]]:
        """Return diagnostics for subscription websocket connections."""
        if not self._ws_manager:
            return []
        return [
            {
                "label": ws._label,
                "connected": ws._websocket is not None,
                "reconnect_attempts": ws._reconnect_attempts,
            }
            for ws in self._ws_manager._connections
        ]

    async def _async_fetch_endpoints(self) -> dict[str, Any]:
        """Fetch and cache endpoints response."""
        if self._endpoints is not None:
            return self._endpoints

        session = async_get_clientsession(self._hass)
        try:
            async with session.get(HARVIA_ENDPOINTS_URL, timeout=HTTP_TIMEOUT) as response:
                if response.status >= 400:
                    raise HarviaConnectionError(
                        f"Endpoints discovery failed: HTTP {response.status}"
                    )
                payload = await response.json()
        except HarviaConnectionError:
            raise
        except Exception as err:
            raise HarviaConnectionError(f"Endpoints discovery failed: {err}") from err

        self._endpoints = payload.get("endpoints", {})
        return self._endpoints

    async def async_get_websocket_info(self, service: str) -> dict[str, str]:
        """Get websocket URL and host for a GraphQL service endpoint."""
        endpoints = await self._async_fetch_endpoints()
        graphql_url = endpoints.get("GraphQL", {}).get(service, {}).get("https")
        if not graphql_url:
            raise HarviaConnectionError(f"Missing endpoints.GraphQL.{service}.https")
        if not graphql_url.endswith("/graphql"):
            raise HarviaConnectionError(
                f"Unexpected GraphQL endpoint format for {service}: {graphql_url}"
            )
        wss_url = graphql_url.replace("https://", "wss://").replace(
            "appsync-api", "appsync-realtime-api"
        )
        host = graphql_url.replace("https://", "").replace("/graphql", "")
        return {"wss_url": wss_url, "host": host}

    async def async_get_websocket_url(self, service: str, id_token: str | None = None) -> str:
        """Build authenticated websocket URL for GraphQL subscriptions."""
        ws_info = await self.async_get_websocket_info(service)
        if id_token is None:
            id_token = await self._async_get_valid_id_token()
        header_payload = {
            "Authorization": f"Bearer {id_token}",
            "host": ws_info["host"],
        }
        encoded_header = base64.b64encode(json.dumps(header_payload).encode()).decode()
        return f"{ws_info['wss_url']}?header={quote(encoded_header)}&payload=e30="

    async def async_get_receiver_id(self) -> str | None:
        """Return receiver ID used in GraphQL feed subscriptions (None: no devices)."""
        # Always fetch devices directly to ensure we have the latest data.
        # A device without a cabin (a sauna sensor, #18) is not read, so it
        # must not take the receiver slot from a controller listed after it.
        devices = [
            d
            for d in await self.async_get_devices()
            if d.get("device_id") not in self._ignored_device_ids
        ]
        if not devices:
            return None  # nothing to subscribe to; retrying setup would not help
        first_device = devices[0]
        device_id = first_device.get("device_id")
        if not device_id:
            raise HarviaConnectionError("Device list does not contain device_id")
        _LOGGER.debug("Using device ID as receiver: %s", device_id)
        return device_id

    def invalidate_tokens(self) -> None:
        """Drop cached tokens so the next request logs in again."""
        self._token_data = None

    async def _async_get_valid_id_token(self) -> str:
        """Return valid ID token, refreshing when required, one caller at a time.

        Every request and every websocket ask on their own. Two that came
        together while the token was due both refreshed it, and two that
        came together without a token both logged in (found for the Xenio
        client in #30, the same here in a test). Now the second caller waits
        and gets what the first one fetched.
        """
        async with self._token_lock:
            return await self._async_get_valid_id_token_locked()

    async def _async_get_valid_id_token_locked(self) -> str:
        """Return a valid ID token; the caller holds the lock."""
        if (
            self._token_data is not None
            and self._token_data.get("idToken")
            and time.time() < self._token_expires_at
        ):
            return self._token_data["idToken"]

        if self._token_data and self._token_data.get("refreshToken"):
            try:
                await self._async_refresh_tokens()
                return self._token_data["idToken"]
            except Exception as err:
                self._failed_renewals += 1
                _LOGGER.debug("Token refresh failed, falling back to full login: %s", err)
                self._token_data = None

        await self._async_login()
        if not self._token_data or "idToken" not in self._token_data:
            raise HarviaAuthError("Authentication did not return idToken")
        return self._token_data["idToken"]

    async def _async_login(self) -> None:
        """Perform username/password login."""
        endpoints = await self._async_fetch_endpoints()
        base_url = endpoints.get("RestApi", {}).get("generics", {}).get("https")
        if not base_url:
            raise HarviaConnectionError("Missing endpoints.RestApi.generics.https")

        _LOGGER.debug("Authenticating user: %s", self._username)
        data = await self._async_raw_request(
            "POST",
            f"{base_url}/auth/token",
            {"username": self._username, "password": self._password},
            include_auth=False,
        )
        self._set_token_data(data)
        self._logins += 1
        _LOGGER.debug("Authentication successful, token expires in %s seconds", data.get("expiresIn"))

    async def _async_refresh_tokens(self) -> None:
        """Refresh tokens using refresh token."""
        endpoints = await self._async_fetch_endpoints()
        base_url = endpoints.get("RestApi", {}).get("generics", {}).get("https")
        if not base_url:
            raise HarviaConnectionError("Missing endpoints.RestApi.generics.https")
        if not self._token_data or not self._token_data.get("refreshToken"):
            raise HarviaAuthError("Missing refresh token")

        _LOGGER.debug("Refreshing authentication token")
        data = await self._async_raw_request(
            "POST",
            f"{base_url}/auth/refresh",
            {"refreshToken": self._token_data["refreshToken"], "email": self._username},
            include_auth=False,
        )
        if "refreshToken" not in data and self._token_data.get("refreshToken"):
            data["refreshToken"] = self._token_data["refreshToken"]
        self._set_token_data(data)
        self._renewals += 1
        self._last_renewal = time.time()
        _LOGGER.debug("Token refresh successful, new token expires in %s seconds", data.get("expiresIn"))

    def _set_token_data(self, data: dict[str, Any]) -> None:
        """Store token data and expiration."""
        self._token_data = data
        expires_in = int(data.get("expiresIn", 3600))
        self._token_expires_at = time.time() + max(expires_in - 60, 60)
        self._token_issued_at = time.time()
        self._token_lifetime = expires_in

    def login_status(self) -> dict[str, Any]:
        """Return logins, renewals and the expiry of the tokens (diagnostics)."""
        issued = self._token_issued_at if self._token_data else None
        return describe_login(
            logins=self._logins,
            renewals=self._renewals,
            failed_renewals=self._failed_renewals,
            last_renewal=self._last_renewal,
            issued=issued,
            expires=(
                issued + self._token_lifetime
                if issued is not None and self._token_lifetime is not None
                else None
            ),
        )

    async def _async_rest_request(
        self,
        service: str,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Request against a service-specific REST API base URL."""
        endpoints = await self._async_fetch_endpoints()
        base_url = endpoints.get("RestApi", {}).get(service, {}).get("https")
        if not base_url:
            raise HarviaConnectionError(f"Missing endpoints.RestApi.{service}.https")

        url = f"{base_url}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        _LOGGER.debug("REST API %s %s params=%s body=%s", method, path, params, json_data)
        result = await self._async_raw_request(method, url, json_data)
        _LOGGER.debug("REST API response: %s", result)
        return result

    async def _async_raw_request(
        self,
        method: str,
        url: str,
        json_data: dict[str, Any] | None = None,
        include_auth: bool = True,
    ) -> dict[str, Any]:
        """HTTP request, retried once with fresh tokens on 401/403.

        A rejected token is not evidence of wrong credentials: it can simply
        have expired between check and use. Only a second rejection after a
        re-login is treated as an auth error.
        """
        try:
            return await self._async_raw_request_once(method, url, json_data, include_auth)
        except HarviaAuthError as err:
            if not include_auth:
                raise
            _LOGGER.debug("Request rejected (%s) - re-authenticating and retrying once", err)
            self._token_data = None
            return await self._async_raw_request_once(method, url, json_data, include_auth)

    async def _async_raw_request_once(
        self,
        method: str,
        url: str,
        json_data: dict[str, Any] | None = None,
        include_auth: bool = True,
    ) -> dict[str, Any]:
        """Single HTTP attempt (see _async_raw_request)."""
        session = async_get_clientsession(self._hass)
        headers: dict[str, str] = {}
        if include_auth:
            id_token = await self._async_get_valid_id_token()
            headers["Authorization"] = f"Bearer {id_token}"
        if json_data is not None:
            headers["Content-Type"] = "application/json"

        try:
            async with session.request(
                method, url, json=json_data, headers=headers, timeout=HTTP_TIMEOUT
            ) as response:
                body_text = await response.text()
                _LOGGER.debug("HTTP %s %s -> status %s, response=%s", method, url.split('/')[-1], response.status, body_text[:500] if body_text else "(empty)")
                if response.status in (401, 403):
                    self._token_data = None
                    raise HarviaAuthError(f"HTTP {response.status}")
                if response.status == 404:
                    raise HarviaNotFoundError(f"HTTP 404: {body_text[:300]}")
                if response.status >= 400:
                    raise HarviaConnectionError(
                        f"HTTP {response.status}: {body_text[:300]}"
                    )
                if not body_text:
                    return {}
                return json.loads(body_text)
        except (HarviaAuthError, HarviaConnectionError):
            raise
        except Exception as err:
            raise HarviaConnectionError(f"HTTP request failed: {err}") from err

    async def _async_graphql_request(
        self, service: str, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """GraphQL request, retried once with fresh tokens on 401/403."""
        try:
            return await self._async_graphql_request_once(service, query, variables)
        except HarviaAuthError as err:
            _LOGGER.debug("GraphQL rejected (%s) - re-authenticating and retrying once", err)
            self._token_data = None
            return await self._async_graphql_request_once(service, query, variables)

    async def _async_graphql_request_once(
        self, service: str, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Single GraphQL attempt (see _async_graphql_request)."""
        endpoints = await self._async_fetch_endpoints()
        graphql_url = endpoints.get("GraphQL", {}).get(service, {}).get("https")
        if not graphql_url:
            raise HarviaConnectionError(f"Missing endpoints.GraphQL.{service}.https")

        id_token = await self._async_get_valid_id_token()
        session = async_get_clientsession(self._hass)
        headers = {
            "Authorization": f"Bearer {id_token}",
            "Content-Type": "application/json",
        }
        payload = {"query": query, "variables": variables or {}}
        _LOGGER.debug("GraphQL %s request: query=%s variables=%s", service, query[:100], variables)

        try:
            async with session.post(
                graphql_url, json=payload, headers=headers, timeout=HTTP_TIMEOUT
            ) as response:
                body_text = await response.text()
                _LOGGER.debug("GraphQL %s response: status=%s body=%s", service, response.status, body_text[:500] if body_text else "(empty)")
                if response.status in (401, 403):
                    self._token_data = None
                    raise HarviaAuthError(f"GraphQL HTTP {response.status}")
                if response.status >= 400:
                    raise HarviaConnectionError(
                        f"GraphQL HTTP {response.status}: {body_text[:300]}"
                    )
                data = json.loads(body_text) if body_text else {}
        except (HarviaAuthError, HarviaConnectionError):
            raise
        except Exception as err:
            raise HarviaConnectionError(f"GraphQL request failed: {err}") from err

        if data.get("errors"):
            _LOGGER.error("GraphQL errors: %s", data['errors'])
            raise HarviaConnectionError(f"GraphQL errors: {data['errors']}")
        return data


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode JWT payload without signature verification."""
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1]
        padding = "=" * (-len(payload) % 4)
        decoded = base64.urlsafe_b64decode(payload + padding).decode()
        return json.loads(decoded)
    except Exception:
        return {}


def _max_on_time(state: dict[str, Any]) -> float | None:
    """Return the panel's longest on-time in minutes, None if it reports none.

    settings.maxOnTime was 360 on the two Fenix panels seen so far (#9, #34),
    and one of them shows it as "max on-time 6:00". A panel that reported
    hours here would have every duration refused, which is the safe side.
    """
    settings = state.get("settings")
    value = settings.get("maxOnTime") if isinstance(settings, dict) else None
    if isinstance(value, bool):
        return None
    try:
        limit = float(value)
    except (TypeError, ValueError):
        return None
    return limit if limit > 0 else None


def _normalize_state_payload(device_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize state payload to legacy coordinator shape."""
    state = payload.get("state", {}) if isinstance(payload.get("state"), dict) else payload

    normalized: dict[str, Any] = {"deviceId": device_id}
    key_map = {
        "displayName": "displayName",
        "active": "active",
        "light": "light",
        "lights": "light",
        "fan": "fan",
        "steamEn": "steamEn",
        "targetTemp": "targetTemp",
        "targetRh": "targetRh",
        "targetHum": "targetRh",
        "onTime": "onTime",
        "tempUnit": "tempUnit",
        "aromaEn": "aromaEn",
        "aromaLevel": "aromaLevel",
        "statusCodes": "statusCodes",
        "fwVersion": "fwVersion",
        "swVersion": "swVersion",
        # New Fenix-specific fields
        "activeProfile": "activeProfile",
        "profiles": "profiles",
        "timer": "timer",
        "saunaStatus": "saunaStatus",
        "remoteAllowed": "remoteAllowed",
        "demoMode": "demoMode",
        "screenLock": "screenLock",
        # Device metadata from state feed (fix from moritzj29/a3f792d)
        "signalStrength": "wifiRSSI",
    }
    for source, target in key_map.items():
        if source in state:
            normalized[target] = state[source]

    # A Fenix names its firmware deviceFwVersion, in the device-info message
    # of the state feed ("1.2.12" on the unit in #16).
    if "fwVersion" not in normalized and "deviceFwVersion" in state:
        normalized["fwVersion"] = state["deviceFwVersion"]

    connected = _connection_state(payload.get("connectionState"))
    if connected is not None:
        normalized["cloudConnected"] = connected

    # Extract heater.on as active (heater is a nested object in Fenix state;
    # fix from moritzj29/a3f792d)
    if "heater" in state and isinstance(state["heater"], dict):
        heater_val = state["heater"].get("on")
        if heater_val is not None:
            normalized["active"] = heater_val

    # Door status: exact Fenix field name is not documented and may vary by
    # device generation / heater type. Map known candidates defensively and
    # log which one matched so user debug logs immediately reveal the field.
    _map_door_field(state, normalized)

    _LOGGER.debug("Normalized state payload for %s: raw=%s -> normalized=%s", device_id, state, normalized)
    return normalized


def _connection_state(value: Any) -> bool | None:
    """Return connectionState.connected, or None if the cloud did not say.

    The polled state carries it next to "state", the state feed next to
    "reported" (both seen in #9 and #16).
    """
    if isinstance(value, dict) and isinstance(value.get("connected"), bool):
        return value["connected"]
    return None


# Candidate field names for the door sensor in Fenix payloads.
# NOTE on semantics: a field named *SafetyState may be inverted
# (True = safe/closed). _map_door_field handles that.
DOOR_FIELD_CANDIDATES = ("doorOpen", "door", "doorState", "doorSensor")
DOOR_SAFETY_CANDIDATES = ("doorSafetyState", "safetyState")


def _map_door_field(
    data: dict[str, Any],
    normalized: dict[str, Any],
    allow_proxies: bool = True,
) -> None:
    """Map door status from candidate fields into normalized['doorOpen'].

    allow_proxies controls whether indirect derivations (inverted safety
    fields, remoteAllowed) may be used. They are only reliable on the STATE
    feed; the MEASUREMENT feed carries frozen safety fields on some Fenix
    units (issue #3: doorSafetyState pinned at 0 emitted doorOpen=True on
    every telemetry message, clobbering the correct state-feed value)."""
    for candidate in DOOR_FIELD_CANDIDATES:
        if candidate in data:
            value = data[candidate]
            if isinstance(value, dict):  # nested object like heater/screenLock
                value = value.get("open", value.get("on"))
            if value is not None:
                normalized["doorOpen"] = value
                _LOGGER.debug("Door field matched: %s = %s", candidate, value)
                return

    if not allow_proxies:
        return

    for candidate in DOOR_SAFETY_CANDIDATES:
        if candidate in data:
            value = data[candidate]
            if isinstance(value, dict):
                value = value.get("on", value.get("state"))
            if value is not None:
                # Safety semantics: True = circuit closed/safe = door closed
                normalized["doorOpen"] = not bool(value)
                _LOGGER.debug(
                    "Door safety field matched (inverted): %s = %s", candidate, value
                )
                return

    # Last-resort fallback for Fenix panels (e.g. SW90S Combi, issue #3):
    # on some Fenix units none of the dedicated door/safety fields track the
    # door — safetyRelay, doorSafetyState and cutOffRelay stay pinned at 0.
    # The only telemetry field that toggles with the door is remoteAllowed
    # in the state feed (verified by a full off/on x open/close matrix):
    #     door closed -> remoteAllowed = 1
    #     door open   -> remoteAllowed = 0
    # This is a safety-circuit / remote-gating proxy, NOT a pure door
    # contact: it may also drop for other remote-gating reasons. It is used
    # only when no dedicated door field is present, so devices that DO report
    # a real door field are unaffected.
    if "remoteAllowed" in data:
        value = data["remoteAllowed"]
        if value is not None:
            normalized["doorOpen"] = not bool(value)
            _LOGGER.debug(
                "Door derived from remoteAllowed proxy (inverted): "
                "remoteAllowed = %s -> doorOpen = %s",
                value,
                not bool(value),
            )
            return


def _normalize_telemetry_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize telemetry payload to legacy coordinator shape."""
    data = payload.get("data", {}) if isinstance(payload.get("data"), dict) else {}
    normalized: dict[str, Any] = {}

    telemetry_map = {
        "temperature": "temperature",
        "temp": "temperature",  # Fenix API uses 'temp' instead of 'temperature'
        "humidity": "humidity",
        "hum": "humidity",  # Fenix API uses 'hum' instead of 'humidity'
        "heatOn": "heatOn",
        "steamOn": "steamOn",
        "remainingTime": "remainingTime",
        "autoOffTime": "autoOffTime",  # Fenix remaining session minutes
        "timeToTarget": "timeToTarget",  # Fenix live ETA in minutes
        "targetTemp": "targetTemp",
        "targetHum": "targetHum",  # Fenix: live session humidity target
        "wifiRSSI": "wifiRSSI",
        # New Fenix-specific fields
        "heaterPower": "heaterPower",
        "mainSensorTemp": "mainSensorTemp",
        "extSensorTemp": "extSensorTemp",
        "panelTemp": "panelTemp",
        "totalSessions": "totalSessions",
        "totalBathingHours": "totalBathingHours",
        "totalHours": "totalHours",
        "afterHeatTime": "afterHeatTime",
        "ontimeLT": "ontimeLT",
        "safetyRelay": "safetyRelay",
        # Additional real-time status fields
        "lightOn": "lightOn",
        "fanOn": "fanOn",
    }
    for source, target in telemetry_map.items():
        if source in data:
            normalized[target] = data[source]

    if payload.get("type") == DEVICE_TYPE_SAUNA_SENSOR:
        # A sauna sensor names its Wi-Fi signal rssi and reports its battery
        # and whether the target is reached (#18). Only for that type: a
        # Fenix sends rssi in a sub-feed without a measurement, and that
        # frame has to stay recognisable as one (see the websocket manager).
        for source, target in (
            ("rssi", "wifiRSSI"),
            ("batteryVoltage", "batteryVoltage"),
            ("targetReached", "targetReached"),
        ):
            if source in data:
                normalized[target] = data[source]

    # Door status may arrive via telemetry instead of state on Fenix.
    # Only DIRECT door fields are accepted here: the measurement feed's
    # safety fields are frozen on some units and must not derive doorOpen
    # (issue #3 — last-writer-wins would clobber the state feed).
    _map_door_field(data, normalized, allow_proxies=False)

    if "timestamp" in payload:
        normalized["timestamp"] = payload["timestamp"]
    if "type" in payload:
        normalized["type"] = payload["type"]

    _LOGGER.debug("Normalized telemetry payload: raw=%s -> normalized=%s", payload, normalized)
    return normalized


def _extract_device_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract device objects from known and variant payload shapes."""
    _LOGGER.debug("_extract_device_items: payload keys=%s", list(payload.keys()) if isinstance(payload, dict) else type(payload))

    if isinstance(payload.get("devices"), list):
        items = [item for item in payload["devices"] if isinstance(item, dict)]
        _LOGGER.debug("_extract_device_items: found %d items in payload.devices", len(items))
        return items
    if isinstance(payload.get("items"), list):
        items = [item for item in payload["items"] if isinstance(item, dict)]
        _LOGGER.debug("_extract_device_items: found %d items in payload.items", len(items))
        return items
    if isinstance(payload.get("results"), list):
        items = [item for item in payload["results"] if isinstance(item, dict)]
        _LOGGER.debug("_extract_device_items: found %d items in payload.results", len(items))
        return items

    # Deep scan fallback: look for dicts containing 'deviceId' or 'name'
    found: list[dict[str, Any]] = []
    ID_KEYS = ("deviceId", "name")

    def _walk(value: Any) -> None:
        if isinstance(value, dict):
            # Check if this dict has any of the known device ID keys with a non-empty string value
            if any(isinstance(value.get(k), str) and value[k] for k in ID_KEYS):
                found.append(value)
            for nested in value.values():
                _walk(nested)
        elif isinstance(value, list):
            for nested in value:
                _walk(nested)

    _walk(payload)
    _LOGGER.debug("_extract_device_items: deep scan found %d items with any ID key", len(found))
    return found


def _extract_device_id(item: dict[str, Any]) -> str | None:
    """Extract device identifier from item. Strict: only 'deviceId' or 'name' are valid."""
    # Log item keys for debugging (only at debug level to avoid log spam)
    _LOGGER.debug("_extract_device_id: item keys=%s", list(item.keys()) if isinstance(item, dict) else type(item))

    # Prefer deviceId (used in GraphQL, state, telemetry)
    device_id = item.get("deviceId")
    if isinstance(device_id, str) and device_id:
        _LOGGER.debug("_extract_device_id: found device_id in 'deviceId': %s", device_id)
        return device_id

    # Fallback to name (used in REST /devices list)
    name = item.get("name")
    if isinstance(name, str) and name:
        _LOGGER.debug("_extract_device_id: found device_id in 'name': %s", name)
        return name

    _LOGGER.debug("_extract_device_id: no device_id found in item")
    return None
