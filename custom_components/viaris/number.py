"""Numbers for Viaris.

0.4.0:
- the current limit shows the value the charger really has (``assignment`` in
  the real-time frame) and survives restarts, instead of starting at 0;
- the real-time period and timeout are stored in the config entry options
  instead of a YAML file inside the integration folder.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
    RestoreNumber,
)
from homeassistant.const import EntityCategory, UnitOfElectricCurrent, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ViarisConfigEntry, ViarisEntityDescription
from .const import (
    CONF_RT_PERIOD,
    CONF_RT_TIMEOUT,
    CURRENT_LIMIT_CONN1_KEY,
    CURRENT_LIMIT_CONN2_KEY,
    PERIOD_RT_KEY,
    TIMEOUT_RT_KEY,
)
from .entity import ViarisEntity
from .hub import ViarisHub, signal_update

MIN_CURRENT = 6
MAX_CURRENT = 32


@dataclass(frozen=True, kw_only=True)
class ViarisNumberEntityDescription(ViarisEntityDescription, NumberEntityDescription):
    """Number entity description for Viaris."""

    domain: str = "number"
    connector: int | None = None
    option_key: str | None = None
    option_default: Callable[[ViarisHub], int] | None = None


NUMBERS: tuple[ViarisNumberEntityDescription, ...] = (
    ViarisNumberEntityDescription(
        key=CURRENT_LIMIT_CONN1_KEY,
        translation_key="curr_lim_conn1",
        device_class=NumberDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        native_min_value=MIN_CURRENT,
        native_max_value=MAX_CURRENT,
        native_step=0.1,
        mode=NumberMode.SLIDER,
        connector=1,
    ),
    ViarisNumberEntityDescription(
        key=CURRENT_LIMIT_CONN2_KEY,
        translation_key="curr_lim_conn2",
        device_class=NumberDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        native_min_value=MIN_CURRENT,
        native_max_value=MAX_CURRENT,
        native_step=0.1,
        mode=NumberMode.SLIDER,
        connector=2,
    ),
    ViarisNumberEntityDescription(
        key=PERIOD_RT_KEY,
        translation_key="period_rt",
        device_class=NumberDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        native_min_value=1,
        native_max_value=1000,
        native_step=1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        option_key=CONF_RT_PERIOD,
        option_default=lambda hub: hub.rt_period,
    ),
    ViarisNumberEntityDescription(
        key=TIMEOUT_RT_KEY,
        translation_key="timeout_rt",
        device_class=NumberDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        native_min_value=-1,
        native_max_value=1000,
        native_step=1,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        option_key=CONF_RT_TIMEOUT,
        option_default=lambda hub: hub.rt_timeout,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViarisConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the numbers."""
    hub = entry.runtime_data
    entities: list[ViarisEntity] = []
    for description in NUMBERS:
        if description.connector is not None:
            if description.connector == 2 and not hub.has_connector2:
                continue
            entities.append(ViarisCurrentLimit(hub, description))
        else:
            entities.append(ViarisOptionNumber(hub, description))
    async_add_entities(entities)


class ViarisCurrentLimit(ViarisEntity, RestoreNumber):
    """Charging current limit of a connector."""

    entity_description: ViarisNumberEntityDescription
    _sources = ("rt",)

    def __init__(self, hub: ViarisHub, description: ViarisNumberEntityDescription) -> None:
        """Initialize."""
        super().__init__(hub, description)
        self._attr_native_value = None

    @property
    def available(self) -> bool:
        """Available while real-time data is fresh."""
        return self.hub.rt_fresh

    async def async_added_to_hass(self) -> None:
        """Restore the last value and re-send it when the charger reboots."""
        if (last := await self.async_get_last_number_data()) is not None:
            if last.native_value is not None and last.native_value >= MIN_CURRENT:
                self._attr_native_value = last.native_value
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_update(self.hub.serial, "reboot"),
                self._handle_reboot,
            )
        )

    @callback
    def _handle_reboot(self) -> None:
        # After a reboot the charger goes back to its default current (32 A):
        # send again the value set from Home Assistant.
        if self._attr_native_value is not None:
            self.hass.async_create_task(
                self.hub.async_set_current(
                    self.entity_description.connector or 1, self._attr_native_value
                )
            )

    @callback
    def _update_from_hub(self) -> None:
        """Show the current *set* on the charger.

        ``now.assignment`` is the current the charger allows right now: equal
        to the set value, or lower while the power modulator is limiting. Adopt
        it only when the charger is not limiting, so the value set from Home
        Assistant (or the app) is not overwritten by a temporary limit.
        """
        connector = self.entity_description.connector or 1
        element = self.hub.connector(connector)
        if element is None:
            return
        if self.hub.charge_limited(connector):
            return
        if self.hub.connector_state(connector) not in (5, 6) and self._attr_native_value is not None:
            return
        assignment = (element.get("now") or {}).get("assignment")
        try:
            amps = float(assignment) / 1000
        except (TypeError, ValueError):
            return
        if amps >= MIN_CURRENT:
            self._attr_native_value = round(amps, 1)

    async def async_set_native_value(self, value: float) -> None:
        """Send the new current limit."""
        await self.hub.async_set_current(self.entity_description.connector or 1, value)
        self._attr_native_value = value
        self.async_write_ha_state()


class ViarisOptionNumber(ViarisEntity, NumberEntity):
    """Real-time stream setting stored in the entry options."""

    entity_description: ViarisNumberEntityDescription

    @property
    def native_value(self) -> float | None:
        """Current option value."""
        assert self.entity_description.option_default is not None
        return self.entity_description.option_default(self.hub)

    async def async_set_native_value(self, value: float) -> None:
        """Store the option and apply it."""
        entry = self.hub.entry
        options: dict[str, Any] = dict(entry.options)
        options[self.entity_description.option_key] = int(value)
        self.hass.config_entries.async_update_entry(entry, options=options)
        await self.hub.async_request_rt()
        self.async_write_ha_state()
