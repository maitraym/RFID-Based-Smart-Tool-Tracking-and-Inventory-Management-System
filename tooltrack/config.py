"""Runtime configuration loader for ToolTrack Sentinel."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass
class AppConfig:
    host: str = "0.0.0.0"
    port: int = 8000
    default_baud_rate: int = 115200
    supported_baud_rates: list[int] = field(
        default_factory=lambda: [9600, 57600, 115200, 230400, 460800, 921600]
    )
    serial_timeout_sec: float = 0.5
    serial_no_data_timeout_sec: float = 6.0
    auto_reconnect_interval_sec: float = 3.0
    discovery_port: int = 4210
    enable_discovery: bool = True
    access_window_sec: int = 120
    stale_timeout_sec: float = 12.0
    history_limit: int = 300
    db_path: Path = field(default_factory=lambda: BASE_DIR / "tooltrack.db")
    uploads_dir: Path = field(default_factory=lambda: BASE_DIR / "uploads")
    device_api_key: str = ""

    @classmethod
    def load(cls, config_file: Path | None = None, overrides: dict[str, Any] | None = None) -> "AppConfig":
        raw: dict[str, Any] = {}
        candidate = config_file or (BASE_DIR / "config.json")
        if not candidate.exists():
            candidate = BASE_DIR / "config.example.json"
        if candidate.exists():
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raw = {}

        if overrides:
            raw.update(overrides)

        host = str(os.environ.get("TOOLTRACK_HOST", raw.get("host", "0.0.0.0")))
        port = int(os.environ.get("TOOLTRACK_PORT", raw.get("port", 8000)))
        default_baud = int(os.environ.get("TOOLTRACK_BAUD", raw.get("default_baud_rate", 115200)))
        discovery_port = int(os.environ.get("TOOLTRACK_DISCOVERY_PORT", raw.get("discovery_port", 4210)))
        stale_sec = float(os.environ.get("TOOLTRACK_STALE_SEC", raw.get("stale_timeout_sec", 12.0)))
        history_limit = int(raw.get("history_limit", 300))

        db_val = Path(raw.get("db_path", "tooltrack.db"))
        if not db_val.is_absolute():
            db_val = BASE_DIR / db_val

        uploads_val = Path(raw.get("uploads_dir", "uploads"))
        if not uploads_val.is_absolute():
            uploads_val = BASE_DIR / uploads_val

        # Read API key from environment or local config.json without exposing it in logs/docs.
        device_key = os.environ.get("TOOLTRACK_DEVICE_KEY", raw.get("device_api_key", ""))
        if not device_key:
            device_key = "REPLACE_WITH_A_LONG_RANDOM_DEVICE_KEY"

        return cls(
            host=host,
            port=port,
            default_baud_rate=default_baud,
            supported_baud_rates=[int(b) for b in raw.get("supported_baud_rates", [9600, 57600, 115200, 230400, 460800, 921600])],
            serial_timeout_sec=float(raw.get("serial_timeout_sec", 0.5)),
            serial_no_data_timeout_sec=float(raw.get("serial_no_data_timeout_sec", 6.0)),
            auto_reconnect_interval_sec=float(raw.get("auto_reconnect_interval_sec", 3.0)),
            discovery_port=discovery_port,
            enable_discovery=bool(raw.get("enable_discovery", True)),
            access_window_sec=int(raw.get("access_window_sec", 120)),
            stale_timeout_sec=stale_sec,
            history_limit=max(20, history_limit),
            db_path=db_val,
            uploads_dir=uploads_val,
            device_api_key=str(device_key),
        )
