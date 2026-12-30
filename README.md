# Viaris EV charger for Home Assistant (fork)

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![Release](https://img.shields.io/github/v/release/EnrCol/ha_viaris)](https://github.com/EnrCol/ha_viaris/releases)

Home Assistant integration for **Orbis VIARIS UNI** and **VIARIS COMBIPLUS** chargers over MQTT.

This is a fork of [orbis-developers/home_assistant_viaris](https://github.com/orbis-developers/home_assistant_viaris)
(0.3.2). It keeps the same entity ids, names, units and value formats, so it can replace the original
integration without breaking automations or dashboards, and fixes several problems found in daily use.

## What is different from the original

**Fixes**
- **Reloading the integration no longer leaves the entities without data.** A single MQTT hub per charger
  keeps the real-time stream alive with a Home Assistant timer (no threads, no global state).
- **Stale data is not shown as valid.** Real-time entities become *unavailable* when the charger stops
  sending data (after `max(30 s, 3 × period + 5 s)`).
- **A connector stuck on an old reading is not trusted.** The charger can keep sending fresh grid values while
  the connector part stays on "Charging" after the car has left. When that reading is more than 60 s older than
  its frame, the state is read from the connector module; charging power is 0 if it is not charging, *unavailable*
  if it is.
- **The start/stop switch shows the real charging state** instead of an optimistic value that went back to
  *unknown* after every restart.
- **The current setting shows the value set on the charger**, survives restarts and is sent again after a
  charger reboot (the charger otherwise restarts at 32 A). With the charger web address it is also checked when
  data starts to flow: a charger back at 32 A gets the value again, any other value is shown as it is.
- Setup waits for the charger and retries if it does not answer. While waiting, the boot request is sent
  again every 3 s, so an answer lost during Home Assistant startup no longer delays setup by 20 s.

**Cleaner entity list**
- Connector 2 entities only on COMBIPLUS or with a Schuko socket; the Ethernet sensor only with the Ethernet
  option. Entities for hardware the charger does not have are removed.
- Solar-only sensors (*Grid power (solar)*, *Solar and battery power*) appear only when the charger sends
  their data.
- Feature-flag and MQTT-configuration sensors are diagnostic and disabled by default on new installs.

**New**
- Numeric per-phase sensors, phases in use, charging session, allowed current, charging limited.
- Binary sensors: vehicle plugged in, charging, charger error.
- **Phase mode selector** (Automatic / Single-phase only / Three-phase only) through the charger local
  web API.
- English and Italian translations.

## Installation

1. In Home Assistant open **Settings → Marketplace** (HACS on Home Assistant 2026.10 and older) and add this
   repository as a custom repository, category *Integration*: `https://github.com/EnrCol/ha_viaris`.
2. Download the latest release and restart Home Assistant.
3. The MQTT integration must already be configured. Configure the charger to publish to the same broker
   (charger web interface or Orbis app → MQTT).
4. The charger is discovered automatically on MQTT (topic `XEO/VIARIS/#`), or add it from
   **Settings → Devices & services → Add integration → Viaris** with its serial number (capital letters).

Replacing the original integration: remove the old files, install this fork in the same
`custom_components/viaris` folder and restart. The existing config entry and entities are kept.

## Options

**Settings → Devices & services → Viaris → Configure**

| Option | Meaning |
| ------ | ------- |
| Charger web address (IP) | Optional. Enables the phase mode selector, the restart button and the check of the current setting (local web API, same network as Home Assistant). |
| Single/three-phase threshold (W) | Power below which the charger stays single-phase in *Automatic* mode (1400–7360 W, default 5000 W). |

The real-time period and timeout are set with the *Real-time period* / *Real-time timeout* entities
(default 3 s and -1 = always).

## Entities

Entity ids are unchanged from the original integration (`<domain>.<serial>_<key>`). Names below are the
English ones; Italian names are used when Home Assistant is in Italian.

### Control
| Entity | Type | Notes |
| ------ | ---- | ----- |
| Charging connector 1 / 2 | switch | Start/stop; shows the real state (Charging / Charging: power limit). |
| Current setting connector 1 / 2 | number | 6–32 A, value set on the charger. |
| Phase mode | select | Only with the charger web address. See below. |
| Refresh data | button | Asks again for the real-time stream and the charger data. |
| Restart charger | button | Only with the charger web address. Refused while a session is running or when the charger state is unknown. |
| Real-time period / timeout | number | Configuration. |

### Charging and grid (real time)
| Entity | Unit | Notes |
| ------ | ---- | ----- |
| Status connector 1 / 2 | | Standby, Disconnected, Connected with permission, Charging, Charging: power limit, Paused charging, Charging finished, errors… (values in English, as in the original). |
| Charging power | kW | Charger power. |
| Allowed current | A | Current the charger allows right now: the set value, or lower while the power modulator limits. |
| Phases in use | | 0, 1 or 3. |
| Charging current L1/L2/L3 | A | |
| Charging power L1/L2/L3 | W | Disabled by default. |
| Session energy | kWh | Energy of the current/last session. |
| Session start | timestamp | |
| Grid power (main meter) | kW | Grid power measured by the main meter (e.g. TMC100). |
| Grid power L1/L2/L3 | W | |
| Grid current L1/L2/L3 | A | |
| Home power | kW | Grid power minus charging power. |
| Relative overload | | Load relative to the configured limit. |
| Active / reactive energy connector 1 / 2 | kWh / kVarh | |
| Main / secondary meter detected | | enable / disable. |
| Grid power (solar), Solar and battery power | kW | Only with the charger solar mode. |

### Binary sensors
Vehicle plugged in, Charging, Charger error, Charging limited (the power modulator is reducing the current).

### Charger information
Firmware and hardware versions, model, serial, MAC, max/contracted/selector power. Feature flags
(*RFID / OCPP / Modbus / Solar / SPL available*, *Schuko present*) and MQTT configuration are diagnostic
and disabled by default: the flags say whether the feature exists, not whether it is enabled.

## Phase mode selector

The charger has no command to force single- or three-phase charging. It switches by itself depending on the
available power, using two settings of its local web API (`modules/modulator`): automatic switching on/off
and the switching threshold. The selector maps three modes onto them:

| Mode | Charger setting |
| ---- | --------------- |
| Automatic | switching on, threshold from the options |
| Single-phase only | switching on, threshold 7360 W (32 A) |
| Three-phase only | switching off |

- Changes are **refused while a session is running** (charging, power limit or paused).
- The new mode applies from the **next charging session**.
- Two writes a few seconds apart can be rejected by the charger: wait a moment and try again.

## How the charger limits power

With a main meter (e.g. TMC100 at the grid connection) and the power modulator enabled, the charger never
exceeds the contracted power set on it: it lowers the current when the house consumes more and raises it
again up to the *current setting*, never above. *Charging limited* and *Allowed current* show when this
happens. Automations only need to choose the current setting; the charger protects the meter.

## Known limits

- The phase mode semantics (Three-phase only = switching off; Single-phase only = 7360 W threshold) are
  verified on the charger configuration, not yet across many charging sessions.
- The restart button uses the charger web API (`reset/sys`, type `hard`), found in the web interface of firmware
  7.7.34 and not tried on a real charger yet. It may not clear every fault that switching the power off clears.
- After writing the phase mode the selector keeps the new value for 2 minutes without re-reading the charger.
- Tested on a VIARIS UNI, firmware 7.7.34, Home Assistant 2026.11. COMBIPLUS support is inherited from the
  original code and not tested on a real device.

## Development

```bash
pip install pytest-homeassistant-custom-component
pytest
```

Tests use an anonymised real-time frame from a VIARIS UNI (`tests/fixtures/rt_charging.json`).

## Credits

Original integration by Orbis ([orbis-developers/home_assistant_viaris](https://github.com/orbis-developers/home_assistant_viaris)).
Product information: <https://iot.orbis.com.es/support/devices/uni/category/home-assistant>.
