"""Common base entity for Viaris."""
from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from . import ViarisEntityDescription
from .const import (
    DEVICE_INFO_MANUFACTURER,
    DEVICE_INFO_MODEL_COMBIPLUS,
    DEVICE_INFO_MODEL_UNI,
    DOMAIN,
    MODEL_COMBIPLUS,
)
from .hub import ViarisHub, signal_update


class ViarisEntity(Entity):
    """Base class: identity, device info and hub subscriptions.

    Subclasses set ``_sources`` (hub data sources they read, e.g. ``("rt",)``)
    and implement ``_update_from_hub``.
    """

    _sources: tuple[str, ...] = ()
    _attr_has_entity_name = True
    entity_description: ViarisEntityDescription

    def __init__(self, hub: ViarisHub, description: ViarisEntityDescription) -> None:
        """Initialize the entity."""
        self.hub = hub
        self.entity_description = description
        serial = hub.serial
        # Keep the historical ids so existing installations keep their entities.
        self.entity_id = f"{description.domain}.{serial}_{description.key}".lower()
        self._attr_unique_id = "-".join(
            [serial, description.domain, description.key, description.attribute]
        ).lower()
        boot = hub.boot or {}
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            name=hub.entry.title,
            manufacturer=DEVICE_INFO_MANUFACTURER,
            model=(
                DEVICE_INFO_MODEL_COMBIPLUS
                if hub.model == MODEL_COMBIPLUS
                else DEVICE_INFO_MODEL_UNI
            ),
            serial_number=serial,
            sw_version=boot.get("fwv"),
            hw_version=boot.get("hwv"),
        )

    async def async_added_to_hass(self) -> None:
        """Listen to the hub."""
        await super().async_added_to_hass()
        for source in self._sources:
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    signal_update(self.hub.serial, source),
                    self._handle_hub_update,
                )
            )
        self._update_from_hub()

    @callback
    def _handle_hub_update(self) -> None:
        self._update_from_hub()
        self.async_write_ha_state()

    @callback
    def _update_from_hub(self) -> None:
        """Read the current value from the hub (override)."""
