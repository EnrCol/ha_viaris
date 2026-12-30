"""Numbers for Viaris.

0.4.0:
- the current limit shows the value the charger really has (``assignment`` in
  the real-time frame) and survives restarts, instead of starting at 0;
- the real-time period and timeout are stored in the config entry options
  instead of a YAML file inside the integration folder.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import logging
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
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ViarisConfigEntry, ViarisEntityDescription
from .const import (
    CONF_RT_PERIOD,
    CONF_RT_TIMEOUT,
    CURRENT_CHECK_ATTEMPTS,
    CURRENT_CHECK_SECONDS,
    CURRENT_LIMIT_CONN1_KEY,
    CURRENT_LIMIT_CONN2_KEY,
    DEFAULT_CURRENT_MA,
    PERIOD_RT_KEY,
    TIMEOUT_RT_KEY,
)
from .entity import ViarisEntity
from .hub import ViarisHub, signal_update

_LOGGER = logging.getLogger(__name__)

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
        self._check: asyncio.Task[None] | None = None

    @property
    def available(self) -> bool:
        """Available while real-time data is fresh."""
        return self.hub.rt_fresh

    async def async_added_to_hass(self) -> None:
        """Restore the last value and re-send it when the charger reboots."""
        if (last := await self.async_get_last_number_data()) is not None:
            if last.native_value is not None and last.native_value >= MIN_CURRENT:
                self._attr_native_value = last.native_value
        # Before the first frame is read, which could bring the charger default
        self._start_check()
        self.async_on_remove(self._cancel_check)
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_update(self.hub.serial, "online"),
                self._start_check,
            )
        )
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
    def _start_check(self) -> None:
        """Data starts to flow: was the charger restarted meanwhile?

        A restart while Home Assistant (or the broker) is down is not
        announced later, and the charger would stay at 32 A.
        """
        self._cancel_check()
        if self.hub.host and self._attr_native_value is not None:
            self._check = self.hub.entry.async_create_background_task(
                self.hass,
                self._async_check_current(self._attr_native_value),
                f"viaris current check {self.entity_id}",
            )

    @callback
    def _cancel_check(self) -> None:
        if self._check is not None:
            self._check.cancel()
            self._check = None

    async def _async_check_current(self, wanted: float) -> None:
        """Compare the value set on the charger with the one shown here."""
        connector = self.entity_description.connector or 1
        found: int | None = None
        for attempt in range(CURRENT_CHECK_ATTEMPTS):
            if attempt:
                await asyncio.sleep(CURRENT_CHECK_SECONDS)
            try:
                found = await self.hub.async_get_set_current(connector)
            except HomeAssistantError as err:
                # The web server starts later than MQTT
                _LOGGER.debug("Cannot read the current setting: %s", err)
                continue
            break
        if found is None or found == round(wanted * 1000):
            return
        if found == DEFAULT_CURRENT_MA:
            _LOGGER.warning(
                "%s is at its default current (32 A) after a restart: setting %s A again",
                self.hub.serial, wanted,
            )
            await self.hub.async_set_current(connector, wanted)
        elif found >= MIN_CURRENT * 1000:
            # Changed from the app or the web page while we were not listening
            self._attr_native_value = round(found / 1000, 1)
            self.async_write_ha_state()

    @callback
    def _update_from_hub(self) -> None:
        """Show the current *set* on the charger.

        ``now.assignment`` is the current the charger allows right now: equal
        to the set value, or lower while the power modulator is limiting. Adopt
        it only when the charger is not limiting, so the value set from Home
        Assistant (or the app) is not overwritten by a temporary limit.
        """
        if self._check is not None and not self._check.done():
            return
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
        self._cancel_check()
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
