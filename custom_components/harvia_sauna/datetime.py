"""Datetime platform for Harvia Sauna — the preheat target time.

A single datetime entity "Next session" that reads from and writes to the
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
"""

from __future__ import annotations

import datetime as dt
import logging

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import HarviaSaunaCoordinator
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

    entities = []
    for device_id in coordinator.data.devices:
        entities.append(HarviaNextSessionDateTime(coordinator, device_id))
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
