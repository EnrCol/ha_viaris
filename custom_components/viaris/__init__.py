"""Viaris integration."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityDescription

from .const import BOOT_WAIT_SECONDS, CONNECTOR2_KEYS, ETHERNET_KEY
from .hub import ViarisHub

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BUTTON, Platform.NUMBER, Platform.SENSOR, Platform.SWITCH]

ViarisConfigEntry = ConfigEntry  # runtime_data: ViarisHub


@dataclass(frozen=True, kw_only=True)
class ViarisEntityDescription(EntityDescription):
    """Generic entity description for Viaris."""

    state: Callable | None = None
    attribute: str = "0"
    domain: str = "generic"
    disabled: bool | None = None
    disabled_reason: str | None = None


async def async_setup_entry(hass: HomeAssistant, entry: ViarisConfigEntry) -> bool:
    """Set up the VIARIS integration."""
    if not await mqtt.async_wait_for_mqtt_client(hass):
        raise ConfigEntryNotReady("MQTT is not available")

    hub = ViarisHub(hass, entry)
    await hub.async_start()
    if not await hub.async_wait_boot(BOOT_WAIT_SECONDS):
        await hub.async_stop()
        raise ConfigEntryNotReady(
            f"Charger {hub.serial} did not answer on MQTT within {BOOT_WAIT_SECONDS}s"
        )

    entry.runtime_data = hub
    _remove_absent_entities(hass, entry, hub)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ViarisConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_stop()
    return unload_ok


def _remove_absent_entities(
    hass: HomeAssistant, entry: ConfigEntry, hub: ViarisHub
) -> None:
    """Drop registry entries for hardware this charger does not have."""
    absent: set[str] = set()
    if not hub.has_connector2:
        absent.update(k.lower() for k in CONNECTOR2_KEYS)
    if not hub.has_ethernet:
        absent.add(ETHERNET_KEY.lower())
    if not absent:
        return
    registry = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        # unique_id format: <serial>-<domain>-<key>-<attribute>
        parts = reg_entry.unique_id.split("-")
        if len(parts) >= 3 and parts[2] in absent:
            _LOGGER.info(
                "Removing %s: the charger has no such hardware", reg_entry.entity_id
            )
            registry.async_remove(reg_entry.entity_id)
