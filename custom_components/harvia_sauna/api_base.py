"""Provider-neutral API client interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable


def _iso(epoch: float | None) -> str | None:
    """An epoch time as UTC text for the diagnostics, or None."""
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds")


def describe_login(
    *,
    logins: int,
    renewals: int,
    failed_renewals: int,
    last_renewal: float | None,
    issued: float | None,
    expires: float | None,
) -> dict[str, Any]:
    """Say how the login has gone so far, without anything secret.

    A renewal that works used to leave no trace at all, so nobody could
    tell it from a token that simply had not expired yet (#30). Times and
    counts only: no token and no part of one.
    """
    lifetime = None
    if issued is not None and expires is not None:
        lifetime = round(expires - issued)
    return {
        "logins": logins,
        "renewals": renewals,
        "failed_renewals": failed_renewals,
        "last_renewal_at": _iso(last_renewal),
        "token_issued_at": _iso(issued),
        "token_expires_at": _iso(expires),
        "token_lifetime_s": lifetime,
    }


class HarviaApiClientBase(ABC):
    """Abstract interface for Harvia API providers."""

    supports_push_updates: bool = False
    # Whether the session duration can be written as a plain setpoint. Xenio
    # has a top-level onTime; on Fenix the duration belongs to the heating
    # profile and the cloud rejects the command outright (issue #9).
    supports_session_duration: bool = True

    @abstractmethod
    async def async_authenticate(self) -> bool:
        """Authenticate API client."""

    @abstractmethod
    async def async_get_user_data(self) -> dict:
        """Return current user metadata."""

    @abstractmethod
    async def async_get_devices(self) -> list[dict[str, Any]]:
        """Return devices as normalized list with at least `device_id`."""

    @abstractmethod
    async def async_get_device_state(self, device_id: str) -> dict:
        """Return normalized device state."""

    @abstractmethod
    async def async_get_latest_device_data(self, device_id: str) -> dict:
        """Return normalized latest telemetry."""

    @abstractmethod
    async def async_request_state_change(
        self, device_id: str, payload: dict
    ) -> dict:
        """Send a device state change request."""

    async def async_start_push_updates(
        self, on_device_update: Callable[[dict], Awaitable[None]]
    ) -> None:
        """Start realtime updates if provider supports it."""

    async def async_stop_push_updates(self) -> None:
        """Stop realtime updates if provider supports it."""

    @property
    def push_connected(self) -> bool:
        """Return True if provider push channel is connected."""
        return False

    @property
    def push_connections_info(self) -> list[dict[str, Any]]:
        """Return push connection info for diagnostics."""
        return []

    def login_status(self) -> dict[str, Any]:
        """Return logins, renewals and the expiry of the tokens (diagnostics)."""
        return {}

    def ignore_device(self, device_id: str) -> None:
        """Leave a device the integration cannot read out of the push setup."""

    async def async_probe_device(self, device_id: str) -> dict[str, Any]:
        """Return what the cloud offers for an unreadable device (diagnostics)."""
        return {}

    def invalidate_tokens(self) -> None:
        """Drop cached tokens so the next request logs in again."""

    async def async_set_active_profile(self, device_id: str, index: int) -> None:
        """Select a device profile. Only implemented where the device has them."""
        raise NotImplementedError(
            "This controller does not support device profiles"
        )

    async def async_set_profile_duration(
        self, device_id: str, index: int, minutes: int
    ) -> None:
        """Change the duration stored in a device profile (Fenix only)."""
        raise NotImplementedError(
            "This controller does not support device profiles"
        )
