"""Start/stop switches for Viaris.

0.4.0: the switch shows the real charging state (connector state Charging or
Charging: power limit) from the real-time frame instead of an optimistic
guess that went back to "unknown" after every restart.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ViarisConfigEntry, ViarisEntityDescription
from .const import (
    START_STOP_CONN1_KEY,
    START_STOP_CONN2_KEY,
    STATE_CHARGING,
    STATE_CHARGING_POWER_LIMIT,
)
from .entity import ViarisEntity
from .hub import ViarisHub

CHARGING_STATES = (STATE_CHARGING, STATE_CHARGING_POWER_LIMIT)


@dataclass(frozen=True, kw_only=True)
class ViarisSwitchEntityDescription(ViarisEntityDescription, SwitchEntityDescription):
    """Switch entity description for Viaris."""

    domain: str = "switch"
    connector: int = 1


SWITCHES: tuple[ViarisSwitchEntityDescription, ...] = (
    ViarisSwitchEntityDescription(
        key=START_STOP_CONN1_KEY,
        name="Start connector 1 charging",
        translation_key="start_stop_con1",
        entity_category=EntityCategory.CONFIG,
        icon="mdi:flash",
        connector=1,
    ),
    ViarisSwitchEntityDescription(
        key=START_STOP_CONN2_KEY,
        name="Start connector 2 charging",
        translation_key="start_stop_con2",
        entity_category=EntityCategory.CONFIG,
        icon="mdi:flash",
        connector=2,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViarisConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the switches."""
    hub = entry.runtime_data
    async_add_entities(
        ViarisSwitch(hub, d)
        for d in SWITCHES
        if d.connector == 1 or hub.has_connector2
    )


class ViarisSwitch(ViarisEntity, SwitchEntity):
    """Start or stop charging on a connector."""

    entity_description: ViarisSwitchEntityDescription
    _sources = ("rt",)

    @property
    def available(self) -> bool:
        """Available while real-time data is fresh."""
        return self.hub.rt_fresh and self._attr_is_on is not None

    @callback
    def _update_from_hub(self) -> None:
        element = self.hub.connector(self.entity_description.connector)
        if element is None or element.get("state") is None:
            self._attr_is_on = None
            return
        try:
            self._attr_is_on = int(element["state"]) in CHARGING_STATES
        except (TypeError, ValueError):
            self._attr_is_on = None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start charging."""
        await self.hub.async_start_stop(self.entity_description.connector, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop charging."""
        await self.hub.async_start_stop(self.entity_description.connector, False)
