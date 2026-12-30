"""Sensors for Viaris.

0.4.0: every sensor reads the data already parsed by the hub. Entity ids,
names, units and value formats are unchanged from 0.3.x so automations and
dashboards keep working.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import ViarisConfigEntry, ViarisEntityDescription
from .const import (
    ACTIVE_ENERGY_CONN1_KEY,
    ACTIVE_ENERGY_CONN2_KEY,
    ACTIVE_POWER_CONN1_KEY,
    ACTIVE_POWER_CONN2_KEY,
    CONNECTOR2_KEYS,
    CONTAX_D0613_KEY,
    CURRENT_MAX_POWER_KEY,
    ETHERNET_KEY,
    EVSE_POWER_KEY,
    FIRMWARE_APP_KEY,
    FV_POWER_KEY,
    FW_CORTEX_VERSION_KEY,
    FW_POT_VERSION_KEY,
    GRID_POWER_KEY,
    HARDWARE_VERSION_KEY,
    HOME_POWER_KEY,
    HW_POT_VERSION_KEY,
    KEEP_ALIVE_KEY,
    KVARH_UNITS,
    LIMIT_POWER_KEY,
    MAC_KEY,
    MAX_POWER_KEY,
    MODBUS_KEY,
    MODEL_COMBIPLUS,
    MODEL_KEY,
    MQTT_CLIENT_ID_KEY,
    MQTT_PORT_KEY,
    MQTT_QOS_KEY,
    MQTT_URL_KEY,
    MQTT_USER_KEY,
    OCPP_KEY,
    OVERLOAD_REL_KEY,
    PING_KEY,
    REACTIVE_ENERGY_CONN1_KEY,
    REACTIVE_ENERGY_CONN2_KEY,
    REACTIVE_POWER_CONN1_KEY,
    REACTIVE_POWER_CONN2_KEY,
    RFID_KEY,
    SCHUKO_KEY,
    SELECTOR_POWER_KEY,
    SERIAL_KEY,
    SOLAR_KEY,
    SPL_KEY,
    STATE_CONN1_KEY,
    STATE_CONN2_KEY,
    TMC100_KEY,
    TOTAL_CURRENT_KEY,
    TOTAL_POWER_KEY,
    USER_CONN1_KEY,
    USER_CONN2_KEY,
    ChargerStatusCodes,
)
from .entity import ViarisEntity
from .hub import ViarisHub, signal_update

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class ViarisSensorEntityDescription(ViarisEntityDescription, SensorEntityDescription):
    """Describes a Viaris sensor."""

    domain: str = "sensor"
    source: str = "rt"
    value_fn: Callable[[ViarisHub], Any] = lambda hub: None
    # Create the sensor only once this key appears in the real-time frame.
    requires_rt_key: str | None = None


# ----------------------------------------------------------------------
# Value helpers (same output as 0.3.x)
# ----------------------------------------------------------------------
def _rt(hub: ViarisHub, key: str) -> Any:
    return (hub.rt or {}).get(key)


def _kw(value: Any) -> float | None:
    if value is None:
        return None
    return round(float(value) / 1000, 2)


def _status(hub: ViarisHub, index: int) -> str | None:
    if hub.rt is None:
        return None
    element = hub.connector(index)
    if element is None:
        return "Disabled"
    if element.get("state") is None:
        return None
    name = element.get("connectorName", "")
    table = ChargerStatusCodes.schuko if name.startswith("schuko") else ChargerStatusCodes.mennekes
    try:
        return table[int(element.get("state"))]
    except (KeyError, TypeError, ValueError):
        return "Unknown"


def _now(hub: ViarisHub, index: int, key: str) -> Any:
    element = hub.connector(index)
    if element is None:
        return None
    return (element.get("now") or {}).get(key)


def _triple(values: Any, unit: str) -> str | None:
    if not isinstance(values, list) or len(values) < 3:
        return None
    a, b, c = (float(x) / 1000 for x in values[:3])
    return f"[{a:.2f}, {b:.2f}, {c:.2f}] {unit}"


def _detected(hub: ViarisHub, key: str) -> str | None:
    value = _rt(hub, key)
    if value is None:
        return None
    return "enable" if value is True else "disable"


def _boot(hub: ViarisHub, key: str) -> Any:
    return (hub.boot or {}).get(key)


def _flag(hub: ViarisHub, key: str) -> str | None:
    value = _boot(hub, key)
    if value is None:
        return None
    return "Enable" if value is True else "Disable"


def _schuko(hub: ViarisHub) -> str | None:
    if hub.boot is None:
        return None
    if hub.model == MODEL_COMBIPLUS:
        return "Unknown"
    return "Yes" if hub.boot.get("schuko") is True else "No"


def _mqtt(hub: ViarisHub, key: str) -> Any:
    return (hub.mqtt_cfg or {}).get(key)


def _user(hub: ViarisHub, index: int) -> str | None:
    data = hub.evsm.get(index)
    if data is None:
        return None
    return (data.get("stat") or {}).get("user")


def _phase(values: Any, index: int, scale: float = 1.0) -> float | None:
    if not isinstance(values, list) or len(values) <= index:
        return None
    try:
        return round(float(values[index]) * scale, 2)
    except (TypeError, ValueError):
        return None


def _session_energy(hub: ViarisHub) -> float | None:
    for spl in (hub.rt or {}).get("splElements") or []:
        if spl.get("chargeEnergy") is not None:
            return round(float(spl["chargeEnergy"]) / 1000, 3)
    process = hub.charge_process(1) or {}
    start = (process.get("start") or {}).get("active")
    now = _now(hub, 1, "active")
    if start is None or now is None:
        return None
    return round((float(now) - float(start)) / 1000, 3)


def _session_start(hub: ViarisHub) -> Any:
    process = hub.charge_process(1) or {}
    stamp = (process.get("start") or {}).get("timestamp")
    if not stamp:
        return None
    return dt_util.utc_from_timestamp(int(stamp))


def _per_phase(prefix: str, key_fmt: str, unit: Any, device_class: Any,
               fn: Callable[[ViarisHub, int], Any], enabled: bool = True,
               ) -> tuple[ViarisSensorEntityDescription, ...]:
    return tuple(
        ViarisSensorEntityDescription(
            key=key_fmt.format(n=i + 1),
            translation_key=f"{prefix}_l{i + 1}",
            native_unit_of_measurement=unit,
            device_class=device_class,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC if not enabled else None,
            entity_registry_enabled_default=enabled,
            value_fn=(lambda h, i=i: fn(h, i)),
        )
        for i in range(3)
    )


# ----------------------------------------------------------------------
# Descriptions
# ----------------------------------------------------------------------
DIAG = EntityCategory.DIAGNOSTIC

SENSORS: tuple[ViarisSensorEntityDescription, ...] = (
    # Real-time frame -----------------------------------------------------
    ViarisSensorEntityDescription(
        key=STATE_CONN1_KEY, translation_key="status_con1",
        entity_category=DIAG, value_fn=lambda h: _status(h, 1),
    ),
    ViarisSensorEntityDescription(
        key=STATE_CONN2_KEY, translation_key="status_con2",
        entity_category=DIAG, value_fn=lambda h: _status(h, 2),
    ),
    ViarisSensorEntityDescription(
        key=ACTIVE_ENERGY_CONN1_KEY, translation_key="active_en_con1", icon="mdi:lightning-bolt",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY, state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=DIAG, value_fn=lambda h: _kw(_now(h, 1, "active")),
    ),
    ViarisSensorEntityDescription(
        key=ACTIVE_ENERGY_CONN2_KEY, translation_key="active_en_con2", icon="mdi:lightning-bolt",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY, state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=DIAG, value_fn=lambda h: _kw(_now(h, 2, "active")),
    ),
    ViarisSensorEntityDescription(
        key=REACTIVE_ENERGY_CONN1_KEY, translation_key="reactive_en_con1", icon="mdi:lightning-bolt",
        native_unit_of_measurement=KVARH_UNITS, state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=DIAG, value_fn=lambda h: _kw(_now(h, 1, "reactive")),
    ),
    ViarisSensorEntityDescription(
        key=REACTIVE_ENERGY_CONN2_KEY, translation_key="reactive_en_con2", icon="mdi:lightning-bolt",
        native_unit_of_measurement=KVARH_UNITS, state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=DIAG, value_fn=lambda h: _kw(_now(h, 2, "reactive")),
    ),
    ViarisSensorEntityDescription(
        key=EVSE_POWER_KEY, translation_key="evse_power",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER, state_class=SensorStateClass.MEASUREMENT,
        entity_category=DIAG, value_fn=lambda h: _kw(_rt(h, "evsePower")),
    ),
    ViarisSensorEntityDescription(
        key=TOTAL_CURRENT_KEY, translation_key="total_current",
        icon="mdi:current-ac", entity_category=DIAG,
        value_fn=lambda h: _triple(_rt(h, "totalCurrent"), "A"),
    ),
    ViarisSensorEntityDescription(
        key=HOME_POWER_KEY, translation_key="home_power",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER, state_class=SensorStateClass.MEASUREMENT,
        entity_category=DIAG, value_fn=lambda h: _kw(_rt(h, "homePower")),
    ),
    ViarisSensorEntityDescription(
        key=TOTAL_POWER_KEY, translation_key="total_power",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER, state_class=SensorStateClass.MEASUREMENT,
        entity_category=DIAG, value_fn=lambda h: _kw(_rt(h, "totalPower")),
    ),
    ViarisSensorEntityDescription(
        key=FV_POWER_KEY, translation_key="fv_power",
        icon="mdi:solar-power-variant", native_unit_of_measurement=UnitOfPower.KILO_WATT,
        entity_category=DIAG, requires_rt_key="fvPower",
        value_fn=lambda h: _kw(_rt(h, "fvPower")),
    ),
    ViarisSensorEntityDescription(
        key=TMC100_KEY, translation_key="secondary_meter",
        icon="mdi:meter-electric", value_fn=lambda h: _detected(h, "mbusDetected"),
    ),
    ViarisSensorEntityDescription(
        key=CONTAX_D0613_KEY, translation_key="main_meter",
        icon="mdi:meter-electric-outline", value_fn=lambda h: _detected(h, "ctxDetected"),
    ),
    ViarisSensorEntityDescription(
        key=OVERLOAD_REL_KEY, translation_key="overload",
        icon="mdi:checkbox-blank-circle", state_class=SensorStateClass.MEASUREMENT,
        entity_category=DIAG,
        value_fn=lambda h: None if _rt(h, "relOverload") is None else round(float(_rt(h, "relOverload")), 2),
    ),
    ViarisSensorEntityDescription(
        key=ACTIVE_POWER_CONN1_KEY, translation_key="active_pw_con1", icon="mdi:flash", entity_category=DIAG,
        value_fn=lambda h: _triple(_now(h, 1, "aPow"), "kW"),
    ),
    ViarisSensorEntityDescription(
        key=ACTIVE_POWER_CONN2_KEY, translation_key="active_pw_con2", icon="mdi:flash", entity_category=DIAG,
        value_fn=lambda h: _triple(_now(h, 2, "aPow"), "kW"),
    ),
    ViarisSensorEntityDescription(
        key=REACTIVE_POWER_CONN1_KEY, translation_key="reactive_pw_con1", icon="mdi:flash", entity_category=DIAG,
        value_fn=lambda h: _triple(_now(h, 1, "rPow"), "kVar"),
    ),
    ViarisSensorEntityDescription(
        key=REACTIVE_POWER_CONN2_KEY, translation_key="reactive_pw_con2", icon="mdi:flash", entity_category=DIAG,
        value_fn=lambda h: _triple(_now(h, 2, "rPow"), "kVar"),
    ),
    ViarisSensorEntityDescription(
        key=CURRENT_MAX_POWER_KEY, translation_key="current_max_pw",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER, state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda h: _kw(_rt(h, "maxPower")),
    ),
    ViarisSensorEntityDescription(
        key=GRID_POWER_KEY, translation_key="grid_pw",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER, state_class=SensorStateClass.MEASUREMENT,
        requires_rt_key="instPower", value_fn=lambda h: _kw(_rt(h, "instPower")),
    ),
    # Connector values ----------------------------------------------------
    ViarisSensorEntityDescription(
        key=USER_CONN1_KEY, translation_key="user_con1",
        icon="mdi:account-card", entity_category=DIAG, source="evsm1",
        value_fn=lambda h: _user(h, 1),
    ),
    ViarisSensorEntityDescription(
        key=USER_CONN2_KEY, translation_key="user_con2",
        icon="mdi:account-card", entity_category=DIAG, source="evsm2",
        value_fn=lambda h: _user(h, 2),
    ),
    # Boot data (charger identity and options) ----------------------------
    ViarisSensorEntityDescription(
        key=FIRMWARE_APP_KEY, translation_key="fw_app",
        icon="mdi:content-save", entity_category=DIAG, source="boot",
        value_fn=lambda h: _boot(h, "fwv"),
    ),
    ViarisSensorEntityDescription(
        key=HARDWARE_VERSION_KEY, translation_key="hd_version",
        icon="mdi:select-inverse", entity_category=DIAG, source="boot",
        value_fn=lambda h: _boot(h, "hwv"),
    ),
    ViarisSensorEntityDescription(
        key=FW_POT_VERSION_KEY, translation_key="fw_pw_version",
        icon="mdi:content-save", entity_category=DIAG, source="boot",
        value_fn=lambda h: _boot(h, "fwv_pot"),
    ),
    ViarisSensorEntityDescription(
        key=HW_POT_VERSION_KEY, translation_key="hd_pot_version",
        icon="mdi:select-inverse", entity_category=DIAG, source="boot",
        value_fn=lambda h: _boot(h, "hwv_pot"),
    ),
    ViarisSensorEntityDescription(
        key=FW_CORTEX_VERSION_KEY, translation_key="fw_cortex_version", icon="mdi:content-save", entity_category=DIAG,
        source="boot", value_fn=lambda h: _boot(h, "fwv_cortex"),
    ),
    ViarisSensorEntityDescription(
        key=SCHUKO_KEY, translation_key="schuko_present",
        icon="mdi:power-socket-de", entity_category=DIAG, source="boot",
        entity_registry_enabled_default=False, value_fn=_schuko,
    ),
    ViarisSensorEntityDescription(
        key=RFID_KEY, translation_key="rfid", icon="mdi:credit-card-wireless",
        entity_category=DIAG, source="boot", entity_registry_enabled_default=False,
        value_fn=lambda h: _flag(h, "rfid"),
    ),
    ViarisSensorEntityDescription(
        key=ETHERNET_KEY, translation_key="ethernet", icon="mdi:ethernet",
        entity_category=DIAG, source="boot", entity_registry_enabled_default=False,
        value_fn=lambda h: _flag(h, "ethernet"),
    ),
    ViarisSensorEntityDescription(
        key=SPL_KEY, translation_key="spl", icon="mdi:sitemap",
        entity_category=DIAG, source="boot", entity_registry_enabled_default=False,
        value_fn=lambda h: _flag(h, "spl"),
    ),
    ViarisSensorEntityDescription(
        key=OCPP_KEY, translation_key="ocpp", icon="mdi:lightning-bolt-circle",
        entity_category=DIAG, source="boot", entity_registry_enabled_default=False,
        value_fn=lambda h: _flag(h, "ocpp"),
    ),
    ViarisSensorEntityDescription(
        key=MODBUS_KEY, translation_key="modbus", icon="mdi:lan",
        entity_category=DIAG, source="boot", entity_registry_enabled_default=False,
        value_fn=lambda h: _flag(h, "modbus"),
    ),
    ViarisSensorEntityDescription(
        key=SOLAR_KEY, translation_key="solar", icon="mdi:solar-power",
        entity_category=DIAG, source="boot", entity_registry_enabled_default=False,
        value_fn=lambda h: _flag(h, "solar"),
    ),
    ViarisSensorEntityDescription(
        key=SERIAL_KEY, translation_key="serial_number", icon="mdi:ev-station",
        entity_category=DIAG, source="boot", value_fn=lambda h: _boot(h, "serial"),
    ),
    ViarisSensorEntityDescription(
        key=MODEL_KEY, translation_key="model", icon="mdi:ev-station",
        entity_category=DIAG, source="boot", value_fn=lambda h: _boot(h, "model"),
    ),
    ViarisSensorEntityDescription(
        key=MAC_KEY, translation_key="mac", icon="mdi:checkbox-marked-outline",
        entity_category=DIAG, source="boot", value_fn=lambda h: _boot(h, "mac"),
    ),
    ViarisSensorEntityDescription(
        key=MAX_POWER_KEY, translation_key="max_power",
        device_class=SensorDeviceClass.POWER, native_unit_of_measurement=UnitOfPower.KILO_WATT,
        source="boot", value_fn=lambda h: _kw(_boot(h, "maxPower")),
    ),
    ViarisSensorEntityDescription(
        key=LIMIT_POWER_KEY, translation_key="limit_power",
        device_class=SensorDeviceClass.POWER, native_unit_of_measurement=UnitOfPower.KILO_WATT,
        source="boot", value_fn=lambda h: _kw(_boot(h, "limitPower")),
    ),
    ViarisSensorEntityDescription(
        key=SELECTOR_POWER_KEY, translation_key="selector_power",
        icon="mdi:selection-ellipse-remove", native_unit_of_measurement=UnitOfPower.KILO_WATT,
        source="boot", value_fn=lambda h: _kw(_boot(h, "selectorPower")),
    ),
    # MQTT client configuration ------------------------------------------
    ViarisSensorEntityDescription(
        key=KEEP_ALIVE_KEY, translation_key="keep_alive",
        icon="mdi:clock-time-two-outline", entity_category=DIAG, source="mqtt_cfg",
        entity_registry_enabled_default=False, value_fn=lambda h: _mqtt(h, "keepAlive"),
    ),
    ViarisSensorEntityDescription(
        key=MQTT_PORT_KEY, translation_key="port", icon="mdi:hdmi-port",
        entity_category=DIAG, source="mqtt_cfg", entity_registry_enabled_default=False,
        value_fn=lambda h: _mqtt(h, "mqttPort"),
    ),
    ViarisSensorEntityDescription(
        key=MQTT_QOS_KEY, translation_key="qos",
        icon="mdi:checkbox-marked-outline", entity_category=DIAG, source="mqtt_cfg",
        entity_registry_enabled_default=False, value_fn=lambda h: _mqtt(h, "qos"),
    ),
    ViarisSensorEntityDescription(
        key=MQTT_CLIENT_ID_KEY, translation_key="client",
        icon="mdi:account", entity_category=DIAG, source="mqtt_cfg",
        entity_registry_enabled_default=False, value_fn=lambda h: _mqtt(h, "mqttClientId"),
    ),
    ViarisSensorEntityDescription(
        key=MQTT_USER_KEY, translation_key="user", icon="mdi:account",
        entity_category=DIAG, source="mqtt_cfg", entity_registry_enabled_default=False,
        value_fn=lambda h: _mqtt(h, "mqttUser"),
    ),
    ViarisSensorEntityDescription(
        key=PING_KEY, translation_key="ping",
        icon="mdi:access-point", entity_category=DIAG, source="mqtt_cfg",
        entity_registry_enabled_default=False, value_fn=lambda h: _mqtt(h, "pingInterval"),
    ),
    ViarisSensorEntityDescription(
        key=MQTT_URL_KEY, translation_key="url", icon="mdi:web",
        entity_category=DIAG, source="mqtt_cfg", entity_registry_enabled_default=False,
        value_fn=lambda h: _mqtt(h, "mqttUrl"),
    ),
)


# 0.5.0: numeric per-phase values, phases in use, charging session -------
SENSORS_050: tuple[ViarisSensorEntityDescription, ...] = (
    *_per_phase("grid_power", "grid_power_l{n}", UnitOfPower.WATT, SensorDeviceClass.POWER,
                lambda h, i: _phase(_rt(h, "totalPowerByPhase"), i)),
    *_per_phase("grid_current", "grid_current_l{n}", UnitOfElectricCurrent.AMPERE,
                SensorDeviceClass.CURRENT, lambda h, i: _phase(_rt(h, "totalCurrent"), i, 0.001)),
    *_per_phase("ev_current", "ev_current_l{n}", UnitOfElectricCurrent.AMPERE,
                SensorDeviceClass.CURRENT, lambda h, i: _phase(_now(h, 1, "current"), i, 0.001)),
    *_per_phase("ev_power", "ev_power_l{n}", UnitOfPower.WATT, SensorDeviceClass.POWER,
                lambda h, i: _phase(_now(h, 1, "aPow"), i), enabled=False),
    ViarisSensorEntityDescription(
        key="assigned_current", translation_key="assigned_current", icon="mdi:current-ac",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT, state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda h: h.assigned_current(1),
    ),
    ViarisSensorEntityDescription(
        key="phases_in_use", translation_key="phases_in_use", icon="mdi:sine-wave",
        state_class=SensorStateClass.MEASUREMENT, value_fn=lambda h: h.phases_in_use(),
    ),
    ViarisSensorEntityDescription(
        key="session_energy", translation_key="session_energy", icon="mdi:battery-charging",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY, state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2, value_fn=_session_energy,
    ),
    ViarisSensorEntityDescription(
        key="session_start", translation_key="session_start", icon="mdi:clock-start",
        device_class=SensorDeviceClass.TIMESTAMP, value_fn=_session_start,
    ),
)


def _wanted(hub: ViarisHub, description: ViarisSensorEntityDescription) -> bool:
    if description.key in CONNECTOR2_KEYS and not hub.has_connector2:
        return False
    if description.key == ETHERNET_KEY and not hub.has_ethernet:
        return False
    return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViarisConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensors."""
    hub = entry.runtime_data
    candidates = [d for d in (*SENSORS, *SENSORS_050) if _wanted(hub, d)]
    now = [d for d in candidates if d.requires_rt_key is None or d.requires_rt_key in (hub.rt or {})]
    later = [d for d in candidates if d not in now]
    async_add_entities(ViarisSensor(hub, d) for d in now)

    if not later:
        return

    @callback
    def _add_when_present() -> None:
        found = [d for d in later if d.requires_rt_key in (hub.rt or {})]
        for description in found:
            later.remove(description)
        if found:
            async_add_entities(ViarisSensor(hub, d) for d in found)
        if not later:
            unsub()

    unsub = async_dispatcher_connect(hass, signal_update(hub.serial, "rt"), _add_when_present)
    entry.async_on_unload(lambda: unsub() if later else None)


class ViarisSensor(ViarisEntity, SensorEntity):
    """A Viaris sensor."""

    entity_description: ViarisSensorEntityDescription

    def __init__(self, hub: ViarisHub, description: ViarisSensorEntityDescription) -> None:
        """Initialize the sensor."""
        super().__init__(hub, description)
        self._sources = (description.source,)

    @property
    def available(self) -> bool:
        """Real-time sensors go unavailable when the stream stops."""
        if self.entity_description.source == "rt" and not self.hub.rt_fresh:
            return False
        return self._attr_native_value is not None

    @callback
    def _update_from_hub(self) -> None:
        try:
            self._attr_native_value = self.entity_description.value_fn(self.hub)
        except (KeyError, TypeError, ValueError, IndexError) as err:
            _LOGGER.debug("Cannot read %s: %s", self.entity_description.key, err)
            self._attr_native_value = None
