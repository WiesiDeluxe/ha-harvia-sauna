"""Binary sensor platform for Harvia Sauna."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Callable

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import API_PROVIDER_HARVIAIO, API_PROVIDER_MYHARVIA, CONF_API_PROVIDER, DOMAIN
from .coordinator import (
    HarviaDeviceData,
    HarviaSaunaCoordinator,
    status_remote_allowed,
)
from .entity import HarviaBaseEntity

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class HarviaBinarySensorDescription(BinarySensorEntityDescription):
    """Describe a Harvia binary sensor entity."""

    value_fn: Callable[[HarviaDeviceData], bool | None]
    providers: tuple[str, ...] | None = None  # None = all providers


BINARY_SENSOR_DESCRIPTIONS: list[HarviaBinarySensorDescription] = [
    HarviaBinarySensorDescription(
        key="door",
        translation_key="door",
        device_class=BinarySensorDeviceClass.DOOR,
        icon="mdi:door",
        value_fn=lambda d: d.door_open,
    ),
    # v2.7.0: latched per-session ready flag
    HarviaBinarySensorDescription(
        key="ready",
        translation_key="ready",
        icon="mdi:check-circle-outline",
        value_fn=lambda d: d.ready,
    ),
    HarviaBinarySensorDescription(
        key="heat_on",
        translation_key="heat_on",
        device_class=BinarySensorDeviceClass.HEAT,
        icon="mdi:fire",
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.heat_on,
    ),
    HarviaBinarySensorDescription(
        key="steam_on",
        translation_key="steam_on",
        device_class=BinarySensorDeviceClass.RUNNING,
        icon="mdi:weather-fog",
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.steam_on,
    ),
    # New Fenix-specific binary sensors
    HarviaBinarySensorDescription(
        key="safety_relay",
        translation_key="safety_relay",
        device_class=BinarySensorDeviceClass.SAFETY,
        icon="mdi:electric-switch",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        providers=(API_PROVIDER_HARVIAIO,),
        value_fn=lambda d: d.safety_relay,
    ),
    HarviaBinarySensorDescription(
        key="screen_lock",
        translation_key="screen_lock",
        device_class=BinarySensorDeviceClass.LOCK,
        icon="mdi:lock",
        entity_category=EntityCategory.DIAGNOSTIC,
        providers=(API_PROVIDER_HARVIAIO,),
        value_fn=lambda d: d.screen_lock,
    ),
    HarviaBinarySensorDescription(
        key="remote_allowed",
        translation_key="remote_allowed",
        icon="mdi:remote",
        entity_category=EntityCategory.DIAGNOSTIC,
        providers=(API_PROVIDER_HARVIAIO,),
        value_fn=lambda d: d.remote_allowed,
    ),
    # Xenio has no remoteAllowed field; the same information is in bit 3 of
    # statusCodes (discussion #21). Same key, so both controller families
    # get the entity under the same name.
    HarviaBinarySensorDescription(
        key="remote_allowed",
        translation_key="remote_allowed",
        icon="mdi:remote",
        entity_category=EntityCategory.DIAGNOSTIC,
        providers=(API_PROVIDER_MYHARVIA,),
        value_fn=lambda d: status_remote_allowed(d.status_codes),
    ),
]


# A MyHarvia sauna sensor (#18). "Ready" is the sensor's own targetReached,
# under the key and name a controller uses for its ready flag.
SAUNA_SENSOR_BINARY_DESCRIPTIONS: list[HarviaBinarySensorDescription] = [
    HarviaBinarySensorDescription(
        key="ready",
        translation_key="ready",
        icon="mdi:check-circle-outline",
        value_fn=lambda d: d.target_reached,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Harvia binary sensor entities."""
    coordinator: HarviaSaunaCoordinator = hass.data[DOMAIN][entry.entry_id]
    provider = entry.data.get(CONF_API_PROVIDER, API_PROVIDER_MYHARVIA)

    entities = []
    for device_id in coordinator.data.sensors:
        for description in SAUNA_SENSOR_BINARY_DESCRIPTIONS:
            entities.append(
                HarviaBinarySensor(coordinator, device_id, description)
            )
        entities.append(HarviaConnectivitySensor(coordinator, device_id))

    for device_id in coordinator.data.controllers:
        for description in BINARY_SENSOR_DESCRIPTIONS:
            # Skip entities not matching the configured API provider
            if description.providers is not None and provider not in description.providers:
                continue
            entities.append(
                HarviaBinarySensor(coordinator, device_id, description)
            )
        # v2.8.0: cloud connectivity (coordinator-level, diagnostic)
        entities.append(HarviaConnectivitySensor(coordinator, device_id))

    async_add_entities(entities)


class HarviaBinarySensor(HarviaBaseEntity, BinarySensorEntity):
    """Harvia Sauna binary sensor entity."""

    entity_description: HarviaBinarySensorDescription

    def __init__(
        self,
        coordinator: HarviaSaunaCoordinator,
        device_id: str,
        description: HarviaBinarySensorDescription,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, device_id, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return true if the binary sensor is on."""
        device = self._get_device_data()
        if device is None:
            return None
        return self.entity_description.value_fn(device)


class HarviaConnectivitySensor(HarviaBaseEntity, BinarySensorEntity):
    """Cloud/WebSocket connectivity of the integration (diagnostic).

    Reports the coordinator's push-connection status rather than a
    per-device value, so automations can stay quiet during a cloud outage
    instead of reacting to `unavailable` states.
    """

    _attr_translation_key = "cloud_connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: HarviaSaunaCoordinator, device_id: str
    ) -> None:
        """Initialize the connectivity sensor."""
        super().__init__(coordinator, device_id, "cloud_connection")

    @property
    def is_on(self) -> bool | None:
        """Return True if a push connection is active."""
        return bool(self.coordinator.websocket_connected)

    @property
    def available(self) -> bool:
        """Connectivity is observable even when device data is stale."""
        return self.coordinator.last_update_success
