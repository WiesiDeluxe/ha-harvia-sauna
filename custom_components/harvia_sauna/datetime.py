"""Datetime platform for Harvia Sauna — when the sauna should be ready.

"Next session" is the smart preheat, planned in Home Assistant. It reads from and writes to the
preheat scheduler. Setting a value schedules a preheat; setting a past time
cancels. The heater is switched on automatically in time to reach the target
temperature by this moment.

A past value stays visible although nothing is planned: Home Assistant's
datetime row sends one call per field and edits the current state, so today's
date arrives as today 00:00 and the time can only be added to a valid state.

Two guards against a start nobody asked for (issue #26). While nothing is
planned, 00:00 counts as "no time yet": it is shown but not planned. And a
start that is due at once after a change here waits a minute, so a value the
row built from an old time can still be corrected.

"Device schedule" (Xenio) is the one-shot schedule stored in the heater. A new
time is always stored disarmed, for the same reason: today or tomorrow 00:00
must never be live in the heater. The switch "Device schedule armed" arms it.
"""

from __future__ import annotations

import datetime as dt
import logging

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import API_PROVIDER_MYHARVIA, CONF_API_PROVIDER, DOMAIN
from .coordinator import (
    HarviaSaunaCoordinator,
    decode_timed_start,
    encode_timed_start,
)
from .entity import HarviaBaseEntity

_LOGGER = logging.getLogger(__name__)


def _is_local_midnight(value: dt.datetime) -> bool:
    """Return True for 00:00:00 in Home Assistant's time zone.

    That is what the datetime row sends when a date is picked in a field
    that has no time yet.
    """
    return dt_util.as_local(value).time() == dt.time(0, 0)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Harvia datetime entity."""
    coordinator: HarviaSaunaCoordinator = hass.data[DOMAIN][entry.entry_id]

    provider = entry.data.get(CONF_API_PROVIDER, API_PROVIDER_MYHARVIA)
    entities: list[DateTimeEntity] = []
    for device_id in coordinator.data.devices:
        entities.append(HarviaNextSessionDateTime(coordinator, device_id))
        if provider == API_PROVIDER_MYHARVIA:
            entities.append(HarviaDeviceScheduleDateTime(coordinator, device_id))
    async_add_entities(entities)


class HarviaNextSessionDateTime(HarviaBaseEntity, DateTimeEntity):
    """The scheduled ready-at time for smart preheat."""

    _attr_translation_key = "next_session"
    _attr_icon = "mdi:calendar-clock"

    def __init__(
        self, coordinator: HarviaSaunaCoordinator, device_id: str
    ) -> None:
        """Initialize the datetime entity."""
        super().__init__(coordinator, device_id, "next_session")

    @property
    def native_value(self) -> dt.datetime | None:
        """Return the scheduled ready-at time, or a past value as entered."""
        scheduler = getattr(self.coordinator, "preheat", None)
        if scheduler is None:
            return None
        return scheduler.ready_at or scheduler.draft

    async def async_set_value(self, value: dt.datetime) -> None:
        """Schedule (or cancel) a preheat for this device."""
        scheduler = getattr(self.coordinator, "preheat", None)
        if scheduler is None:
            return
        if value <= dt_util.utcnow():
            await scheduler.async_cancel(draft=value)
        elif scheduler.ready_at is None and _is_local_midnight(value):
            # Nothing is planned and the row sent a date without a time
            # (issue #26). Late in the evening "tomorrow 00:00" is closer than
            # the heat-up time and would start the heater at once.
            _LOGGER.info(
                "Next session: %s is a date without a time, nothing planned yet",
                value.isoformat(),
            )
            await scheduler.async_cancel(draft=value)
        else:
            await scheduler.async_set_schedule(
                value, target_temp=None, device_id=self._device_id, settle=True
            )
        self.async_write_ha_state()


class HarviaDeviceScheduleDateTime(HarviaBaseEntity, DateTimeEntity):
    """The ready time of the one-shot schedule stored in the heater (Xenio)."""

    _attr_translation_key = "scheduled_start"
    _attr_icon = "mdi:calendar-clock"

    def __init__(
        self, coordinator: HarviaSaunaCoordinator, device_id: str
    ) -> None:
        """Initialize the datetime entity."""
        super().__init__(coordinator, device_id, "scheduled_start")

    @property
    def native_value(self) -> dt.datetime | None:
        """Return the stored ready time, also when disarmed or passed."""
        device = self._get_device_data()
        stored = decode_timed_start(device.timed_start) if device else None
        return dt.datetime.fromisoformat(stored["ready_at"]) if stored else None

    async def async_set_value(self, value: dt.datetime) -> None:
        """Store a new ready time, disarmed; keep duration and temperature."""
        device = self._get_device_data()
        stored = (decode_timed_start(device.timed_start) if device else None) or {}
        target = stored.get("target_temp") or (device.target_temp if device else None)
        if device is None or target is None:
            raise HomeAssistantError(
                "The heater has not reported its settings yet. Nothing was changed."
            )
        b64 = encode_timed_start(
            False, value, stored.get("duration_min") or device.on_time, target
        )
        await self.coordinator.async_request_state_change(
            self._device_id, {"timedStart": b64}
        )
        # Shown at once and not read back: the cloud may still return the old
        # schedule, and the row builds the next field on the current state.
        device.timed_start = b64
        self.coordinator.async_update_listeners()
