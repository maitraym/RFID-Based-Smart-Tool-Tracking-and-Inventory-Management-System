"""Single-owner USB Serial COM port manager with ESP32 auto-detection and auto-reconnect."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

import serial
from serial import SerialException
from serial.tools import list_ports

from .config import AppConfig
from .state_store import StateStore
from .telemetry import parse_serial_line


# Known USB-UART bridge VIDs commonly used on ESP32 DevKit boards
ESP32_USB_VIDS: dict[int, str] = {
    0x10C4: "Silicon Labs CP210x",
    0x1A86: "WCH CH340/CH341/CH9102",
    0x0403: "FTDI FT232",
    0x303A: "Espressif Native USB",
}

_ESP32_DESC_KEYWORDS = ("CP210", "CH340", "CH341", "CH910", "ESP32", "UART", "USB-SERIAL", "FTDI")


def classify_port(port_info: Any) -> dict[str, Any]:
    """Extract USB metadata and identify likely ESP32 COM ports."""
    device = str(getattr(port_info, "device", "") or "").strip()
    desc = str(getattr(port_info, "description", "") or "").strip()
    manufacturer = str(getattr(port_info, "manufacturer", "") or "").strip()
    hwid = str(getattr(port_info, "hwid", "") or "").strip()
    vid = getattr(port_info, "vid", None)
    pid = getattr(port_info, "pid", None)

    reason = ""
    is_esp32 = False
    if isinstance(vid, int) and vid in ESP32_USB_VIDS:
        is_esp32 = True
        reason = f"Matched USB VID 0x{vid:04X} ({ESP32_USB_VIDS[vid]})"
    else:
        haystack = f"{desc} {manufacturer} {hwid}".upper()
        for kw in _ESP32_DESC_KEYWORDS:
            if kw in haystack:
                is_esp32 = True
                reason = f"Matched adapter keyword '{kw}'"
                break

    vid_hex = f"0x{vid:04X}" if isinstance(vid, int) else None
    pid_hex = f"0x{pid:04X}" if isinstance(pid, int) else None

    return {
        "port": device,
        "description": desc or device,
        "manufacturer": manufacturer,
        "vid": vid_hex,
        "pid": pid_hex,
        "hwid": hwid,
        "is_esp32_likely": is_esp32,
        "reason": reason,
    }


def _is_occupied_error(exc: Exception) -> bool:
    if isinstance(exc, PermissionError):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "access is denied",
            "permissionerror",
            "permission denied",
            "resource busy",
            "could not exclusively lock",
            "being used by another process",
        )
    )


class SerialManager:
    """Manages a single background worker owning the ESP32 USB Serial connection."""

    def __init__(
        self,
        store: StateStore,
        config: AppConfig,
        serial_factory: Callable[..., Any] | None = None,
        port_lister: Callable[[], list[Any]] | None = None,
    ) -> None:
        self.store = store
        self.config = config
        self._serial_factory = serial_factory or serial.Serial
        self._port_lister = port_lister or list_ports.comports

        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._ser: Any = None

        self._state: str = "disconnected"  # disconnected | connecting | connected | reconnecting | error
        self._requested_port: str = "AUTO"
        self._active_port: str = ""
        self._baud_rate: int = config.default_baud_rate
        self._auto_reconnect: bool = True
        self._error: str = ""
        self._occupied: bool = False
        self._last_rx_monotonic: float = 0.0
        self._connected_at_monotonic: float = 0.0
        self._timeout_warning: bool = False

        self._pending_text_slots: dict[int, dict[str, Any]] = {}
        self._pending_usb_auth_uid: str = ""
        self._pending_usb_auth_at: float = 0.0

    def list_ports(self) -> list[dict[str, Any]]:
        try:
            raw_ports = list(self._port_lister())
        except Exception:
            raw_ports = []
        items = [classify_port(p) for p in raw_ports if getattr(p, "device", None)]
        items.sort(key=lambda item: (0 if item["is_esp32_likely"] else 1, item["port"]))
        return items

    def resolve_target_port(self, requested_port: str | None) -> str:
        clean = str(requested_port or "AUTO").strip()
        if clean and clean.upper() != "AUTO":
            return clean
        ports = self.list_ports()
        for p in ports:
            if p["is_esp32_likely"]:
                return p["port"]
        if ports:
            return ports[0]["port"]
        return ""

    def connect(
        self,
        port: str = "AUTO",
        baud_rate: int | None = None,
        auto_reconnect: bool | None = None,
    ) -> dict[str, Any]:
        baud = int(baud_rate or self.config.default_baud_rate)
        if baud < 1200 or baud > 2000000:
            raise ValueError("Baud rate must be between 1200 and 2000000")

        self.disconnect(keep_error=False)

        with self._lock:
            self._requested_port = str(port or "AUTO").strip() or "AUTO"
            self._baud_rate = baud
            if auto_reconnect is not None:
                self._auto_reconnect = bool(auto_reconnect)
            self._error = ""
            self._occupied = False
            self._timeout_warning = False

            target = self.resolve_target_port(self._requested_port)
            if not target:
                self._state = "error"
                self._error = "No COM ports detected. Connect the ESP32 via USB cable and click Refresh."
                self.store.publish("refresh", {"reason": "serial-error"})
                raise RuntimeError(self._error)

            self._open_serial(target, baud)
            self._stop_event.clear()
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="esp32-serial-worker",
                daemon=True,
            )
            self._worker_thread.start()

        self.store.add_debug_log("USB_SERIAL", f"Connected to {target} @ {baud} baud")
        self.store.publish("refresh", {"reason": "serial-connected"})
        return self.get_status()

    def _open_serial(self, target_port: str, baud: int) -> None:
        try:
            ser = self._serial_factory(
                port=target_port,
                baudrate=baud,
                timeout=self.config.serial_timeout_sec,
                write_timeout=1.0,
            )
            try:
                ser.dtr = False
                ser.rts = False
            except Exception:
                pass
        except Exception as exc:
            self._occupied = _is_occupied_error(exc)
            if self._occupied:
                self._error = (
                    f"{target_port} is already open in Arduino Serial Monitor or another application. "
                    "Close the other program and try again."
                )
            else:
                self._error = f"Could not open {target_port}: {exc}"
            self._state = "error"
            self._active_port = ""
            self.store.publish("refresh", {"reason": "serial-error"})
            raise RuntimeError(self._error) from exc

        now_mono = time.monotonic()
        self._ser = ser
        self._active_port = target_port
        self._state = "connected"
        self._error = ""
        self._occupied = False
        self._last_rx_monotonic = now_mono
        self._connected_at_monotonic = now_mono
        self._timeout_warning = False

    def disconnect(self, keep_error: bool = False) -> dict[str, Any]:
        self._stop_event.set()
        thread_to_join: threading.Thread | None = None
        with self._lock:
            thread_to_join = self._worker_thread
            self._worker_thread = None
            if self._ser is not None:
                try:
                    self._ser.close()
                except Exception:
                    pass
                self._ser = None
            self._state = "disconnected"
            self._active_port = ""
            self._pending_text_slots.clear()
            self._timeout_warning = False
            if not keep_error:
                self._error = ""
                self._occupied = False

        if thread_to_join and thread_to_join is not threading.current_thread():
            thread_to_join.join(timeout=2.0)

        self.store.publish("refresh", {"reason": "serial-disconnected"})
        return self.get_status()

    def set_auto_reconnect(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self._auto_reconnect = bool(enabled)
        self.store.publish("refresh", {"reason": "serial-config"})
        return self.get_status()

    def send_line(self, command: str) -> bool:
        clean = str(command or "").replace("\r", "").replace("\n", " ").strip()
        if not clean:
            return False
        with self._write_lock:
            with self._lock:
                ser = self._ser
                is_connected = self._state == "connected" and ser is not None
            if not is_connected:
                return False
            try:
                ser.write((clean + "\n").encode("utf-8"))
                if hasattr(ser, "flush"):
                    ser.flush()
                self.store.add_debug_log("TX->USB", clean)
                return True
            except Exception as exc:
                self.store.add_debug_log("USB_ERR", f"Failed writing '{clean}': {exc}")
                return False

    def _flush_text_slots(self) -> None:
        if not self._pending_text_slots:
            return
        samples = [
            self._pending_text_slots[k]
            for k in sorted(self._pending_text_slots)
            if self._pending_text_slots[k].get("initialized", True)
        ]
        self._pending_text_slots.clear()
        if samples:
            self.store.process_sensor_samples(samples, {}, source="USB_SERIAL")

    def _process_raw_line(self, raw_line: str | bytes) -> None:
        packet = parse_serial_line(raw_line)

        if packet.kind == "text_sensor_row":
            slot = packet.data["slot_number"]
            self._pending_text_slots[slot] = packet.data
            if slot == 10 or len(self._pending_text_slots) == 10:
                self._flush_text_slots()
            return

        if packet.kind == "debug" and self._pending_text_slots:
            line = packet.data.get("line", "")
            if line.startswith("----") or line.startswith("SENSOR GENERATION:"):
                self._flush_text_slots()

        if packet.kind == "text_rfid_scan":
            self._pending_usb_auth_uid = packet.data["uid"]
            self._pending_usb_auth_at = time.monotonic()
            self.store.ingest_packet(packet, source="USB_SERIAL")
            return

        if packet.kind == "text_rfid_fail":
            if self._pending_usb_auth_uid and (time.monotonic() - self._pending_usb_auth_at) < 8.0:
                uid = self._pending_usb_auth_uid
                self._pending_usb_auth_uid = ""
                res = self.store.process_rfid_scan(uid, source="USB_SERIAL", dedup_window_sec=0.0)
                if res.get("allowed"):
                    self.send_line(f"USB_AUTH {res.get('worker_id', 'USB')}|{res.get('worker_name', 'Worker')}")
                else:
                    self.send_line(f"USB_DENY {uid}")
            return

        auth_result = self.store.ingest_packet(packet, source="USB_SERIAL")
        if packet.kind == "rfid_scan" and packet.data.get("pending_usb_auth") and auth_result is not None:
            if auth_result.get("allowed"):
                self.send_line(
                    f"USB_AUTH {auth_result.get('worker_id', 'USB')}|{auth_result.get('worker_name', 'Worker')}"
                )
            else:
                self.send_line(f"USB_DENY {packet.data['uid']}")

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                ser = self._ser
                state = self._state
                active_port = self._active_port
                baud = self._baud_rate
                requested = self._requested_port
                auto_reconnect = self._auto_reconnect

            if state == "connected" and ser is not None:
                try:
                    raw = ser.readline()
                    now_mono = time.monotonic()
                    if raw:
                        with self._lock:
                            self._last_rx_monotonic = now_mono
                            was_warn = self._timeout_warning
                            self._timeout_warning = False
                        self._process_raw_line(raw)
                        if was_warn:
                            self.store.publish("refresh", {"reason": "serial-resumed"})
                    else:
                        # No bytes within serial_timeout_sec; check communication timeout threshold
                        with self._lock:
                            silence = now_mono - self._last_rx_monotonic
                            if (
                                not self._timeout_warning
                                and silence >= self.config.serial_no_data_timeout_sec
                            ):
                                self._timeout_warning = True
                                self.store.add_debug_log(
                                    "USB_WARN",
                                    f"No telemetry received on {active_port} for {int(silence)}s",
                                )
                                self.store.publish("refresh", {"reason": "serial-timeout"})
                except (SerialException, OSError, ValueError) as exc:
                    with self._lock:
                        try:
                            if self._ser:
                                self._ser.close()
                        except Exception:
                            pass
                        self._ser = None
                        self._pending_text_slots.clear()
                        self._error = f"USB connection lost on {active_port}: {exc}"
                        self._state = "reconnecting" if auto_reconnect else "error"
                    self.store.add_debug_log("USB_ERR", f"Disconnected unexpectedly from {active_port}: {exc}")
                    self.store.publish("refresh", {"reason": "serial-lost"})
                    if not auto_reconnect:
                        break
            elif state == "reconnecting":
                if self._stop_event.wait(self.config.auto_reconnect_interval_sec):
                    break
                target = self.resolve_target_port(requested) or active_port
                if not target:
                    continue
                try:
                    with self._lock:
                        self._open_serial(target, baud)
                    self.store.add_debug_log("USB_SERIAL", f"Reconnected to {target} @ {baud} baud")
                    self.store.publish("refresh", {"reason": "serial-reconnected"})
                except RuntimeError:
                    with self._lock:
                        if not self._auto_reconnect:
                            break
                        self._state = "reconnecting"
            else:
                break

    def get_status(self, include_ports: bool = False) -> dict[str, Any]:
        with self._lock:
            now_mono = time.monotonic()
            silence_sec = (
                round(now_mono - self._last_rx_monotonic, 1)
                if self._state == "connected" and self._last_rx_monotonic > 0
                else None
            )
            payload: dict[str, Any] = {
                "connected": self._state == "connected",
                "state": self._state,
                "port": self._active_port,
                "requested_port": self._requested_port,
                "baud_rate": self._baud_rate,
                "supported_baud_rates": self.config.supported_baud_rates,
                "auto_reconnect": self._auto_reconnect,
                "occupied": self._occupied,
                "timeout_warning": self._timeout_warning,
                "silence_sec": silence_sec,
                "error": self._error,
            }
        if include_ports:
            payload["ports"] = self.list_ports()
        return payload

    def close(self) -> None:
        self.disconnect(keep_error=False)
