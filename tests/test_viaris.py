"""Tests for the Viaris integration (0.4.0)."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from pathlib import Path
import time
from unittest.mock import patch

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    async_fire_time_changed,
)

DOMAIN = "viaris"
SERIAL = "EVVC3123456AB"
BASE = f"XEO/VIARIS/0{SERIAL[-5:]}"
STAT = f"{BASE}/stat/0/{SERIAL}"
SET = f"{BASE}/set/0/{SERIAL}"
PREFIX = SERIAL.lower()

RT = json.loads((Path(__file__).parent / "fixtures" / "rt_charging.json").read_text())

BOOT = {
    "idTrans": 0,
    "data": {
        "serial": SERIAL,
        "model": "VIARIS UNI",
        "mac": "00:00:00:00:00:AA",
        "fwv": "7.7.34",
        "hwv": "8.0",
        "fwv_pot": "3PH_FW_ORB_V05.1",
        "hwv_pot": "3PH_HW_ORB_V1.6",
        "fwv_cortex": "003.007.016",
        "schuko": False,
        "rfid": False,
        "ethernet": False,
        "spl": False,
        "ocpp": True,
        "modbus": True,
        "solar": True,
        "maxPower": 22080,
        "limitPower": 6500,
        "selectorPower": 22080,
    },
}


def _fire(hass: HomeAssistant, topic: str, payload: dict) -> None:
    async_fire_mqtt_message(hass, topic, json.dumps(payload))


async def _setup(hass: HomeAssistant, mqtt_mock, boot: dict = BOOT) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=SERIAL, data={"serial_number": SERIAL},
        title=f"Viaris {SERIAL}",
    )
    entry.add_to_hass(hass)
    task = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
    await asyncio.sleep(0.1)
    _fire(hass, f"{STAT}/boot/sys", boot)
    assert await task
    await hass.async_block_till_done()
    return entry


def _rt(**changes) -> dict:
    payload = json.loads(json.dumps(RT))
    payload["data"].update(changes)
    return payload


async def test_setup_and_realtime_values(hass: HomeAssistant, mqtt_mock) -> None:
    """Entities read the real-time frame; switch shows the real state."""
    await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/streamrt/modulator", RT)
    await hass.async_block_till_done()

    assert hass.states.get(f"sensor.{PREFIX}_status_conn1").state == "Charging"
    assert hass.states.get(f"sensor.{PREFIX}_home_power").state == "3.0"
    assert hass.states.get(f"sensor.{PREFIX}_total_current").state == "[3.84, 9.29, 1.39] A"
    assert hass.states.get(f"sensor.{PREFIX}_fw_app").state == "7.7.34"
    assert hass.states.get(f"switch.{PREFIX}_start_stop_conn1").state == "on"
    assert hass.states.get(f"number.{PREFIX}_curr_lim_conn1").state == "6.0"


async def test_absent_hardware_not_created(hass: HomeAssistant, mqtt_mock) -> None:
    """UNI without Schuko/Ethernet: no connector 2 and no Ethernet entities."""
    registry = er.async_get(hass)
    # Pretend an old version created them
    old = MockConfigEntry(domain="other")
    old.add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=SERIAL, data={"serial_number": SERIAL},
        title=f"Viaris {SERIAL}",
    )
    entry.add_to_hass(hass)
    stale = registry.async_get_or_create(
        "sensor", DOMAIN, f"{PREFIX}-sensor-status_conn2-0", config_entry=entry,
        suggested_object_id=f"{PREFIX}_status_conn2",
    )
    task = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
    await asyncio.sleep(0.1)
    _fire(hass, f"{STAT}/boot/sys", BOOT)
    assert await task
    await hass.async_block_till_done()

    assert registry.async_get(stale.entity_id) is None
    for entity_id in (
        f"sensor.{PREFIX}_status_conn2",
        f"switch.{PREFIX}_start_stop_conn2",
        f"number.{PREFIX}_curr_lim_conn2",
        f"sensor.{PREFIX}_ethernet",
    ):
        assert hass.states.get(entity_id) is None, entity_id


async def test_schuko_creates_connector2(hass: HomeAssistant, mqtt_mock) -> None:
    """A UNI with Schuko keeps the connector 2 entities."""
    boot = json.loads(json.dumps(BOOT))
    boot["data"]["schuko"] = True
    await _setup(hass, mqtt_mock, boot)
    assert hass.states.get(f"switch.{PREFIX}_start_stop_conn2") is not None


async def test_reload_keeps_receiving(hass: HomeAssistant, mqtt_mock) -> None:
    """After a reload the entities get fresh data again (0.3.x bug)."""
    entry = await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/streamrt/modulator", RT)
    await hass.async_block_till_done()

    task = hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
    await asyncio.sleep(0.1)
    _fire(hass, f"{STAT}/boot/sys", BOOT)
    assert await task
    await hass.async_block_till_done()

    _fire(hass, f"{STAT}/streamrt/modulator", _rt(homePower=1234))
    await hass.async_block_till_done()
    assert hass.states.get(f"sensor.{PREFIX}_home_power").state == "1.23"


async def test_stale_data_goes_unavailable(hass: HomeAssistant, mqtt_mock) -> None:
    """Without frames for a while, real-time entities become unavailable."""
    await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/streamrt/modulator", RT)
    await hass.async_block_till_done()
    assert hass.states.get(f"sensor.{PREFIX}_evse_power").state != STATE_UNAVAILABLE

    later = time.monotonic() + 120
    with patch("custom_components.viaris.hub.time.monotonic", return_value=later):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=120))
        await hass.async_block_till_done()
        assert hass.states.get(f"sensor.{PREFIX}_evse_power").state == STATE_UNAVAILABLE
        assert hass.states.get(f"switch.{PREFIX}_start_stop_conn1").state == STATE_UNAVAILABLE
        # Static data does not depend on the stream
        assert hass.states.get(f"sensor.{PREFIX}_fw_app").state == "7.7.34"


async def test_commands(hass: HomeAssistant, mqtt_mock) -> None:
    """Switch and number publish the expected commands."""
    await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/streamrt/modulator", RT)
    await hass.async_block_till_done()
    mqtt_mock.async_publish.reset_mock()

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": f"switch.{PREFIX}_start_stop_conn1"}, blocking=True
    )
    topic, payload = mqtt_mock.async_publish.call_args[0][:2]
    assert topic == f"{SET}/request/reqman/mennekes"
    assert json.loads(payload)["data"]["action"] == 0

    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": f"number.{PREFIX}_curr_lim_conn1", "value": 10}, blocking=True,
    )
    topic, payload = mqtt_mock.async_publish.call_args[0][:2]
    assert topic == f"{SET}/value/mennekes"
    assert json.loads(payload) == {"idTrans": 1, "data": {"stat": {"ampacitySmCh": 10000}}}


async def test_grid_power_added_when_present(hass: HomeAssistant, mqtt_mock) -> None:
    """Solar-only sensors appear only once the charger sends their data."""
    await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/streamrt/modulator", RT)
    await hass.async_block_till_done()
    assert hass.states.get(f"sensor.{PREFIX}_grid_power") is None

    _fire(hass, f"{STAT}/streamrt/modulator", _rt(instPower=2500))
    await hass.async_block_till_done()
    await hass.async_block_till_done()
    assert hass.states.get(f"sensor.{PREFIX}_grid_power").state == "2.5"


async def test_no_answer_retries(hass: HomeAssistant, mqtt_mock) -> None:
    """If the charger does not answer, setup is retried later."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=SERIAL, data={"serial_number": SERIAL},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.viaris.BOOT_WAIT_SECONDS", 0.1):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state.name == "SETUP_RETRY"
