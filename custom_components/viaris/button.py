"""Buttons for Viaris: refresh the data and restart the charger."""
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
from .const import REBOOT_KEY, SEND_CFG_RT
from .entity import ViarisEntity


@dataclass(frozen=True, kw_only=True)
class ViarisButtonEntityDescription(ViarisEntityDescription, ButtonEntityDescription):
    """Button entity description for Viaris."""

    domain: str = "button"


BUTTONS: tuple[ViarisButtonEntityDescription, ...] = (
    ViarisButtonEntityDescription(
        key=SEND_CFG_RT,
        translation_key="send_cfg_rt",
        device_class=ButtonDeviceClass.UPDATE,
        entity_category=EntityCategory.CONFIG,
    ),
)

REBOOT = ViarisButtonEntityDescription(
    key=REBOOT_KEY,
    translation_key="reboot",
    device_class=ButtonDeviceClass.RESTART,
    entity_category=EntityCategory.CONFIG,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViarisConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the buttons; restarting needs the charger web address."""
    hub = entry.runtime_data
    entities: list[ViarisEntity] = [ViarisButton(hub, d) for d in BUTTONS]
    if hub.host:
        entities.append(ViarisRebootButton(hub, REBOOT))
    async_add_entities(entities)


class ViarisButton(ViarisEntity, ButtonEntity):
    """Ask the charger to (re)start the real-time stream."""

    entity_description: ViarisButtonEntityDescription

    async def async_press(self) -> None:
        """Send the real-time configuration."""
        await self.hub.async_request_rt()
        await self.hub.async_request_static_data()


class ViarisRebootButton(ViarisEntity, ButtonEntity):
    """Restart the charger through its local web API."""

    entity_description: ViarisButtonEntityDescription

    async def async_press(self) -> None:
        """Restart the charger; refused while a session is running."""
        await self.hub.async_reboot()
