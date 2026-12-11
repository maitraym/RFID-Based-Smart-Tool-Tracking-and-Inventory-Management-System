"""Tests for JSONL telemetry parsing, validation, and debug line separation."""

import json

from tooltrack.telemetry import SCHEMA_ID, parse_serial_line


def _valid_telemetry_line(**overrides):
    sensors = [
        {
            "slot": i,
            "tool": f"Tool {i}",
            "gpio": [13, 14, 16, 17, 35, 34, 32, 33, 25, 26][i - 1],
            "raw": 0 if i % 2 == 1 else 1,
            "init": True,
            "present": (i % 2 == 1),
            "status": "PRESENT" if i % 2 == 1 else "REMOVED",
        }
        for i in range(1, 11)
    ]
    payload = {
        "schema": SCHEMA_ID,
        "type": "telemetry",
        "uptime_ms": 12500,
        "generation": 4,
        "initialized_count": 10,
        "present_count": 5,
        "removed_count": 5,
        "availability_pct": 50.0,
        "all_ready": True,
        "session_active": False,
        "relay_on": False,
        "active_worker": "",
        "active_worker_id": "",
        "session_remaining_sec": 0,
        "wifi_connected": True,
        "wifi_ip": "192.168.1.40",
        "wifi_rssi": -55,
        "api_url": "",
        "api_ok": False,
        "rfid_ok": True,
        "rfid_version": 146,
        "free_heap": 245000,
        "sensors": sensors,
    }
    payload.update(overrides)
    return json.dumps(payload)


def test_valid_jsonl_telemetry_and_calculated_fields():
    pkt = parse_serial_line(_valid_telemetry_line())
    assert pkt.kind == "telemetry"
    assert pkt.data["present_count"] == 5
    assert pkt.data["removed_count"] == 5
    assert pkt.data["availability_pct"] == 50.0
    assert pkt.data["all_ready"] is True
    assert pkt.data["free_heap"] == 245000
    assert len(pkt.data["sensors"]) == 10


def test_corrupted_and_incomplete_packets_are_rejected_safely():
    # Truncated JSON
    p1 = parse_serial_line('{"schema":"tooltrack.v1","type":"telemetry","uptime_ms":10')
    assert p1.kind == "corrupted"

    # Non-UTF8 bytes
    p2 = parse_serial_line(b"\xff\xfe{bad")
    assert p2.kind == "corrupted"

    # NaN rejected
    p3 = parse_serial_line('{"schema":"tooltrack.v1","type":"telemetry","uptime_ms":NaN,"sensors":[]}')
    assert p3.kind == "corrupted"

    # Missing sensors array
    p4 = parse_serial_line(json.dumps({"schema": SCHEMA_ID, "type": "telemetry", "uptime_ms": 100}))
    assert p4.kind == "invalid"

    # Invalid slot and unsupported GPIO pin
    bad_sensors = _valid_telemetry_line(
        sensors=[{"slot": 99, "gpio": 13, "present": True}]
    )
    assert parse_serial_line(bad_sensors).kind == "invalid"

    bad_gpio = _valid_telemetry_line(
        sensors=[{"slot": 1, "gpio": 99, "present": True}]
    )
    assert parse_serial_line(bad_gpio).kind == "invalid"

    # Negative free_heap rejected
    bad_heap = _valid_telemetry_line(free_heap=-10)
    assert parse_serial_line(bad_heap).kind == "invalid"


def test_valid_events_and_debug_separation():
    mv = parse_serial_line(
        json.dumps(
            {
                "schema": SCHEMA_ID,
                "type": "movement",
                "slot": 3,
                "gpio": 16,
                "tool": "wire cutter",
                "present": False,
                "event": "TOOL_REMOVED",
            }
        )
    )
    assert mv.kind == "movement"
    assert mv.data["slot_number"] == 3
    assert mv.data["present"] is False

    rfid = parse_serial_line(
        json.dumps({"schema": SCHEMA_ID, "type": "rfid_scan", "uid": "c5ccc7d6", "pending_usb_auth": True})
    )
    assert rfid.kind == "rfid_scan"
    assert rfid.data["uid"] == "C5CCC7D6"
    assert rfid.data["pending_usb_auth"] is True

    bad_rfid = parse_serial_line(json.dumps({"schema": SCHEMA_ID, "type": "rfid_scan", "uid": "NOT-HEX!"}))
    assert bad_rfid.kind == "invalid"

    # Debug lines must stay cleanly separated as debug
    dbg = parse_serial_line("[SYSTEM] Ready. Scan an RFID card to begin.")
    assert dbg.kind == "debug"

    # Legacy LIVE SENSOR MONITOR row still parsed cleanly
    txt_row = parse_serial_line("01    Tube Cutter          13    HIGH   HIGH    REMOVED")
    assert txt_row.kind == "text_sensor_row"
    assert txt_row.data["slot_number"] == 1
    assert txt_row.data["present"] is False
