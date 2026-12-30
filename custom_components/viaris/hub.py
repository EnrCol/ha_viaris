"""MQTT hub for a Viaris charger.

One hub per config entry. It subscribes once to every topic the charger
publishes, parses each payload once and notifies the entities through the
dispatcher. It also keeps the real-time stream alive with a Home Assistant
timer (no threads) and knows when the data is stale.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
import logging
import time
from typing import Any

import aiohttp
from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.json import json_dumps
from homeassistant.util.json import json_loads

from .const import (
    BUSY_STATES,
    CHARGING_STATES,
    CONF_HOST,
    CONF_RT_PERIOD,
    CONF_RT_TIMEOUT,
    CONF_SERIAL_NUMBER,
    CONNECTOR_ANSWER_SECONDS,
    CONNECTOR_FROZEN_SECONDS,
    CONNECTOR_POLL_SECONDS,
    DEFAULT_RT_PERIOD,
    DEFAULT_RT_TIMEOUT,
    DEFAULT_TOPIC_PREFIX,
    MODEL_COMBIPLUS,
    MODEL_UNI,
    RT_STALE_MIN_SECONDS,
    SCHUKO_LOAD_STATE,
    SERIAL_PREFIX_UNI,
)

_LOGGER = logging.getLogger(__name__)

KEEPALIVE_INTERVAL = timedelta(seconds=2)
# While waiting for the boot data, ask again this often: during Home Assistant
# startup the first answer can arrive before the subscription is active.
BOOT_RETRY_SECONDS = 3


def signal_update(serial: str, source: str) -> str:
    """Dispatcher signal name for one data source of one charger."""
    return f"viaris_{serial.lower()}_{source}"


class ViarisHub:
    """Keep the MQTT state of one charger."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the hub."""
        self.hass = hass
        self.entry = entry
        self.serial: str = entry.data[CONF_SERIAL_NUMBER]
        base = f"{DEFAULT_TOPIC_PREFIX}0{self.serial[-5:]}"
        stat = f"{base}/stat/0/{self.serial}"
        get = f"{base}/get/0/{self.serial}"
        put = f"{base}/set/0/{self.serial}"

        if self.serial[0:5] == SERIAL_PREFIX_UNI:
            self.model = MODEL_UNI
            conn1, conn2 = "mennekes", "schuko"
        else:
            self.model = MODEL_COMBIPLUS
            conn1, conn2 = "mennekes1", "mennekes2"
        self.connector_names = (conn1, conn2)

        self.topics = {
            "rt": f"{stat}/streamrt/modulator",
            "rt_set": f"{put}/rt/modulator",
            "boot": f"{stat}/boot/sys",
            "init_boot": f"{stat}/init_boot/sys",
            "boot_get": f"{get}/boot/sys",
            "mqtt_cfg": f"{stat}/cfg/mqtt_user",
            "mqtt_cfg_get": f"{get}/cfg/mqtt_user",
            "evsm1_evt": f"{stat}/evt/evsm/{conn1}",
            "evsm1_value": f"{stat}/value/evsm/{conn1}",
            "evsm1_get": f"{get}/value/evsm/{conn1}",
            "evsm2_evt": f"{stat}/evt/evsm/{conn2}",
            "evsm2_value": f"{stat}/value/evsm/{conn2}",
            "evsm2_get": f"{get}/value/evsm/{conn2}",
            "startstop1": f"{put}/request/reqman/{conn1}",
            "startstop2": f"{put}/request/reqman/{conn2}",
            "current1": f"{put}/value/{conn1}",
            "current2": f"{put}/value/{conn2}",
        }

        self.rt: dict[str, Any] | None = None
        self.boot: dict[str, Any] | None = None
        self.mqtt_cfg: dict[str, Any] | None = None
        self.evsm: dict[int, dict[str, Any]] = {}
        self._last_rt: float | None = None
        self._last_rt_request = 0.0
        self._boot_event = asyncio.Event()
        self._unsubs: list[Callable[[], None]] = []
        self._was_fresh = False
        # Frozen connector data (see _corrected_rt)
        self._rt_message: dict[str, Any] | None = None
        self._frozen_since: dict[int, float] = {}
        self._frozen_state: dict[int, Any] = {}
        self._frozen_logged: set[int] = set()
        self._evsm_time: dict[int, float] = {}
        self._last_evsm_request = 0.0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def async_start(self) -> None:
        """Subscribe to the charger topics and start the keep-alive timer."""
        subs = (
            (self.topics["rt"], self._on_rt, 0),
            (self.topics["boot"], self._on_boot, 0),
            (self.topics["init_boot"], self._on_init_boot, 1),
            (self.topics["mqtt_cfg"], self._on_mqtt_cfg, 0),
            (self.topics["evsm1_evt"], self._evsm_handler(1), 0),
            (self.topics["evsm1_value"], self._evsm_handler(1), 0),
        )
        if self.has_second_mennekes_topics:
            subs += (
                (self.topics["evsm2_evt"], self._evsm_handler(2), 0),
                (self.topics["evsm2_value"], self._evsm_handler(2), 0),
            )
        for topic, handler, qos in subs:
            self._unsubs.append(
                await mqtt.async_subscribe(self.hass, topic, handler, qos)
            )
        self._unsubs.append(
            async_track_time_interval(self.hass, self._keepalive, KEEPALIVE_INTERVAL)
        )
        await self.async_request_static_data()
        await self.async_request_rt()

    async def async_stop(self) -> None:
        """Unsubscribe and stop the timer."""
        while self._unsubs:
            self._unsubs.pop()()

    async def async_wait_boot(self, timeout: float) -> bool:
        """Wait until the charger answered with its boot data.

        The request is repeated every BOOT_RETRY_SECONDS: an answer that
        arrives before the subscription is active would otherwise be lost
        and the setup would wait for the whole timeout.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(
                    self._boot_event.wait(), min(BOOT_RETRY_SECONDS, remaining)
                )
            except TimeoutError:
                if deadline - loop.time() > 0:
                    _LOGGER.debug("No boot data from %s yet, asking again", self.serial)
                    await self.async_request_static_data()
                continue
            return True

    # ------------------------------------------------------------------
    # Requests to the charger
    # ------------------------------------------------------------------
    async def async_request_static_data(self) -> None:
        """Ask for boot, MQTT config and connector values."""
        payload = json_dumps({"idTrans": 0})
        await mqtt.async_publish(self.hass, self.topics["boot_get"], payload)
        await mqtt.async_publish(self.hass, self.topics["mqtt_cfg_get"], payload)
        await mqtt.async_publish(self.hass, self.topics["evsm1_get"], payload)
        if self.has_second_mennekes_topics:
            await mqtt.async_publish(self.hass, self.topics["evsm2_get"], payload)

    async def async_request_connectors(self) -> None:
        """Ask the connector modules for their own state."""
        payload = json_dumps({"idTrans": 0})
        self._last_evsm_request = time.monotonic()
        await mqtt.async_publish(self.hass, self.topics["evsm1_get"], payload)
        if self.has_second_mennekes_topics:
            await mqtt.async_publish(self.hass, self.topics["evsm2_get"], payload)

    async def async_request_rt(self) -> None:
        """Ask the charger to stream real-time frames."""
        payload = json_dumps(
            {
                "idTrans": 0,
                "data": {
                    "status": True,
                    "period": self.rt_period,
                    "timeout": self.rt_timeout,
                },
            }
        )
        self._last_rt_request = time.monotonic()
        await mqtt.async_publish(self.hass, self.topics["rt_set"], payload)

    async def async_start_stop(self, connector: int, start: bool) -> None:
        """Start (True) or stop (False) charging on a connector."""
        payload = json_dumps(
            {
                "idTrans": int(time.time()) % 65536,
                "header": {"timestamp": int(time.time() * 1000), "heapFree": 0},
                "data": {
                    "uid": 1,
                    "source": "app",
                    "priority": 0,
                    "action": 1 if start else 0,
                    "user": "",
                    "group": 0,
                },
            }
        )
        await mqtt.async_publish(
            self.hass, self.topics[f"startstop{connector}"], payload
        )

    async def async_set_current(self, connector: int, amps: float) -> None:
        """Set the charging current of a connector, in A."""
        payload = json_dumps(
            {"idTrans": 1, "data": {"stat": {"ampacitySmCh": int(round(amps * 1000))}}}
        )
        await mqtt.async_publish(self.hass, self.topics[f"current{connector}"], payload)

    # ------------------------------------------------------------------
    # Derived information
    # ------------------------------------------------------------------
    @property
    def rt_period(self) -> int:
        """Real-time frame period in seconds."""
        return int(self.entry.options.get(CONF_RT_PERIOD, DEFAULT_RT_PERIOD))

    @property
    def rt_timeout(self) -> int:
        """Real-time frame timeout in seconds (-1 = never)."""
        return int(self.entry.options.get(CONF_RT_TIMEOUT, DEFAULT_RT_TIMEOUT))

    @property
    def rt_fresh(self) -> bool:
        """True when a real-time frame arrived recently."""
        if self._last_rt is None:
            return False
        limit = max(RT_STALE_MIN_SECONDS, 3 * self.rt_period + 5)
        return time.monotonic() - self._last_rt < limit

    @property
    def has_second_mennekes_topics(self) -> bool:
        """COMBIPLUS chargers have two Mennekes connectors."""
        return self.model == MODEL_COMBIPLUS

    @property
    def has_connector2(self) -> bool:
        """True when the charger has a second outlet (Mennekes or Schuko)."""
        if self.model == MODEL_COMBIPLUS:
            return True
        return bool(self.boot and self.boot.get("schuko"))

    @property
    def has_ethernet(self) -> bool:
        """True when the charger has the Ethernet option."""
        return bool(self.boot and self.boot.get("ethernet"))

    def connector(self, index: int) -> dict[str, Any] | None:
        """Real-time data of connector 1 or 2, matched by name."""
        if not self.rt:
            return None
        elements = self.rt.get("elements") or []
        wanted = self.connector_names[index - 1]
        for element in elements:
            name = element.get("connectorName", "")
            if name == wanted or (index == 1 and name in ("mennekes", "mennekes1")):
                return element
        if len(elements) >= index and index == 1:
            return elements[0]
        return None

    def connector_state(self, index: int = 1) -> int | None:
        """Numeric state of a connector (see ChargerStatusCodes)."""
        element = self.connector(index)
        if element is None:
            return None
        try:
            return int(element.get("state"))
        except (TypeError, ValueError):
            return None

    def phases_in_use(self) -> int | None:
        """Phases the charger is using right now (0 when not charging)."""
        if self.rt is None:
            return None
        element = self.connector(1) or {}
        currents = (element.get("now") or {}).get("current") or []
        active = sum(1 for c in currents if isinstance(c, (int, float)) and c > 1000)
        if active:
            return active
        state = self.connector_state(1)
        if state not in (5, 6):
            return 0
        for spl in self.rt.get("splElements") or []:
            if spl.get("phaseCount"):
                return int(spl["phaseCount"])
        return 0

    def assigned_current(self, index: int = 1) -> float | None:
        """Current the charger allows right now, in A (set value or lower)."""
        element = self.connector(index)
        if element is None:
            return None
        value = (element.get("now") or {}).get("assignment")
        try:
            return round(float(value) / 1000, 1)
        except (TypeError, ValueError):
            return None

    def charge_limited(self, index: int = 1) -> bool | None:
        """True while the power modulator is reducing the charging current."""
        process = self.charge_process(index)
        if not process:
            return None
        assignment = process.get("assignment") or {}
        if "limited" not in assignment:
            return None
        return bool(assignment["limited"])

    def charge_process(self, index: int = 1) -> dict[str, Any] | None:
        """Current or last charging session data of a connector."""
        element = self.connector(index)
        if element is None:
            return None
        return element.get("chargeProcess")

    # ------------------------------------------------------------------
    # Frozen connector data
    # ------------------------------------------------------------------
    def _connector_index(self, element: dict[str, Any]) -> int | None:
        """Index of a frame element that has its own state topic."""
        name = element.get("connectorName", "")
        if name in ("mennekes", "mennekes1"):
            return 1
        if name == "mennekes2" and self.has_second_mennekes_topics:
            return 2
        return None

    @staticmethod
    def _is_frozen(message: dict[str, Any], element: dict[str, Any]) -> bool:
        """True when the connector reading is much older than its frame."""
        try:
            sent = int(message["header"]["timestamp"])
            read = int(element["now"]["timestamp"])
        except (KeyError, TypeError, ValueError):
            return False
        return sent - read > CONNECTOR_FROZEN_SECONDS

    def _module_state(self, index: int, now: float) -> int | None:
        """Recent state reported by the connector module itself."""
        received = self._evsm_time.get(index)
        if received is None or now - received > 3 * CONNECTOR_POLL_SECONDS:
            return None
        try:
            return int(self.evsm[index]["stat"]["state"])
        except (KeyError, TypeError, ValueError):
            return None

    def _corrected_rt(self, message: dict[str, Any]) -> dict[str, Any]:
        """Frame data, without trusting frozen connector readings.

        The charger can keep streaming fresh grid values while the connector
        part is stuck on an old reading ("Charging", 2.7 kW) even after the
        car has left. Its ``now.timestamp`` stops too, which gives it away.
        In that case the state comes from the connector module; the power is
        0 when it is not charging and unknown when it is.
        """
        data = message["data"]
        now = time.monotonic()
        elements = []
        corrected = False
        for element in data.get("elements") or []:
            index = self._connector_index(element)
            if index is None or not self._is_frozen(message, element):
                if index is not None:
                    self._frozen_since.pop(index, None)
                    if index in self._frozen_logged:
                        self._frozen_logged.discard(index)
                        _LOGGER.warning(
                            "Connector %s of %s sends live data again", index, self.serial
                        )
                elements.append(element)
                continue
            if index not in self._frozen_since or self._frozen_state[index] != element.get("state"):
                # Just frozen, or the frame state moved: an older answer of
                # the module does not count, ask again right away.
                self._frozen_since[index] = now
                self._frozen_state[index] = element.get("state")
                self._evsm_time.pop(index, None)
                self._last_evsm_request = now - CONNECTOR_POLL_SECONDS - 1
            since = self._frozen_since[index]
            state = self._module_state(index, now)
            if state is None and now - since < CONNECTOR_ANSWER_SECONDS:
                # The module has just been asked: do not flicker meanwhile.
                elements.append(element)
                continue
            if state != element.get("state") and index not in self._frozen_logged:
                self._frozen_logged.add(index)
                _LOGGER.warning(
                    "Connector %s of %s is stuck on an old reading (state %s); "
                    "the connector module reports state %s",
                    index, self.serial, element.get("state"), state,
                )
            corrected = True
            known_idle = state is not None and state not in CHARGING_STATES
            reading = {
                **element["now"],
                **dict.fromkeys(("current", "aPow", "rPow"), [0, 0, 0] if known_idle else None),
            }
            if not known_idle:
                reading["assignment"] = None
            elements.append({**element, "state": state, "now": reading})
        if not corrected:
            return data

        power: float | None = 0
        for element in elements:
            values = (element.get("now") or {}).get("aPow", [])
            if values is None:
                power = None
                break
            power += sum(values)
        total = data.get("totalPower")
        home = None if power is None or total is None else max(total - power, 0)
        return {**data, "elements": elements, "evsePower": power, "homePower": home}

    # ------------------------------------------------------------------
    # Local HTTP API (phase switching settings)
    # ------------------------------------------------------------------
    @property
    def host(self) -> str | None:
        """IP or host name of the charger web interface, if configured."""
        host = (self.entry.options.get(CONF_HOST) or "").strip()
        return host or None

    async def async_http(self, method: str, path: str, payload: dict | None = None) -> dict:
        """Call the charger local web API and return the JSON answer."""
        if not self.host:
            raise HomeAssistantError("Charger host not configured")
        session = async_get_clientsession(self.hass)
        url = f"http://{self.host}/{path}"
        try:
            async with asyncio.timeout(10):
                async with session.request(method, url, json=payload) as resp:
                    resp.raise_for_status()
                    return await resp.json(content_type=None)
        except (TimeoutError, OSError, ValueError) as err:
            raise HomeAssistantError(f"Charger web API {path}: {err}") from err
        except Exception as err:  # aiohttp.ClientError and friends
            raise HomeAssistantError(f"Charger web API {path}: {err}") from err

    async def async_get_modulator_cfg(self) -> dict[str, Any]:
        """Read the modulator configuration (limits and phase switching)."""
        data = await self.async_http("GET", "modules/modulator?level=cfg")
        return data.get("cfg") or {}

    async def async_set_modulator_cfg(self, cfg: dict[str, Any]) -> None:
        """Write the modulator configuration. The charger may reboot."""
        if self.connector_state(1) in BUSY_STATES:
            raise HomeAssistantError(
                "Change the phase mode with no charging session running: "
                "the charger restarts when this setting is saved"
            )
        await self.async_http("PUT", "modules/modulator", cfg)

    async def async_get_set_current(self, index: int) -> int | None:
        """Read the current set on a connector, in mA.

        The real-time frame cannot tell it: ``now.assignment`` is 0 while the
        connector is idle.
        """
        elements = await self.async_http("GET", "elements?level=stat")
        for element in elements if isinstance(elements, list) else []:
            if element.get("name") == self.connector_names[index - 1]:
                try:
                    return int(element["data"]["stat"]["ampacitySmCh"])
                except (KeyError, TypeError, ValueError):
                    return None
        return None

    async def async_reboot(self) -> None:
        """Restart the charger; refused unless it is known to be idle.

        The same address also does a factory reset with another ``type``:
        never make it configurable.
        """
        for index in (1, 2) if self.has_connector2 else (1,):
            state = self.connector_state(index) if self.rt_fresh else None
            if state is None:
                raise HomeAssistantError(
                    "The charger state is unknown: restart it by switching its "
                    "power off and on"
                )
            if state in BUSY_STATES or state == SCHUKO_LOAD_STATE:
                raise HomeAssistantError(
                    "Restart the charger with no charging session running"
                )
        try:
            await self.async_http("POST", "reset/sys", {"timeout": 1000, "type": "hard"})
        except HomeAssistantError as err:
            cause = err.__cause__
            if isinstance(cause, aiohttp.ClientConnectorError) or not isinstance(
                cause, (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError)
            ):
                raise
            # The request was sent and the charger went down before answering
            _LOGGER.debug("%s closed the connection while restarting", self.serial)

    # ------------------------------------------------------------------
    # MQTT callbacks
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_message(payload: Any) -> dict[str, Any] | None:
        """Whole message (header and data), or None when it is not valid."""
        try:
            data = json_loads(payload)
        except ValueError:
            _LOGGER.debug("Ignoring non-JSON payload: %s", payload)
            return None
        if not isinstance(data, dict):
            return None
        return data if isinstance(data.get("data"), dict) else None

    @classmethod
    def _parse(cls, payload: Any) -> dict[str, Any] | None:
        message = cls._parse_message(payload)
        return None if message is None else message["data"]

    @callback
    def _on_rt(self, message: mqtt.ReceiveMessage) -> None:
        parsed = self._parse_message(message.payload)
        if parsed is None:
            return
        self._rt_message = parsed
        self.rt = self._corrected_rt(parsed)
        self._last_rt = time.monotonic()
        if not self._was_fresh:
            # Before "rt": see ViarisCurrentLimit
            async_dispatcher_send(self.hass, signal_update(self.serial, "online"))
        self._was_fresh = True
        async_dispatcher_send(self.hass, signal_update(self.serial, "rt"))

    @callback
    def _on_boot(self, message: mqtt.ReceiveMessage) -> None:
        data = self._parse(message.payload)
        if data is None:
            return
        self.boot = data
        self._boot_event.set()
        async_dispatcher_send(self.hass, signal_update(self.serial, "boot"))

    @callback
    def _on_init_boot(self, message: mqtt.ReceiveMessage) -> None:
        """The charger rebooted: ask again for everything."""
        self._on_boot(message)
        async_dispatcher_send(self.hass, signal_update(self.serial, "reboot"))
        self.hass.async_create_task(self.async_request_rt())
        self.hass.async_create_task(self.async_request_static_data())

    @callback
    def _on_mqtt_cfg(self, message: mqtt.ReceiveMessage) -> None:
        data = self._parse(message.payload)
        if data is None:
            return
        self.mqtt_cfg = data.get("cfg") or {}
        async_dispatcher_send(self.hass, signal_update(self.serial, "mqtt_cfg"))

    def _evsm_handler(self, index: int) -> Callable[[mqtt.ReceiveMessage], None]:
        @callback
        def handler(message: mqtt.ReceiveMessage) -> None:
            data = self._parse(message.payload)
            if data is None:
                return
            self.evsm[index] = data
            self._evsm_time[index] = time.monotonic()
            if index in self._frozen_since and self._rt_message is not None:
                self.rt = self._corrected_rt(self._rt_message)
                async_dispatcher_send(self.hass, signal_update(self.serial, "rt"))
            async_dispatcher_send(self.hass, signal_update(self.serial, f"evsm{index}"))

        return handler

    async def _keepalive(self, _now: Any) -> None:
        """Re-request the stream when frames stop, and flag stale data."""
        now = time.monotonic()
        period = self.rt_period
        quiet = self._last_rt is None or now - self._last_rt > period + 2
        if quiet and now - self._last_rt_request > period + 2:
            await self.async_request_rt()
        if (
            self._frozen_since
            and not quiet
            and now - self._last_evsm_request > CONNECTOR_POLL_SECONDS
        ):
            await self.async_request_connectors()
        if self._was_fresh and not self.rt_fresh:
            self._was_fresh = False
            _LOGGER.warning("No real-time data from %s: entities unavailable", self.serial)
            async_dispatcher_send(self.hass, signal_update(self.serial, "rt"))
