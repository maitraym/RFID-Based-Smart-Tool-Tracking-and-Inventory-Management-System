# ToolTrack Sentinel — Test Execution & Validation Report

## 1. Automated Software & Simulated Communication Tests (`pytest`)

Command executed in `.venv`:
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

Results (**10 passed in 3.72s**):
- `tests/test_telemetry.py::test_valid_jsonl_telemetry_and_calculated_fields` — **PASSED**
- `tests/test_telemetry.py::test_corrupted_and_incomplete_packets_are_rejected_safely` — **PASSED** (truncated JSON, invalid UTF-8 bytes, `NaN`, missing `sensors`, invalid slot/GPIO, negative `free_heap`)
- `tests/test_telemetry.py::test_valid_events_and_debug_separation` — **PASSED** (JSONL `movement`, `rfid_scan`, invalid RFID hex rejection, human-readable `[SYSTEM]` debug separation, legacy `LIVE SENSOR MONITOR` row parsing)
- `tests/test_serial_manager.py::test_com_port_detection_identifies_esp32_adapters` — **PASSED** (VID/PID matching for CH340 `0x1A86` and CP210x `0x10C4`)
- `tests/test_serial_manager.py::test_occupied_port_reports_clear_error` — **PASSED** (simulated `PermissionError` / Access Denied reports Arduino Serial Monitor guidance)
- `tests/test_serial_manager.py::test_continuous_telemetry_usb_rfid_auth_and_auto_reconnect` — **PASSED** (mock serial stream + USB unplug + auto-reconnect + offline-Wi-Fi `USB_AUTH` reply for card `C5CCC7D6`)
- `tests/test_serial_manager.py::test_communication_timeout_warning_and_recovery` — **PASSED** (no-data timeout detection & automatic clear on resumed traffic)
- `tests/test_app_and_sse.py::test_workers_rfid_cards_tools_and_wifi_endpoints` — **PASSED** (HTTP 401 auth check, `/api/device/slot-pins`, `/api/device/rfid` for `C5CCC7D6`, `0E19F0066`, `28B8B8E7`, `/api/device/sensors` worker attribution, worker/card/tool CRUD, GPIO conflict 409, CSV export, zero leaked API keys)
- `tests/test_app_and_sse.py::test_bounded_history_and_stale_detection` — **PASSED** (`history_limit` enforcement and `stale=True` after `stale_timeout_sec`)
- `tests/test_app_and_sse.py::test_wifi_udp_discovery_and_multiple_sse_clients` — **PASSED** (`TOOLTRACK_DISCOVER_V1` → `TOOLTRACK_SERVER_V1:<port>` + 2 concurrent live SSE clients receiving `connected` and `refresh`)

## 2. Frontend Integrity & Live Server Verification

- **JavaScript Syntax Check (`node --check static/app.js`)**: **PASSED**
- **DOM ID Cross-Check (`static/app.js` ↔ `static/index.html`)**: **123/123** element IDs matched (`Missing: []`)
- **Live Server Startup (`app.py` on `0.0.0.0:8000`)**:
  - Verified HTTP `200` on `/` and `/api/dashboard` (`10` slots, `5` workers).
  - Verified UDP Discovery active on port `4210` and LAN IPv4 detection printed cleanly without hard-coded IPs or credentials.

## 3. Firmware Compilation & Physical Hardware Status

- **ESP32 Firmware Compilation**: **Not executed in this environment** (`arduino-cli` is not installed on this Windows host). Compile and upload `tool_tracking.ino` via Arduino IDE 2.x with `MFRC522` and `LiquidCrystal_I2C` libraries.
- **Physical Hardware Testing**: **Not executed** (no physical ESP32 COM port was attached during automated validation; USB Serial behavior was verified using `FakeSerialDevice` mocks in `tests/test_serial_manager.py`).
