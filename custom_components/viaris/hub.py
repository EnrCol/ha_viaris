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
    CONF_HOST,
    CONF_RT_PERIOD,
    CONF_RT_TIMEOUT,
    CONF_SERIAL_NUMBER,
    DEFAULT_RT_PERIOD,
    DEFAULT_RT_TIMEOUT,
    DEFAULT_TOPIC_PREFIX,
    MODEL_COMBIPLUS,
    MODEL_UNI,
    RT_STALE_MIN_SECONDS,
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

    # ------------------------------------------------------------------
    # MQTT callbacks
    # ------------------------------------------------------------------
    @staticmethod
    def _parse(payload: Any) -> dict[str, Any] | None:
        try:
            data = json_loads(payload)
        except ValueError:
            _LOGGER.debug("Ignoring non-JSON payload: %s", payload)
            return None
        if not isinstance(data, dict):
            return None
        inner = data.get("data")
        return inner if isinstance(inner, dict) else None

    @callback
    def _on_rt(self, message: mqtt.ReceiveMessage) -> None:
        data = self._parse(message.payload)
        if data is None:
            return
        self.rt = data
        self._last_rt = time.monotonic()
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
            async_dispatcher_send(self.hass, signal_update(self.serial, f"evsm{index}"))

        return handler

    async def _keepalive(self, _now: Any) -> None:
        """Re-request the stream when frames stop, and flag stale data."""
        now = time.monotonic()
        period = self.rt_period
        quiet = self._last_rt is None or now - self._last_rt > period + 2
        if quiet and now - self._last_rt_request > period + 2:
            await self.async_request_rt()
        if self._was_fresh and not self.rt_fresh:
            self._was_fresh = False
            _LOGGER.warning("No real-time data from %s: entities unavailable", self.serial)
            async_dispatcher_send(self.hass, signal_update(self.serial, "rt"))
