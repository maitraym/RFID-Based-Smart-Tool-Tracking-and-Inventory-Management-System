"""Strict JSONL telemetry parser, validator, and debug text fallback."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from .db import SUPPORTED_GPIO_PINS


SCHEMA_ID = "tooltrack.v1"

_TEXT_ROW_RE = re.compile(
    r"^(0[1-9]|10)\s+.+?\s+(\d{1,2})\s+(LOW|HIGH)\s+(LOW|HIGH|N/A)\s+(PRESENT|REMOVED|INITIALIZING)\s*$"
)
_WIFI_CONNECTED_RE = re.compile(
    r"^WIFI:\s*CONNECTED\s*\|\s*IP:\s*([0-9.]+)\s*\|\s*RSSI:\s*(-?\d+)\s*dBm",
    re.IGNORECASE,
)
_WIFI_DISCONNECTED_RE = re.compile(r"^WIFI:\s*DISCONNECTED", re.IGNORECASE)
_RFID_HEALTH_RE = re.compile(r"^RFID:\s*(OK|NOT RESPONDING)", re.IGNORECASE)
_HEAP_RE = re.compile(r"^FREE HEAP:\s*(\d+)\s*bytes", re.IGNORECASE)
_UPTIME_RE = re.compile(r"^UPTIME:\s*(\d+)\s*seconds", re.IGNORECASE)
_RFID_SCAN_RE = re.compile(r"\[RFID\]\s+Card scanned.*?UID:\s*([0-9A-Fa-f]+)", re.IGNORECASE)
_RFID_FAIL_RE = re.compile(r"\[RFID\]\s+API request failed", re.IGNORECASE)


@dataclass
class ParsedPacket:
    kind: str
    data: dict[str, Any]
    error: str = ""


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _reject_nonfinite(constant: str) -> Any:
    raise ValueError(f"Non-finite JSON value: {constant}")


def _validate_sensor_entry(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise ValueError("Sensor entry must be an object")

    slot = entry.get("slot", entry.get("slot_number"))
    if not isinstance(slot, int) or isinstance(slot, bool) or not (1 <= slot <= 10):
        raise ValueError(f"Invalid slot number: {slot!r}")

    gpio = entry.get("gpio", entry.get("gpio_pin"))
    if not isinstance(gpio, int) or isinstance(gpio, bool) or gpio not in SUPPORTED_GPIO_PINS:
        raise ValueError(f"Unsupported GPIO pin: {gpio!r}")

    present_val = entry.get("present")
    if not isinstance(present_val, bool):
        raise ValueError(f"Invalid present flag for slot {slot}: {present_val!r}")

    raw_val = entry.get("raw", entry.get("raw_state"))
    if raw_val not in (0, 1) or isinstance(raw_val, bool):
        raw_val = 0 if present_val else 1

    init_val = entry.get("init", entry.get("initialized", True))
    if not isinstance(init_val, bool):
        init_val = True

    tool_name = str(entry.get("tool", entry.get("tool_name", f"Tool {slot}"))).strip()
    status = str(entry.get("status", "PRESENT" if present_val else "REMOVED")).strip().upper()
    if not init_val:
        status = "INITIALIZING"

    return {
        "slot_number": slot,
        "gpio_pin": gpio,
        "raw_state": raw_val,
        "present": present_val,
        "initialized": init_val,
        "tool_name": tool_name,
        "status": status,
    }


def _validate_telemetry_payload(payload: dict[str, Any]) -> ParsedPacket:
    sensors_raw = payload.get("sensors")
    if not isinstance(sensors_raw, list) or len(sensors_raw) == 0:
        return ParsedPacket("invalid", {}, "Missing or empty 'sensors' array")

    validated_sensors: list[dict[str, Any]] = []
    seen_slots: set[int] = set()
    for item in sensors_raw:
        try:
            clean = _validate_sensor_entry(item)
        except ValueError as exc:
            return ParsedPacket("invalid", {}, str(exc))
        if clean["slot_number"] in seen_slots:
            return ParsedPacket("invalid", {}, f"Duplicate slot {clean['slot_number']}")
        seen_slots.add(clean["slot_number"])
        validated_sensors.append(clean)

    uptime_ms = payload.get("uptime_ms", 0)
    if not _is_finite_number(uptime_ms) or uptime_ms < 0:
        return ParsedPacket("invalid", {}, f"Invalid uptime_ms: {uptime_ms!r}")

    free_heap = payload.get("free_heap")
    if free_heap is not None and (not _is_finite_number(free_heap) or free_heap < 0):
        return ParsedPacket("invalid", {}, f"Invalid free_heap: {free_heap!r}")

    wifi_rssi = payload.get("wifi_rssi")
    if wifi_rssi is not None and not _is_finite_number(wifi_rssi):
        return ParsedPacket("invalid", {}, f"Invalid wifi_rssi: {wifi_rssi!r}")

    initialized = [s for s in validated_sensors if s["initialized"]]
    present = [s for s in initialized if s["present"]]
    removed = [s for s in initialized if not s["present"]]
    init_count = len(initialized)
    present_count = len(present)
    removed_count = len(removed)
    availability_pct = round((present_count * 100.0 / init_count), 1) if init_count > 0 else 0.0

    clean_data = {
        "uptime_ms": int(uptime_ms),
        "generation": int(payload.get("generation", 0)) if _is_finite_number(payload.get("generation", 0)) else 0,
        "initialized_count": init_count,
        "present_count": present_count,
        "removed_count": removed_count,
        "availability_pct": availability_pct,
        "all_ready": init_count == 10,
        "session_active": bool(payload.get("session_active", False)),
        "relay_on": bool(payload.get("relay_on", payload.get("session_active", False))),
        "active_worker": str(payload.get("active_worker", "")),
        "active_worker_id": str(payload.get("active_worker_id", "")),
        "session_remaining_sec": int(payload.get("session_remaining_sec", 0))
        if _is_finite_number(payload.get("session_remaining_sec", 0))
        else 0,
        "wifi_connected": bool(payload.get("wifi_connected", False)),
        "wifi_ip": str(payload.get("wifi_ip", "")),
        "wifi_rssi": int(wifi_rssi) if wifi_rssi is not None else None,
        "api_url": str(payload.get("api_url", "")),
        "api_ok": bool(payload.get("api_ok", False)),
        "rfid_ok": bool(payload.get("rfid_ok", True)) if payload.get("rfid_ok") is not None else None,
        "free_heap": int(free_heap) if free_heap is not None else None,
        "sensors": sorted(validated_sensors, key=lambda s: s["slot_number"]),
    }
    return ParsedPacket("telemetry", clean_data)


def parse_serial_line(raw_line: str | bytes) -> ParsedPacket:
    """Parse one serial line into a validated telemetry/event packet or separated debug line."""
    if isinstance(raw_line, bytes):
        try:
            text = raw_line.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            return ParsedPacket("corrupted", {"raw": repr(raw_line)}, f"Invalid UTF-8 bytes: {exc}")
    else:
        text = str(raw_line)

    line = text.strip()
    if not line:
        return ParsedPacket("empty", {})

    if line.startswith("{"):
        try:
            payload = json.loads(line, parse_constant=_reject_nonfinite)
        except (json.JSONDecodeError, ValueError) as exc:
            return ParsedPacket("corrupted", {"raw": line}, f"Malformed JSON packet: {exc}")

        if not isinstance(payload, dict):
            return ParsedPacket("invalid", {"raw": line}, "JSON packet must be an object")

        if payload.get("schema") != SCHEMA_ID:
            return ParsedPacket("invalid", {"raw": line}, f"Unexpected schema: {payload.get('schema')!r}")

        pkt_type = payload.get("type")
        if pkt_type == "telemetry":
            return _validate_telemetry_payload(payload)

        if pkt_type == "movement":
            slot = payload.get("slot")
            present = payload.get("present")
            event = payload.get("event")
            if not isinstance(slot, int) or isinstance(slot, bool) or not (1 <= slot <= 10):
                return ParsedPacket("invalid", {}, f"Invalid movement slot: {slot!r}")
            if not isinstance(present, bool):
                return ParsedPacket("invalid", {}, f"Invalid movement present flag: {present!r}")
            if event not in ("TOOL_REMOVED", "TOOL_RETURNED"):
                return ParsedPacket("invalid", {}, f"Invalid movement event: {event!r}")
            gpio = payload.get("gpio")
            if gpio is not None and (not isinstance(gpio, int) or gpio not in SUPPORTED_GPIO_PINS):
                return ParsedPacket("invalid", {}, f"Invalid movement gpio: {gpio!r}")
            return ParsedPacket(
                "movement",
                {
                    "slot_number": slot,
                    "gpio_pin": gpio,
                    "tool_name": str(payload.get("tool", "")),
                    "present": present,
                    "event": event,
                    "session_active": bool(payload.get("session_active", False)),
                    "worker": str(payload.get("worker", "")),
                    "worker_id": str(payload.get("worker_id", "")),
                },
            )

        if pkt_type == "rfid_scan":
            uid = str(payload.get("uid", "")).strip().upper()
            if not uid or not re.fullmatch(r"[0-9A-F]+", uid):
                return ParsedPacket("invalid", {}, f"Invalid RFID UID: {uid!r}")
            return ParsedPacket(
                "rfid_scan",
                {
                    "uid": uid,
                    "allowed": payload.get("allowed"),
                    "worker": str(payload.get("worker", "")),
                    "worker_id": str(payload.get("worker_id", "")),
                    "http_code": payload.get("http_code"),
                    "pending_usb_auth": bool(payload.get("pending_usb_auth", False)),
                },
            )

        if pkt_type == "session":
            event = payload.get("event")
            if event not in ("SESSION_STARTED", "SESSION_ENDED"):
                return ParsedPacket("invalid", {}, f"Invalid session event: {event!r}")
            return ParsedPacket(
                "session",
                {
                    "event": event,
                    "worker": str(payload.get("worker", "")),
                    "worker_id": str(payload.get("worker_id", "")),
                },
            )

        return ParsedPacket("invalid", {}, f"Unsupported packet type: {pkt_type!r}")

    # Fallback parser for original firmware's human-readable Serial diagnostics
    row_match = _TEXT_ROW_RE.match(line)
    if row_match:
        status = row_match.group(5)
        gpio = int(row_match.group(2))
        if gpio not in SUPPORTED_GPIO_PINS:
            return ParsedPacket("invalid", {}, f"Unsupported GPIO in text row: {gpio}")
        return ParsedPacket(
            "text_sensor_row",
            {
                "slot_number": int(row_match.group(1)),
                "gpio_pin": gpio,
                "raw_state": 0 if row_match.group(3) == "LOW" else 1,
                "initialized": status != "INITIALIZING",
                "present": status == "PRESENT",
                "status": status,
            },
        )

    wifi_match = _WIFI_CONNECTED_RE.match(line)
    if wifi_match:
        return ParsedPacket(
            "text_health",
            {
                "wifi_connected": True,
                "wifi_ip": wifi_match.group(1),
                "wifi_rssi": int(wifi_match.group(2)),
            },
        )
    if _WIFI_DISCONNECTED_RE.match(line):
        return ParsedPacket("text_health", {"wifi_connected": False})

    rfid_health = _RFID_HEALTH_RE.match(line)
    if rfid_health:
        return ParsedPacket("text_health", {"rfid_ok": rfid_health.group(1).upper() == "OK"})

    heap_match = _HEAP_RE.match(line)
    if heap_match:
        return ParsedPacket("text_health", {"free_heap": int(heap_match.group(1))})

    uptime_match = _UPTIME_RE.match(line)
    if uptime_match:
        return ParsedPacket("text_health", {"uptime_ms": int(uptime_match.group(1)) * 1000})

    rfid_scan = _RFID_SCAN_RE.search(line)
    if rfid_scan:
        return ParsedPacket("text_rfid_scan", {"uid": rfid_scan.group(1).upper()})

    if _RFID_FAIL_RE.search(line):
        return ParsedPacket("text_rfid_fail", {})

    return ParsedPacket("debug", {"line": line})
