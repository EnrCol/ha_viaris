"""Tests for the Viaris integration (0.4.0)."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from pathlib import Path
import time
from unittest.mock import patch

import aiohttp
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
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
    # The fixture is limited by the modulator: the set value is not adopted
    assert hass.states.get(f"number.{PREFIX}_curr_lim_conn1").state == "unknown"
    free = _rt()
    free["data"]["elements"][0]["chargeProcess"]["assignment"]["limited"] = False
    _fire(hass, f"{STAT}/streamrt/modulator", free)
    await hass.async_block_till_done()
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


async def test_boot_request_repeated(hass: HomeAssistant, mqtt_mock) -> None:
    """A lost boot answer is asked again instead of waiting for the timeout."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=SERIAL, data={"serial_number": SERIAL},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.viaris.hub.BOOT_RETRY_SECONDS", 0.05):
        task = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await asyncio.sleep(0.2)
        boot_requests = [
            c for c in mqtt_mock.async_publish.call_args_list
            if c[0][0] == f"{BASE}/get/0/{SERIAL}/boot/sys"
        ]
        assert len(boot_requests) >= 2
        _fire(hass, f"{STAT}/boot/sys", BOOT)
        assert await task
    assert entry.state.name == "LOADED"


# ---------------------------------------------------------------- 0.5.0
async def test_new_sensors(hass: HomeAssistant, mqtt_mock) -> None:
    """Per-phase values, phases in use, session and binary sensors."""
    await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/streamrt/modulator", RT)
    await hass.async_block_till_done()

    assert hass.states.get(f"sensor.{PREFIX}_grid_power_l2").state == "1924.0"
    assert hass.states.get(f"sensor.{PREFIX}_grid_current_l1").state == "3.84"
    assert hass.states.get(f"sensor.{PREFIX}_phases_in_use").state == "1"
    assert hass.states.get(f"sensor.{PREFIX}_session_energy").state == "6.716"
    assert hass.states.get(f"sensor.{PREFIX}_session_start").state.startswith("2026-")
    assert hass.states.get(f"binary_sensor.{PREFIX}_plugged_conn1").state == "on"
    assert hass.states.get(f"binary_sensor.{PREFIX}_charging_conn1").state == "on"
    assert hass.states.get(f"binary_sensor.{PREFIX}_error_conn1").state == "off"
    # Disabled by default
    assert hass.states.get(f"sensor.{PREFIX}_ev_power_l1") is None


async def test_phases_from_currents(hass: HomeAssistant, mqtt_mock) -> None:
    """Three phases carrying current -> 3 phases in use."""
    await _setup(hass, mqtt_mock)
    frame = _rt()
    frame["data"]["elements"][0]["now"]["current"] = [5946, 5974, 5945]
    _fire(hass, f"{STAT}/streamrt/modulator", frame)
    await hass.async_block_till_done()
    assert hass.states.get(f"sensor.{PREFIX}_phases_in_use").state == "3"
    assert hass.states.get(f"sensor.{PREFIX}_ev_current_l3").state == "5.95"


async def test_no_select_without_host(hass: HomeAssistant, mqtt_mock) -> None:
    """The phase selector exists only when the web address is configured."""
    await _setup(hass, mqtt_mock)
    assert hass.states.get(f"select.{PREFIX}_phase_mode") is None


async def _setup_with_host(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=SERIAL, data={"serial_number": SERIAL},
        options={"host": "192.0.2.10", "phase_threshold_w": 5000},
        title=f"Viaris {SERIAL}",
    )
    entry.add_to_hass(hass)
    task = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
    await asyncio.sleep(0.1)
    _fire(hass, f"{STAT}/boot/sys", BOOT)
    assert await task
    await hass.async_block_till_done()
    return entry


MODULATOR_CFG = {
    "uid": 22,
    "cfg": {
        "limitPower": 6500, "limitPowerByPhase": [6000, 6000, 6000],
        "switchEnabled": True, "unswitchCurrent": 26000,
    },
}


async def test_phase_mode_select(hass: HomeAssistant, mqtt_mock, aioclient_mock) -> None:
    """Read the mode, refuse changes while charging, write when idle."""
    url = "http://192.0.2.10/modules/modulator"
    aioclient_mock.get(f"{url}?level=cfg", json=MODULATOR_CFG)
    aioclient_mock.put(url, json={})
    await _setup_with_host(hass)
    entity_id = f"select.{PREFIX}_phase_mode"
    state = hass.states.get(entity_id)
    assert state.state == "auto"
    assert state.attributes["switching_threshold_w"] == 5980

    # Charging (fixture state 5): refused
    _fire(hass, f"{STAT}/streamrt/modulator", RT)
    await hass.async_block_till_done()
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "select", "select_option", {"entity_id": entity_id, "option": "single_phase"},
            blocking=True,
        )

    # Disconnected: written
    idle = _rt()
    idle["data"]["elements"][0]["state"] = 1
    _fire(hass, f"{STAT}/streamrt/modulator", idle)
    await hass.async_block_till_done()
    await hass.services.async_call(
        "select", "select_option", {"entity_id": entity_id, "option": "auto"}, blocking=True,
    )
    puts = [c for c in aioclient_mock.mock_calls if c[0] == "PUT"]
    method, _url, data = puts[-1][:3]
    assert data == {
        "limitPower": 6500, "limitPowerByPhase": [6000, 6000, 6000],
        "switchEnabled": True, "unswitchCurrent": 21739,
    }
    await hass.services.async_call(
        "select", "select_option", {"entity_id": entity_id, "option": "three_phase"}, blocking=True,
    )
    puts = [c for c in aioclient_mock.mock_calls if c[0] == "PUT"]
    assert puts[-1][2]["switchEnabled"] is False
    assert hass.states.get(entity_id).state == "three_phase"


async def test_options_flow(hass: HomeAssistant, mqtt_mock) -> None:
    """Options store host and threshold and keep the real-time options."""
    entry = await _setup(hass, mqtt_mock)
    hass.config_entries.async_update_entry(entry, options={"rt_period": 3})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"host": " 192.0.2.10 ", "phase_threshold_w": 5000}
    )
    assert result["type"] == "create_entry"
    assert entry.options == {"rt_period": 3, "host": "192.0.2.10", "phase_threshold_w": 5000}


# ---------------------------------------------------------------- 0.5.1
async def test_set_vs_allowed_current(hass: HomeAssistant, mqtt_mock) -> None:
    """While limited, the number keeps the set value; allowed current is separate."""
    await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/streamrt/modulator", RT)
    await hass.async_block_till_done()
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": f"number.{PREFIX}_curr_lim_conn1", "value": 12}, blocking=True,
    )
    frame = _rt()
    frame["data"]["elements"][0]["now"]["assignment"] = 8800
    _fire(hass, f"{STAT}/streamrt/modulator", frame)
    await hass.async_block_till_done()
    assert hass.states.get(f"number.{PREFIX}_curr_lim_conn1").state == "12.0"
    assert hass.states.get(f"sensor.{PREFIX}_assigned_current").state == "8.8"
    assert hass.states.get(f"binary_sensor.{PREFIX}_limited_conn1").state == "on"


async def test_reboot_resends_current(hass: HomeAssistant, mqtt_mock) -> None:
    """After a charger reboot the set current is sent again."""
    await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/streamrt/modulator", RT)
    await hass.async_block_till_done()
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": f"number.{PREFIX}_curr_lim_conn1", "value": 12}, blocking=True,
    )
    mqtt_mock.async_publish.reset_mock()
    _fire(hass, f"{STAT}/init_boot/sys", BOOT)
    await hass.async_block_till_done()
    sent = [c[0] for c in mqtt_mock.async_publish.call_args_list if c[0][0] == f"{SET}/value/mennekes"]
    assert sent and json.loads(sent[-1][1])["data"]["stat"]["ampacitySmCh"] == 12000


# ---------------------------------------------------------------- 0.5.3
def _frozen(age: int = 74343) -> dict:
    """Frame seen on 2026-12-30: live grid values, connector stuck charging."""
    frame = _rt(
        totalPower=801, totalPowerByPhase=[210, 199, 391], homePower=591, evsePower=2722
    )
    element = frame["data"]["elements"][0]
    element.pop("chargeProcess")
    element["state"] = 5
    element["now"].update(
        timestamp=frame["header"]["timestamp"] - age, active=11891291,
        assignment=12000, current=[11764, 0, 0], aPow=[2723, 0, 0], rPow=[346, 0, 0],
    )
    return frame


def _module(state: int) -> dict:
    return {"data": {"uid": 15, "name": "mennekes", "stat": {"event": 1, "state": state, "user": ""}}}


def _state(hass: HomeAssistant, entity: str) -> str:
    domain, key = entity.split(".")
    return hass.states.get(f"{domain}.{PREFIX}_{key}").state


async def test_frozen_connector_car_gone(hass: HomeAssistant, mqtt_mock) -> None:
    """Stuck on Charging with no car: the connector module is right."""
    await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/streamrt/modulator", _frozen())
    await hass.async_block_till_done()
    # Until the module answers nothing changes (no flicker)
    assert _state(hass, "sensor.status_conn1") == "Charging"

    _fire(hass, f"{STAT}/value/evsm/mennekes", _module(1))
    await hass.async_block_till_done()
    for _ in range(2):
        assert _state(hass, "sensor.status_conn1") == "Disconnected"
        assert _state(hass, "binary_sensor.plugged_conn1") == "off"
        assert _state(hass, "binary_sensor.charging_conn1") == "off"
        assert _state(hass, "switch.start_stop_conn1") == "off"
        assert float(_state(hass, "sensor.evse_power")) == 0
        assert _state(hass, "sensor.home_power") == "0.8"
        assert _state(hass, "sensor.ev_current_l1") == "0.0"
        assert _state(hass, "sensor.phases_in_use") == "0"
        assert _state(hass, "sensor.active_energy_conn1") == "11891.29"
        _fire(hass, f"{STAT}/streamrt/modulator", _frozen())
        await hass.async_block_till_done()


async def test_frozen_connector_still_charging(hass: HomeAssistant, mqtt_mock) -> None:
    """Really charging but stuck: state kept, power unknown rather than old."""
    await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/streamrt/modulator", _frozen())
    _fire(hass, f"{STAT}/value/evsm/mennekes", _module(5))
    await hass.async_block_till_done()
    assert _state(hass, "sensor.status_conn1") == "Charging"
    assert _state(hass, "sensor.phases_in_use") == "1"
    for key in ("evse_power", "home_power", "ev_current_l1", "assigned_current"):
        assert _state(hass, f"sensor.{key}") == STATE_UNAVAILABLE, key
    assert _state(hass, "sensor.total_power") == "0.8"

    # The charger recovers: live values again
    _fire(hass, f"{STAT}/streamrt/modulator", _frozen(age=3))
    await hass.async_block_till_done()
    assert _state(hass, "sensor.evse_power") == "2.72"


async def test_frozen_connector_module_silent(hass: HomeAssistant, mqtt_mock) -> None:
    """No answer from the module: ask for it, then report unavailable."""
    await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/streamrt/modulator", _frozen())
    await hass.async_block_till_done()
    mqtt_mock.async_publish.reset_mock()

    base = time.monotonic()
    with patch("custom_components.viaris.hub.time.monotonic", return_value=base + 40):
        _fire(hass, f"{STAT}/streamrt/modulator", _frozen())
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=3))
        await hass.async_block_till_done()
        asked = [c for c in mqtt_mock.async_publish.call_args_list
                 if c[0][0] == f"{BASE}/get/0/{SERIAL}/value/evsm/mennekes"]
        assert len(asked) == 1
        assert _state(hass, "sensor.status_conn1") == STATE_UNAVAILABLE
        assert _state(hass, "binary_sensor.plugged_conn1") == STATE_UNAVAILABLE
        assert _state(hass, "sensor.total_power") == "0.8"


async def test_live_connector_ignores_module(hass: HomeAssistant, mqtt_mock) -> None:
    """With live readings the frame wins, as before."""
    await _setup(hass, mqtt_mock)
    _fire(hass, f"{STAT}/value/evsm/mennekes", _module(1))
    _fire(hass, f"{STAT}/streamrt/modulator", _frozen(age=3))
    await hass.async_block_till_done()
    assert _state(hass, "sensor.status_conn1") == "Charging"
    assert _state(hass, "sensor.evse_power") == "2.72"


async def test_frozen_timestamp_state_change(hass: HomeAssistant, mqtt_mock) -> None:
    """A new state in the frame is shown at once even if the reading is old."""
    await _setup(hass, mqtt_mock)
    idle = _frozen()
    idle["data"]["elements"][0]["state"] = 1
    _fire(hass, f"{STAT}/streamrt/modulator", idle)
    _fire(hass, f"{STAT}/value/evsm/mennekes", _module(1))
    await hass.async_block_till_done()
    assert _state(hass, "sensor.status_conn1") == "Disconnected"

    idle["data"]["elements"][0]["state"] = 4
    _fire(hass, f"{STAT}/streamrt/modulator", idle)
    await hass.async_block_till_done()
    assert _state(hass, "sensor.status_conn1") == "Connected with permission"


HOST = "http://192.0.2.10"
CURRENT = f"number.{PREFIX}_curr_lim_conn1"


def _elements(milliamps: int) -> list:
    return [{"name": "mennekes", "data": {"uid": 16, "stat": {"ampacity": 32, "ampacitySmCh": milliamps}}}]


def _currents_sent(mqtt_mock) -> list[int]:
    return [
        json.loads(c[0][1])["data"]["stat"]["ampacitySmCh"]
        for c in mqtt_mock.async_publish.call_args_list
        if c[0][0] == f"{SET}/value/mennekes"
    ]


def _restore(hass: HomeAssistant, amps: float) -> None:
    mock_restore_cache_with_extra_data(
        hass,
        [(
            State(CURRENT, str(amps)),
            {"native_value": amps, "native_min_value": 6, "native_max_value": 32,
             "native_step": 0.1, "native_unit_of_measurement": "A"},
        )],
    )


def _idle(state: int = 1) -> dict:
    frame = _rt()
    frame["data"]["elements"][0]["state"] = state
    return frame


async def test_restart_missed_resends_current(hass: HomeAssistant, mqtt_mock, aioclient_mock) -> None:
    """Seen on 2026-12-30: charger and Home Assistant restarted together."""
    _restore(hass, 12.0)
    aioclient_mock.get(f"{HOST}/modules/modulator?level=cfg", json=MODULATOR_CFG)
    aioclient_mock.get(f"{HOST}/elements?level=stat", json=_elements(32000))
    await _setup_with_host(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _currents_sent(mqtt_mock) == [12000]
    _fire(hass, f"{STAT}/streamrt/modulator", _idle())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(CURRENT).state == "12.0"


async def test_current_check_leaves_other_values(hass: HomeAssistant, mqtt_mock, aioclient_mock) -> None:
    """Same value: nothing sent. Another value (app): shown, not overwritten."""
    _restore(hass, 12.0)
    aioclient_mock.get(f"{HOST}/modules/modulator?level=cfg", json=MODULATOR_CFG)
    aioclient_mock.get(f"{HOST}/elements?level=stat", json=_elements(12000))
    await _setup_with_host(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _currents_sent(mqtt_mock) == []

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{HOST}/elements?level=stat", json=_elements(10000))
    _fire(hass, f"{STAT}/streamrt/modulator", _idle())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _currents_sent(mqtt_mock) == []
    assert hass.states.get(CURRENT).state == "10.0"


async def test_current_check_retries_while_charging(hass: HomeAssistant, mqtt_mock, aioclient_mock) -> None:
    """Web server not ready yet: the 32 A of the frames are not adopted."""
    _restore(hass, 12.0)
    aioclient_mock.get(f"{HOST}/modules/modulator?level=cfg", json=MODULATOR_CFG)
    aioclient_mock.get(f"{HOST}/elements?level=stat", exc=TimeoutError())
    with patch("custom_components.viaris.number.CURRENT_CHECK_SECONDS", 0.2):
        await _setup_with_host(hass)
        frame = _rt()
        frame["data"]["elements"][0]["now"]["assignment"] = 32000
        frame["data"]["elements"][0]["chargeProcess"]["assignment"]["limited"] = False
        _fire(hass, f"{STAT}/streamrt/modulator", frame)
        await hass.async_block_till_done()
        assert hass.states.get(CURRENT).state == "12.0"
        aioclient_mock.clear_requests()
        aioclient_mock.get(f"{HOST}/elements?level=stat", json=_elements(32000))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _currents_sent(mqtt_mock) == [12000]


async def test_reboot_button(hass: HomeAssistant, mqtt_mock, aioclient_mock) -> None:
    """Refused when charging or unknown, only a plain restart when idle."""
    aioclient_mock.get(f"{HOST}/modules/modulator?level=cfg", json=MODULATOR_CFG)
    aioclient_mock.get(f"{HOST}/elements?level=stat", json=_elements(12000))
    aioclient_mock.post(f"{HOST}/reset/sys", json={})
    await _setup_with_host(hass)

    async def press() -> None:
        await hass.services.async_call(
            "button", "press", {"entity_id": f"button.{PREFIX}_reboot"}, blocking=True
        )

    def posts() -> list:
        return [c[2] for c in aioclient_mock.mock_calls if c[0].upper() == "POST"]

    with pytest.raises(HomeAssistantError, match="unknown"):
        await press()
    for state in (5, 6, 7):
        _fire(hass, f"{STAT}/streamrt/modulator", _idle(state))
        await hass.async_block_till_done()
        with pytest.raises(HomeAssistantError, match="no charging session"):
            await press()
    assert posts() == []

    # Stuck on Charging, but the connector module says that the car has left
    _fire(hass, f"{STAT}/streamrt/modulator", _frozen())
    _fire(hass, f"{STAT}/value/evsm/mennekes", _module(1))
    await hass.async_block_till_done()
    await press()
    assert posts() == [{"timeout": 1000, "type": "hard"}]

    # The charger may go down before it answers; an unreachable one is an error
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{HOST}/reset/sys", exc=aiohttp.ServerDisconnectedError())
    await press()
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{HOST}/reset/sys", exc=TimeoutError())
    with pytest.raises(HomeAssistantError):
        await press()


async def test_no_reboot_button_without_host(hass: HomeAssistant, mqtt_mock) -> None:
    """Without the web address there is no restart button."""
    await _setup(hass, mqtt_mock)
    assert hass.states.get(f"button.{PREFIX}_reboot") is None
