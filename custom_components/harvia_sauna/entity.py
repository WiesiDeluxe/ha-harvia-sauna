"""Base entity for Harvia Sauna integration."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_HEATER_MODEL,
    CONF_HEATER_POWER,
    DOMAIN,
    HEATER_MODELS,
    MANUFACTURER,
)
from .coordinator import HarviaDeviceData, HarviaSaunaCoordinator, HarviaSaunaData


class HarviaBaseEntity(CoordinatorEntity[HarviaSaunaCoordinator]):
    """Base class for Harvia Sauna entities."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: HarviaSaunaCoordinator,
        device_id: str,
        entity_key: str,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"{device_id}_{entity_key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        device_data = self._get_device_data()

        # Get heater model and power from config entry
        config_data = self.coordinator.config_entry.data if self.coordinator.config_entry else {}
        model_key = config_data.get(CONF_HEATER_MODEL, "other")
        model_name = HEATER_MODELS.get(model_key, "Harvia Sauna")
        power_kw = config_data.get(CONF_HEATER_POWER, "")
        model_string = f"{model_name} {power_kw} kW" if power_kw else model_name
        default_name = "Harvia Sauna"
        if device_data is not None and device_data.is_sensor:
            # The heater chosen at setup says nothing about a sensor (#18)
            model_string = "Sauna sensor"
            default_name = "Harvia Sauna Sensor"

        info = DeviceInfo(
            identifiers={(DOMAIN, self._device_id)},
            # The cloud can report an empty name; the sensor in #18 does
            name=(device_data.display_name if device_data else "") or default_name,
            manufacturer=MANUFACTURER,
            model=model_string,
        )

        # Add firmware version if available
        if device_data and device_data.firmware_version:
            info["sw_version"] = device_data.firmware_version

        return info

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return (
            super().available
            and self.coordinator.data is not None
            and self.coordinator.data.available
            and self._device_id in self.coordinator.data.devices
            and not self.coordinator.is_device_stale(self._device_id)
            and not self.coordinator.is_device_offline(self._device_id)
        )

    def _get_device_data(self) -> HarviaDeviceData | None:
        """Get the device data for this entity."""
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.devices.get(self._device_id)
