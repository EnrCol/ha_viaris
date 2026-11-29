"""Phase mode selector for Viaris (0.5.0).

The charger has no "force single/three phase" command. It switches phases
by itself based on the available power, with two settings in its local web
API (``modules/modulator``):

- ``switchEnabled``: automatic phase switching on/off;
- ``unswitchCurrent``: the switching threshold, in mA at 230 V.

The selector maps three modes onto them:

- auto:         switching on, threshold = configured watts (default 5000 W)
- single_phase: switching on, threshold = 7360 W (32 A), never three-phase
- three_phase:  switching off

Saving makes the charger restart, so the mode can only be changed while no
charging session is running. The new mode applies from the next session.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ViarisConfigEntry, ViarisEntityDescription
from .const import (
    CONF_PHASE_THRESHOLD,
    DEFAULT_PHASE_THRESHOLD,
    NOMINAL_VOLTAGE,
    PHASE_MODE_AUTO,
    PHASE_MODE_SINGLE,
    PHASE_MODE_THREE,
    PHASE_MODES,
    SINGLE_PHASE_MAX_W,
)
from .entity import ViarisEntity
from .hub import ViarisHub

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(minutes=10)
SINGLE_PHASE_MA = round(SINGLE_PHASE_MAX_W / NOMINAL_VOLTAGE * 1000)


@dataclass(frozen=True, kw_only=True)
class ViarisSelectEntityDescription(ViarisEntityDescription, SelectEntityDescription):
    """Select description for Viaris."""

    domain: str = "select"


PHASE_MODE = ViarisSelectEntityDescription(
    key="phase_mode",
    translation_key="phase_mode",
    icon="mdi:sine-wave",
    entity_category=EntityCategory.CONFIG,
    options=list(PHASE_MODES),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViarisConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the selector only when the charger web address is configured."""
    hub = entry.runtime_data
    if hub.host:
        async_add_entities([ViarisPhaseMode(hub, PHASE_MODE)], update_before_add=True)


def threshold_ma(hub: ViarisHub) -> int:
    """Configured automatic switching threshold, in mA."""
    watts = int(hub.entry.options.get(CONF_PHASE_THRESHOLD, DEFAULT_PHASE_THRESHOLD))
    return round(watts / NOMINAL_VOLTAGE * 1000)


def mode_from_cfg(cfg: dict[str, Any]) -> str | None:
    """Map the modulator configuration to a mode."""
    if "switchEnabled" not in cfg:
        return None
    if not cfg["switchEnabled"]:
        return PHASE_MODE_THREE
    if int(cfg.get("unswitchCurrent") or 0) >= SINGLE_PHASE_MA:
        return PHASE_MODE_SINGLE
    return PHASE_MODE_AUTO


class ViarisPhaseMode(ViarisEntity, SelectEntity):
    """Single/three phase mode, through the charger local web API."""

    entity_description: ViarisSelectEntityDescription
    _attr_should_poll = True

    def __init__(self, hub: ViarisHub, description: ViarisSelectEntityDescription) -> None:
        """Initialize."""
        super().__init__(hub, description)
        self._cfg: dict[str, Any] = {}
        self._attr_current_option = None
        self._attr_available = False
        self._quiet_until = 0.0

    async def async_update(self) -> None:
        """Read the current setting from the charger."""
        # Right after a write the charger restarts: keep the new value for a
        # while instead of reading a stale one or failing.
        if time.monotonic() < self._quiet_until:
            return
        try:
            self._cfg = await self.hub.async_get_modulator_cfg()
        except HomeAssistantError as err:
            _LOGGER.debug("Cannot read phase mode: %s", err)
            self._attr_available = False
            return
        self._attr_available = True
        self._attr_current_option = mode_from_cfg(self._cfg)
        self._attr_extra_state_attributes = {
            "switching_threshold_w": round(
                int(self._cfg.get("unswitchCurrent") or 0) * NOMINAL_VOLTAGE / 1000
            ),
            "limit_power_w": self._cfg.get("limitPower"),
        }

    async def async_select_option(self, option: str) -> None:
        """Write the new mode; refused while a session is running."""
        if not self._cfg:
            await self.async_update()
        cfg = {
            "limitPower": self._cfg.get("limitPower"),
            "limitPowerByPhase": self._cfg.get("limitPowerByPhase"),
            "switchEnabled": option != PHASE_MODE_THREE,
            "unswitchCurrent": int(self._cfg.get("unswitchCurrent") or threshold_ma(self.hub)),
        }
        if option == PHASE_MODE_AUTO:
            cfg["unswitchCurrent"] = threshold_ma(self.hub)
        elif option == PHASE_MODE_SINGLE:
            cfg["unswitchCurrent"] = SINGLE_PHASE_MA
        if cfg["limitPower"] is None or cfg["limitPowerByPhase"] is None:
            raise HomeAssistantError("Cannot read the current charger limits")
        await self.hub.async_set_modulator_cfg(cfg)
        self._quiet_until = time.monotonic() + 120
        self._cfg.update(cfg)
        self._attr_current_option = option
        self.async_write_ha_state()
