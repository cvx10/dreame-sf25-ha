"""Unit tests for the SF25 property mapping and MQTT message handling.

These tests do NOT require Home Assistant — they import the standalone modules
via a package stub (same trick the tools use) and replay real captured MQTT data.

Run:  .venv/bin/python3 -m pytest tests/ -v
  or: .venv/bin/python3 tests/test_property_mapping.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import queue
import socket
import sys
import threading
import types
from dataclasses import dataclass
from unittest import mock

import requests

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, _ROOT)

# Stub the package so const.py / mqtt_client.py import without triggering __init__.py
_pkg = types.ModuleType("custom_components")
_subpkg = types.ModuleType("custom_components.dreame_sf25")
_subpkg.__path__ = [os.path.join(_ROOT, "custom_components", "dreame_sf25")]
_subpkg.__package__ = "custom_components.dreame_sf25"
sys.modules.setdefault("custom_components", _pkg)
sys.modules["custom_components.dreame_sf25"] = _subpkg

from custom_components.dreame_sf25 import const  # noqa: E402
from custom_components.dreame_sf25.dreame_cloud import (  # noqa: E402
    AuthenticationException,
    DreameCloudClient,
    DreameCloudException,
)
from custom_components.dreame_sf25.mqtt_client import DreameMqttClient, push_broker  # noqa: E402

_REVERSE = {(v["siid"], v["piid"]): k for k, v in const.PROPERTY_MAPPING.items()}


def test_property_mapping_is_complete_and_unique():
    # 8 confirmed properties + 2 tentative temperature probes (3/2, 3/3)
    assert len(const.PROPERTY_MAPPING) == 10
    # No duplicate (siid, piid) pairs
    pairs = [(v["siid"], v["piid"]) for v in const.PROPERTY_MAPPING.values()]
    assert len(pairs) == len(set(pairs))


def test_known_siid_piid_pairs():
    assert const.PROPERTY_MAPPING[const.PROP_TIME_REMAINING] == {"siid": 2, "piid": 11}
    assert const.PROPERTY_MAPPING[const.PROP_LID] == {"siid": 6, "piid": 11}
    # Mode is the operation discriminator at 2/3 (drying=0, cleaning=2, idle=-1).
    assert const.PROPERTY_MAPPING[const.PROP_MODE] == {"siid": 2, "piid": 3}
    # 1/6 is a separate program/recipe code string, exposed as "program".
    assert const.PROPERTY_MAPPING[const.PROP_PROGRAM] == {"siid": 1, "piid": 6}
    # Confirmed by the 2026-07-10 full-cycle capture: 3/2 tracks humidity
    # (57 idle → 71 spike → 34 dried), 3/3 is the chamber temperature
    # (30 idle → 143 plateau while drying).
    assert const.PROPERTY_MAPPING[const.PROP_HUMIDITY] == {"siid": 3, "piid": 2}
    assert const.PROPERTY_MAPPING[const.PROP_TEMPERATURE] == {"siid": 3, "piid": 3}


def test_mode_codes():
    assert const.MODE_CODES[0] == "drying"
    assert const.MODE_CODES[1] == "cooling"   # captured 2026-07-09 23:59:01
    assert const.MODE_CODES[2] == "cleaning"
    assert const.MODE_CODES[-1] == "idle"


def test_mqtt_topic_format():
    c = DreameMqttClient(
        "10000.mt.eu.iot.dreame.tech:19973",
        "EXAMPLEUID",
        "tok",
        "-100000000",
        "dreame.fwd.u2527",
        lambda x: None,
    )
    assert c._topic == "/status/-100000000/EXAMPLEUID/dreame.fwd.u2527/eu/"
    # bindDomain's own host accepts the subscription but pushes nothing
    assert c._host == "app.mt.eu.iot.dreame.tech"
    assert c._port == 19973


def test_push_broker_only_rewrites_numbered_hosts():
    assert push_broker("20000.mt.us.iot.dreame.tech:19973") == "app.mt.us.iot.dreame.tech:19973"
    assert push_broker("app.mt.eu.iot.dreame.tech:19973") == "app.mt.eu.iot.dreame.tech:19973"
    assert push_broker("broker.example.org:8883") == "broker.example.org:8883"


def test_refused_subscription_reconnects_until_accepted():
    """A fake broker refuses the first subscription, accepts the second, then pushes."""
    server = socket.create_server(("127.0.0.1", 0))
    push = json.dumps(
        {"data": {"method": "properties_changed", "params": [{"siid": 2, "piid": 10, "value": 1}]}}
    ).encode()

    def broker():
        for granted in (0x80, 0x00):
            conn, _ = server.accept()
            conn.recv(1024)  # CONNECT
            conn.sendall(b"\x20\x02\x00\x00")
            subscribe = conn.recv(1024)
            conn.sendall(b"\x90\x03" + subscribe[2:4] + bytes([granted]))
            if granted == 0:
                body = b"\x00\x01t" + push
                conn.sendall(b"\x30" + bytes([len(body)]) + body)

    threading.Thread(target=broker, daemon=True).start()
    updates: queue.Queue = queue.Queue()
    links: list[bool] = []
    client = DreameMqttClient(
        f"127.0.0.1:{server.getsockname()[1]}", "u", "t", "1", "m", updates.put, links.append
    )
    paho = "custom_components.dreame_sf25.mqtt_client.mqtt.Client."
    with (
        mock.patch(paho + "tls_set"),
        mock.patch(paho + "tls_insecure_set"),
        mock.patch(paho + "reconnect_delay_set"),  # keep paho's 1 s default
    ):
        client.start()
        try:
            assert updates.get(timeout=5) == [(2, 10, 1)]
        finally:
            client.stop()
            server.close()
    assert links[:2] == [False, True]  # up only once the subscription is accepted


class _ConfigEntryNotReady(Exception):
    pass


class _ConfigEntryAuthFailed(Exception):
    pass


class _DataUpdateCoordinator:
    def __class_getitem__(cls, _):
        return cls

    def __init__(self, hass, logger, *, name, update_interval):
        self.hass, self.name = hass, name
        self.config_entry = mock.Mock(entry_id="entry")

    def async_set_updated_data(self, data):
        self.data = data

    def async_update_listeners(self):
        pass


class _CoordinatorEntity:
    def __class_getitem__(cls, _):
        return cls

    def __init__(self, coordinator):
        self.coordinator = coordinator


@dataclass(frozen=True, kw_only=True)
class _EntityDescription:
    key: str
    name: str
    icon: str
    device_class: object


def _ha_stubs():
    """Stand-ins for the parts of Home Assistant the integration imports."""
    contents = {
        "homeassistant": {},
        "homeassistant.components": {},
        "homeassistant.components.binary_sensor": {
            "BinarySensorDeviceClass": mock.Mock(),
            "BinarySensorEntity": type("BinarySensorEntity", (), {}),
            "BinarySensorEntityDescription": _EntityDescription,
        },
        "homeassistant.config_entries": {"ConfigEntry": object},
        "homeassistant.const": {"Platform": mock.Mock()},
        "homeassistant.core": {"HomeAssistant": object, "callback": lambda func: func},
        "homeassistant.exceptions": {
            "ConfigEntryAuthFailed": _ConfigEntryAuthFailed,
            "ConfigEntryNotReady": _ConfigEntryNotReady,
        },
        "homeassistant.helpers": {"device_registry": mock.Mock()},
        "homeassistant.helpers.entity_platform": {"AddEntitiesCallback": object},
        "homeassistant.helpers.restore_state": {
            "RestoreEntity": type("RestoreEntity", (), {}),
        },
        "homeassistant.helpers.update_coordinator": {
            "CoordinatorEntity": _CoordinatorEntity,
            "DataUpdateCoordinator": _DataUpdateCoordinator,
        },
    }
    stubs = {}
    for name, attributes in contents.items():
        stubs[name] = types.ModuleType(name)
        vars(stubs[name]).update(attributes)
    return mock.patch.dict(sys.modules, stubs)


def _fake_hass():
    async def run_in_executor(func, *args):
        return func(*args)

    hass = mock.Mock(async_add_executor_job=run_in_executor, data={})
    hass.loop.call_soon_threadsafe = lambda func, *args: func(*args)
    hass.async_create_background_task = lambda coro, name: asyncio.run(coro)
    hass.config_entries.async_forward_entry_setups = mock.AsyncMock()
    return hass


def _coordinator(cloud):
    with _ha_stubs():
        from custom_components.dreame_sf25.coordinator import DreameSF25Coordinator
    return DreameSF25Coordinator(_fake_hass(), cloud, {"did": 1})


def test_state_is_read_when_the_link_comes_up():
    """The run state is only pushed at transitions, so a connection must read it."""
    cloud = mock.Mock()
    cloud.get_properties.return_value = [
        {"siid": 2, "piid": 10, "value": 1, "code": 0},
        {"siid": 6, "piid": 11, "code": -1},  # not answered: keep it absent
    ]
    coordinator = _coordinator(cloud)
    coordinator._handle_properties([(3, 3, 134)])

    coordinator._handle_connection_change(True)
    assert coordinator.data == {"temperature": 134, "run_flag": 1}

    # A failed read must not break the push path
    coordinator._handle_connection_change(False)
    cloud.get_properties.side_effect = RuntimeError("cloud down")
    coordinator._handle_connection_change(True)
    assert coordinator.data == {"temperature": 134, "run_flag": 1}


def _answer(status, body):
    """A real requests.Response, so that its own error handling is exercised."""
    response = requests.Response()
    response.status_code = status
    response._content = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return response


_TIMEOUT = requests.ReadTimeout("Read timed out. (read timeout=30)")
_LOGIN_OK = _answer(200, {"access_token": "tok", "refresh_token": "ref", "uid": "u"})
# As reported by users of other DreameHome clients
_WRONG_PASSWORD = _answer(401, {
    "error": "limit_attempts_unauthorized",
    "error_description": "user password not match",
    "maxAttempts": "5",
    "remains": "4",
})
_UNKNOWN_USER = _answer(400, {
    "error": "invalid_user",
    "error_description": "username or password error",
})


def _cloud_answers(*answers):
    return mock.patch.object(requests.Session, "post", side_effect=answers)


def test_login_tells_a_refusal_from_an_outage():
    def login_error(answer):
        with _cloud_answers(answer):
            try:
                DreameCloudClient("user", "password").login()
            except DreameCloudException as ex:
                return type(ex)

    assert login_error(_WRONG_PASSWORD) is AuthenticationException
    assert login_error(_UNKNOWN_USER) is AuthenticationException
    for outage in (
        _TIMEOUT,
        requests.ConnectionError("refused"),
        _answer(503, _WRONG_PASSWORD.json()),
        _answer(200, "<html>maintenance</html>"),
        _answer(401, "Unauthorized"),
        _answer(200, {"code": 500}),
    ):
        assert login_error(outage) is DreameCloudException, outage


def _setup_entry(*answers, **data):
    """Run async_setup_entry against these cloud answers. Returns (error, hass)."""
    path = os.path.join(_subpkg.__path__[0], "__init__.py")
    spec = importlib.util.spec_from_file_location(_subpkg.__name__, path)
    module = importlib.util.module_from_spec(spec)
    entry = mock.Mock(entry_id="entry", data={
        "username": "user", "password": "password", "country": "DE", "device_id": "1", **data,
    })
    hass = _fake_hass()
    with _ha_stubs(), _cloud_answers(*answers), mock.patch.object(DreameMqttClient, "start"):
        spec.loader.exec_module(module)
        module._async_purge_stale_devices = mock.Mock()
        try:
            asyncio.run(module.async_setup_entry(hass, entry))
        except (_ConfigEntryNotReady, _ConfigEntryAuthFailed) as ex:
            return ex, hass
    return None, hass


def test_setup_retries_an_outage_but_not_a_refusal():
    assert isinstance(_setup_entry(_TIMEOUT)[0], _ConfigEntryNotReady)
    assert isinstance(_setup_entry(_WRONG_PASSWORD)[0], _ConfigEntryAuthFailed)


def test_setup_when_the_device_list_fails():
    record = {"did": 1, "model": "m", "bindDomain": "20000.mt.us.iot.dreame.tech:19973"}

    def device_list(*records):
        return _answer(200, {"code": 0, "data": {"page": {"records": records}}})

    # No saved record: say what failed, not that the device is gone
    for failure in (_TIMEOUT, _answer(200, {"code": 401, "msg": "denied"})):
        error, _ = _setup_entry(_LOGIN_OK, failure)
        assert isinstance(error, _ConfigEntryNotReady)
        assert "not found" not in str(error)

    # A working list saves the record, which is then enough on its own
    error, hass = _setup_entry(_LOGIN_OK, device_list(record))
    assert error is None
    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved["device_id"] == "1"
    assert saved["device_record"] == record
    error, hass = _setup_entry(_LOGIN_OK, _TIMEOUT, **saved)
    assert error is None
    assert hass.data["dreame_sf25"]["entry"]._mqtt._host == "app.mt.us.iot.dreame.tech"

    # The record of another device, or of one removed from the account, is not used
    error, _ = _setup_entry(_LOGIN_OK, _TIMEOUT, **{**saved, "device_id": "2"})
    assert isinstance(error, _ConfigEntryNotReady)
    error, _ = _setup_entry(_LOGIN_OK, device_list(), **saved)
    assert "not found" in str(error)


def test_refused_token_is_renewed():
    """A fake broker refuses the expired token, then accepts the renewed one."""
    server = socket.create_server(("127.0.0.1", 0))
    connects: queue.Queue = queue.Queue()

    def broker():
        for code in (b"\x04", b"\x00"):
            conn, _ = server.accept()
            connects.put(conn.recv(1024))
            conn.sendall(b"\x20\x02\x00" + code)

    threading.Thread(target=broker, daemon=True).start()
    cloud = mock.Mock(uid="u", access_token="expired-token")
    cloud.refresh_token.side_effect = lambda: setattr(cloud, "access_token", "renewed-token")
    coordinator = _coordinator(cloud)
    coordinator._device["bindDomain"] = f"127.0.0.1:{server.getsockname()[1]}"
    paho = "custom_components.dreame_sf25.mqtt_client.mqtt.Client."
    with (
        mock.patch(paho + "tls_set"),
        mock.patch(paho + "tls_insecure_set"),
        mock.patch(paho + "reconnect_delay_set"),  # keep paho's 1 s default
    ):
        asyncio.run(coordinator.async_setup())
        try:
            assert b"expired-token" in connects.get(timeout=5)
            assert b"renewed-token" in connects.get(timeout=5)
        finally:
            asyncio.run(coordinator.async_shutdown())
            server.close()
    cloud.refresh_token.assert_called_once()


def test_token_renewal_cannot_lock_the_account():
    cloud = mock.Mock(access_token="tok")
    coordinator = _coordinator(cloud)
    coordinator._mqtt = mock.Mock()
    reload = coordinator.hass.config_entries.async_schedule_reload

    # An outage leaves the next refusal to try again
    cloud.refresh_token.side_effect = DreameCloudException("timeout")
    coordinator._handle_token_refused()
    reload.assert_not_called()

    # Refused credentials hand over to setup, which does not retry
    cloud.refresh_token.side_effect = AuthenticationException("wrong password")
    coordinator._handle_token_refused()
    reload.assert_called_once_with("entry")
    coordinator._mqtt.update_token.assert_not_called()

    # One renewal at a time
    cloud.refresh_token.reset_mock()
    coordinator._token_renewal = mock.Mock(done=lambda: False)
    coordinator._handle_token_refused()
    cloud.refresh_token.assert_not_called()


def _replay(messages: list[dict]) -> dict:
    """Replay properties_changed messages through the reverse mapping."""
    state: dict = {}
    for m in messages:
        for p in m["payload"]["data"]["params"]:
            key = _REVERSE.get((p["siid"], p["piid"]))
            if key:
                state[key] = p["value"]
    return state


def test_replay_sample_capture():
    """Replay the sanitized sample capture fixture and assert reconstructed state."""
    cap_path = os.path.join(os.path.dirname(__file__), "fixtures", "sample_capture.json")
    cap = json.load(open(cap_path))
    state = _replay(cap["message_log"])

    # Fixture = drying cycle start, heartbeat, then a lid open/close
    assert state["mode"] == 0          # 2/3 = 0 → drying
    assert state["program"] == "m01"   # 1/6 = raw program code
    assert state["status"] == 1
    assert state["run_flag"] == 1
    assert state["lid"] == 0           # ends closed after open/close
    assert state["lid_alert"] == 0     # alert cleared after close
    assert state["time_remaining"] == 354
    assert state["energy"] == 15

    # Value transforms
    assert const.MODE_CODES[state["mode"]] == "drying"
    assert const.STATUS_CODES[state["status"]] == "running"
    assert const.RUN_FLAG_CODES[state["run_flag"]] == "running"


def test_cleaning_cycle_start():
    """A cleaning start reports 2/3=2 (cleaning) with a 90-min timer; 1/6 stays m01."""
    start = [{"payload": {"data": {"method": "properties_changed", "params": [
        {"siid": 2, "piid": 1, "value": 1},
        {"siid": 2, "piid": 3, "value": 2},     # operation = cleaning
        {"siid": 2, "piid": 10, "value": 1},
        {"siid": 2, "piid": 11, "value": 90},    # cleaning duration
        {"siid": 1, "piid": 6, "value": "m01"},  # program code unchanged
    ]}}}]
    s = _replay(start)
    assert s["mode"] == 2
    assert const.MODE_CODES[s["mode"]] == "cleaning"
    assert s["program"] == "m01"
    assert s["time_remaining"] == 90
    # Progress for cleaning uses the 90-min duration
    assert const.MODE_DURATIONS[2] == 90


def test_lid_open_close_cycle():
    """Lid open sets 6/11=1 and 2/2=1; close returns both to 0."""
    opened = [{"payload": {"data": {"method": "properties_changed", "params": [
        {"siid": 6, "piid": 11, "value": 1},
        {"siid": 2, "piid": 2, "value": 1},
    ]}}}]
    closed = [{"payload": {"data": {"method": "properties_changed", "params": [
        {"siid": 6, "piid": 11, "value": 0},
        {"siid": 2, "piid": 2, "value": 0},
    ]}}}]
    assert _replay(opened) == {"lid": 1, "lid_alert": 1}
    assert _replay(closed) == {"lid": 0, "lid_alert": 0}


def test_lid_sensor_without_6_11():
    """Some units never report 6/11, only the 2/2 alert."""
    with _ha_stubs():
        from custom_components.dreame_sf25 import binary_sensor
    lid = binary_sensor.DreameSF25BinarySensor(
        mock.Mock(), binary_sensor.BINARY_DESCRIPTIONS[0], "entry"
    )

    def is_on(**data):
        lid.coordinator.data = data
        return lid.is_on

    assert is_on() is None
    assert is_on(lid_alert=1) is True
    assert is_on(lid_alert=0) is False
    assert is_on(lid=None, lid_alert=1) is True
    # 6/11 wins when the unit does report it
    assert is_on(lid=0, lid_alert=1) is False


def test_pause_freezes_time():
    """Pause should freeze time_remaining and set run_flag=0."""
    running = [{"payload": {"data": {"method": "properties_changed", "params": [
        {"siid": 2, "piid": 1, "value": 1},
        {"siid": 2, "piid": 10, "value": 1},
        {"siid": 2, "piid": 11, "value": 326},
    ]}}}]
    paused = [{"payload": {"data": {"method": "properties_changed", "params": [
        {"siid": 2, "piid": 1, "value": 2},
        {"siid": 2, "piid": 10, "value": 0},
        {"siid": 2, "piid": 11, "value": 326},  # unchanged = frozen
    ]}}}]
    s1 = _replay(running)
    s2 = _replay(paused)
    assert s1["run_flag"] == 1 and s2["run_flag"] == 0
    assert s1["time_remaining"] == s2["time_remaining"] == 326


def test_activity_state_mapping():
    """The unified activity state folds run_flag + mode into one value."""
    # Running → distinguished by mode
    assert const.activity_state(1, 0) == "drying"
    assert const.activity_state(1, 2) == "cleaning"
    assert const.activity_state(1, None) == "running"   # running, mode not yet received
    assert const.activity_state(1, -1) == "running"     # running, mode says idle (transient)
    # Cooling phase confirmed as mode=1 (2026-07-09 capture); unknown codes
    # fall back to plain "running" instead of guessing.
    assert const.activity_state(1, 1) == "cooling"
    assert const.activity_state(1, 99) == "running"
    # Paused
    assert const.activity_state(0, 0) == "paused"
    # Stopped / at-rest both collapse to idle
    assert const.activity_state(-1, -1) == "idle"
    assert const.activity_state(None, None) == "idle"
    # Every result is a declared ENUM option
    for rf in (1, 0, -1, None):
        for md in (0, 2, -1, None, 99):
            assert const.activity_state(rf, md) in const.ACTIVITY_STATES


def test_stop_vs_pause_truth_table():
    """2026-06-07 capture: stop resets mode/time, pause freezes them.

    Confirms run_flag is the discriminator (status is 2 for both pause and stop).
    """
    paused = _replay([{"payload": {"data": {"method": "properties_changed", "params": [
        {"siid": 2, "piid": 1, "value": 2},    # status idle-like
        {"siid": 2, "piid": 3, "value": 0},    # mode still drying
        {"siid": 2, "piid": 10, "value": 0},   # run_flag paused
        {"siid": 2, "piid": 11, "value": 354}, # time frozen
    ]}}}])
    stopped = _replay([{"payload": {"data": {"method": "properties_changed", "params": [
        {"siid": 2, "piid": 1, "value": 2},    # status idle-like (same as pause!)
        {"siid": 2, "piid": 3, "value": -1},   # mode reset
        {"siid": 2, "piid": 10, "value": -1},  # run_flag stopped
        {"siid": 2, "piid": 11, "value": 0},   # time wiped
    ]}}}])
    # Same status, different run_flag → run_flag is the discriminator.
    assert paused["status"] == stopped["status"] == 2
    assert const.activity_state(paused["run_flag"], paused["mode"]) == "paused"
    assert const.activity_state(stopped["run_flag"], stopped["mode"]) == "idle"
    assert paused["time_remaining"] == 354 and stopped["time_remaining"] == 0


if __name__ == "__main__":
    # Allow running without pytest
    import traceback

    funcs = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in funcs:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except Exception:
            failed += 1
            print(f"  FAIL  {fn.__name__}")
            traceback.print_exc()
    print(f"\n{len(funcs) - failed}/{len(funcs)} tests passed")
    sys.exit(1 if failed else 0)
