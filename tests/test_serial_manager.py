"""Tests for COM port detection, occupied port errors, timeout, and USB auto-reconnect."""

import json
import queue
import time
from types import SimpleNamespace

import pytest
from serial import SerialException

from tooltrack.config import AppConfig
from tooltrack.db import Database
from tooltrack.serial_manager import SerialManager
from tooltrack.state_store import StateStore
from tooltrack.telemetry import SCHEMA_ID


class FakeSerialDevice:
    """Thread-safe mock serial port simulating ESP32 JSONL output and unplug/reconnect."""

    def __init__(self, lines=None, fail_after_reads=None):
        self._rx = queue.Queue()
        for line in lines or []:
            self._rx.put(line)
        self.written = []
        self.closed = False
        self.dtr = True
        self.rts = True
        self._reads = 0
        self._fail_after = fail_after_reads

    def push_line(self, line: str) -> None:
        self._rx.put((line.rstrip("\n") + "\n").encode("utf-8"))

    def readline(self) -> bytes:
        if self.closed:
            raise SerialException("Port closed")
        self._reads += 1
        if self._fail_after is not None and self._reads > self._fail_after:
            raise SerialException("Device disconnected")
        try:
            return self._rx.get(timeout=0.05)
        except queue.Empty:
            return b""

    def write(self, data: bytes) -> int:
        self.written.append(data.decode("utf-8", errors="replace"))
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def _make_store(tmp_path, **cfg_overrides):
    cfg = AppConfig.load(
        overrides={
            "db_path": str(tmp_path / "test.db"),
            "uploads_dir": str(tmp_path / "uploads"),
            "enable_discovery": False,
            "serial_timeout_sec": 0.05,
            "serial_no_data_timeout_sec": 0.2,
            "auto_reconnect_interval_sec": 0.1,
            **cfg_overrides,
        }
    )
    db = Database(cfg.db_path)
    store = StateStore(db, cfg)
    return cfg, db, store


def test_com_port_detection_identifies_esp32_adapters(tmp_path):
    cfg, db, store = _make_store(tmp_path)
    try:
        fake_ports = [
            SimpleNamespace(device="COM1", description="Communications Port", manufacturer="Microsoft", vid=None, pid=None, hwid="ACPI\\PNP0501"),
            SimpleNamespace(device="COM7", description="Silicon Labs CP210x USB to UART Bridge (COM7)", manufacturer="Silicon Labs", vid=0x10C4, pid=0xEA60, hwid="USB\\VID_10C4&PID_EA60"),
            SimpleNamespace(device="COM4", description="USB-SERIAL CH340 (COM4)", manufacturer="wch.cn", vid=0x1A86, pid=0x7523, hwid="USB\\VID_1A86&PID_7523"),
        ]
        mgr = SerialManager(store, cfg, port_lister=lambda: fake_ports)
        detected = mgr.list_ports()
        assert [p["port"] for p in detected] == ["COM4", "COM7", "COM1"]
        assert detected[0]["is_esp32_likely"] is True
        assert detected[1]["is_esp32_likely"] is True
        assert detected[2]["is_esp32_likely"] is False
        assert mgr.resolve_target_port("AUTO") == "COM4"
    finally:
        db.close()


def test_occupied_port_reports_clear_error(tmp_path):
    cfg, db, store = _make_store(tmp_path)
    try:
        ports = [SimpleNamespace(device="COM5", description="CP2102", manufacturer="Silicon Labs", vid=0x10C4, pid=0xEA60, hwid="USB")]

        def occupied_factory(**_kwargs):
            raise SerialException("could not open port 'COM5': PermissionError(13, 'Access is denied.', None, 5)")

        mgr = SerialManager(store, cfg, serial_factory=occupied_factory, port_lister=lambda: ports)
        with pytest.raises(RuntimeError, match="Arduino Serial Monitor"):
            mgr.connect(port="COM5", baud_rate=115200)

        status = mgr.get_status()
        assert status["occupied"] is True
        assert status["connected"] is False
        assert status["state"] == "error"
    finally:
        db.close()


def test_continuous_telemetry_usb_rfid_auth_and_auto_reconnect(tmp_path):
    cfg, db, store = _make_store(tmp_path)
    ports = [SimpleNamespace(device="COM6", description="Silicon Labs CP210x", manufacturer="Silicon Labs", vid=0x10C4, pid=0xEA60, hwid="USB")]

    instances: list[FakeSerialDevice] = []

    def serial_factory(**_kwargs):
        if len(instances) == 0:
            # First connection yields telemetry + RFID scan, then simulates USB unplug
            dev = FakeSerialDevice(fail_after_reads=4)
            dev.push_line(
                json.dumps(
                    {
                        "schema": SCHEMA_ID,
                        "type": "telemetry",
                        "uptime_ms": 5000,
                        "generation": 1,
                        "free_heap": 220000,
                        "wifi_connected": False,
                        "sensors": [
                            {"slot": 1, "gpio": 13, "raw": 1, "init": True, "present": False, "status": "REMOVED"}
                        ],
                    }
                )
            )
            dev.push_line(
                json.dumps({"schema": SCHEMA_ID, "type": "rfid_scan", "uid": "C5CCC7D6", "pending_usb_auth": True})
            )
            instances.append(dev)
            return dev
        # Second connection succeeds after USB cable reconnected
        dev2 = FakeSerialDevice()
        dev2.push_line(
            json.dumps(
                {
                    "schema": SCHEMA_ID,
                    "type": "telemetry",
                    "uptime_ms": 8000,
                    "generation": 2,
                    "free_heap": 218000,
                    "sensors": [
                        {"slot": 1, "gpio": 13, "raw": 0, "init": True, "present": True, "status": "PRESENT"}
                    ],
                }
            )
        )
        instances.append(dev2)
        return dev2

    mgr = SerialManager(store, cfg, serial_factory=serial_factory, port_lister=lambda: ports)
    try:
        mgr.connect(port="AUTO", baud_rate=115200, auto_reconnect=True)

        # Wait for first batch + reconnect + second batch
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if len(instances) >= 2 and store.telemetry["valid_packets"] >= 3:
                break
            time.sleep(0.05)

        assert len(instances) >= 2, "Expected automatic USB reconnection"
        assert any("USB_AUTH 1|Aarav Sharma" in w for w in instances[0].written)
        assert store.get_active_session()["worker_name"] == "Aarav Sharma"
        assert db.get_slot(1)["present"] == 1
        assert mgr.get_status()["connected"] is True
    finally:
        mgr.close()
        db.close()


def test_communication_timeout_warning_and_recovery(tmp_path):
    cfg, db, store = _make_store(tmp_path, serial_no_data_timeout_sec=0.15)
    ports = [SimpleNamespace(device="COM8", description="ESP32", manufacturer="Espressif", vid=0x303A, pid=0x1001, hwid="USB")]
    dev = FakeSerialDevice()
    mgr = SerialManager(store, cfg, serial_factory=lambda **_kw: dev, port_lister=lambda: ports)
    try:
        mgr.connect(port="COM8", baud_rate=115200, auto_reconnect=False)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and not mgr.get_status()["timeout_warning"]:
            time.sleep(0.03)
        assert mgr.get_status()["timeout_warning"] is True

        # Sending fresh telemetry clears timeout warning
        dev.push_line("[SYSTEM] Heartbeat OK")
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and mgr.get_status()["timeout_warning"]:
            time.sleep(0.03)
        assert mgr.get_status()["timeout_warning"] is False
    finally:
        mgr.close()
        db.close()
