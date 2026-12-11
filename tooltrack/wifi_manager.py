"""Wi-Fi UDP discovery responder and LAN network interface helper."""

from __future__ import annotations

import socket
import threading
import time
from typing import Any

from .config import AppConfig
from .db import utc_now_iso


DISCOVERY_REQUEST = b"TOOLTRACK_DISCOVER_V1"
DISCOVERY_RESPONSE_PREFIX = "TOOLTRACK_SERVER_V1:"


def get_lan_ipv4_addresses() -> list[str]:
    """Detect non-loopback IPv4 addresses on local network interfaces."""
    ips: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            addr = info[4][0]
            if addr and not addr.startswith("127.") and addr not in ips:
                ips.append(addr)
    except OSError:
        pass

    # Fallback probe using UDP routing table (sends zero packets)
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("10.255.255.255", 1))
            addr = probe.getsockname()[0]
            if addr and not addr.startswith("127.") and addr not in ips:
                ips.insert(0, addr)
        finally:
            probe.close()
    except OSError:
        pass

    return ips


class WifiManager:
    """Manages UDP discovery responder and Wi-Fi HTTP device link state."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._lock = threading.RLock()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        self.discovery_active: bool = False
        self.active_discovery_port: int = config.discovery_port
        self.last_esp_ip: str = ""
        self.last_http_at: str | None = None
        self._last_http_mono: float = 0.0
        self.discovery_error: str = ""

    def start_discovery(self, http_port: int) -> int | None:
        if not self.config.enable_discovery:
            return None
        self.stop_discovery()
        self._stop_event.clear()

        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", self.config.discovery_port))
            sock.settimeout(0.5)
        except OSError as exc:
            with self._lock:
                self.discovery_active = False
                self.discovery_error = str(exc)
            return None

        with self._lock:
            self._sock = sock
            self.active_discovery_port = sock.getsockname()[1]
            self.discovery_active = True
            self.discovery_error = ""

        self._thread = threading.Thread(
            target=self._discovery_loop,
            args=(http_port,),
            name="esp32-udp-discovery",
            daemon=True,
        )
        self._thread.start()
        return self.active_discovery_port

    def _discovery_loop(self, http_port: int) -> None:
        reply = f"{DISCOVERY_RESPONSE_PREFIX}{http_port}".encode("utf-8")
        while not self._stop_event.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                data, addr = sock.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                break

            if data.strip() == DISCOVERY_REQUEST:
                with self._lock:
                    if not self.last_esp_ip:
                        self.last_esp_ip = addr[0]
                try:
                    sock.sendto(reply, addr)
                except OSError:
                    pass

    def record_http_activity(self, remote_ip: str = "") -> None:
        with self._lock:
            self.last_http_at = utc_now_iso()
            self._last_http_mono = time.monotonic()
            if remote_ip:
                self.last_esp_ip = remote_ip

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            online = bool(self._last_http_mono > 0 and (time.monotonic() - self._last_http_mono) < 30.0)
            return {
                "discovery_active": self.discovery_active,
                "discovery_port": self.active_discovery_port,
                "discovery_error": self.discovery_error,
                "wifi_http_online": online,
                "last_esp_ip": self.last_esp_ip,
                "last_http_at": self.last_http_at,
            }

    def stop_discovery(self) -> None:
        self._stop_event.set()
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
            self.discovery_active = False
            thread = self._thread
            self._thread = None
        if thread and thread is not threading.current_thread():
            thread.join(timeout=1.5)

    def close(self) -> None:
        self.stop_discovery()
