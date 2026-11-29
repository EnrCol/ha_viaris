"""Binary sensors for Viaris (0.5.0): plugged in, charging, error."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ViarisConfigEntry, ViarisEntityDescription
from .const import ERROR_STATES, PLUGGED_STATES
from .entity import ViarisEntity
from .hub import ViarisHub


@dataclass(frozen=True, kw_only=True)
class ViarisBinarySensorEntityDescription(
    ViarisEntityDescription, BinarySensorEntityDescription
):
    """Binary sensor description for Viaris."""

    domain: str = "binary_sensor"
    is_on_fn: Callable[[int], bool] = lambda state: False


BINARY_SENSORS: tuple[ViarisBinarySensorEntityDescription, ...] = (
    ViarisBinarySensorEntityDescription(
        key="plugged_conn1",
        translation_key="plugged_conn1",
        device_class=BinarySensorDeviceClass.PLUG,
        is_on_fn=lambda state: state in PLUGGED_STATES,
    ),
    ViarisBinarySensorEntityDescription(
        key="charging_conn1",
        translation_key="charging_conn1",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        is_on_fn=lambda state: state in (5, 6),
    ),
    ViarisBinarySensorEntityDescription(
        key="error_conn1",
        translation_key="error_conn1",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=lambda state: state in ERROR_STATES,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViarisConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the binary sensors."""
    hub = entry.runtime_data
    async_add_entities(ViarisBinarySensor(hub, d) for d in BINARY_SENSORS)


class ViarisBinarySensor(ViarisEntity, BinarySensorEntity):
    """State of connector 1 as a yes/no value."""

    entity_description: ViarisBinarySensorEntityDescription
    _sources = ("rt",)

    def __init__(
        self, hub: ViarisHub, description: ViarisBinarySensorEntityDescription
    ) -> None:
        """Initialize."""
        super().__init__(hub, description)
        self._attr_is_on = None

    @property
    def available(self) -> bool:
        """Available while real-time data is fresh."""
        return self.hub.rt_fresh and self._attr_is_on is not None

    @callback
    def _update_from_hub(self) -> None:
        state = self.hub.connector_state(1)
        self._attr_is_on = None if state is None else self.entity_description.is_on_fn(state)
