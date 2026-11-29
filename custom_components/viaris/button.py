"""Button for Viaris: re-send the real-time stream request."""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.button import (
    ButtonDeviceClass,
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ViarisConfigEntry, ViarisEntityDescription
from .const import SEND_CFG_RT
from .entity import ViarisEntity


@dataclass(frozen=True, kw_only=True)
class ViarisButtonEntityDescription(ViarisEntityDescription, ButtonEntityDescription):
    """Button entity description for Viaris."""

    domain: str = "button"


BUTTONS: tuple[ViarisButtonEntityDescription, ...] = (
    ViarisButtonEntityDescription(
        key=SEND_CFG_RT,
        name="Send rt config",
        translation_key="send_cfg_rt",
        device_class=ButtonDeviceClass.UPDATE,
        entity_category=EntityCategory.CONFIG,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViarisConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the button."""
    hub = entry.runtime_data
    async_add_entities(ViarisButton(hub, d) for d in BUTTONS)


class ViarisButton(ViarisEntity, ButtonEntity):
    """Ask the charger to (re)start the real-time stream."""

    entity_description: ViarisButtonEntityDescription

    async def async_press(self) -> None:
        """Send the real-time configuration."""
        await self.hub.async_request_rt()
        await self.hub.async_request_static_data()
