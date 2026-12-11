"""Thread-safe shared state, bounded telemetry history, and multi-client SSE broker."""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import AppConfig
from .db import SUPPORTED_GPIO_PINS, Database, normalize_uid, utc_now_iso
from .telemetry import ParsedPacket


class StateStore:
    """Thread-safe hub coordinating database state, telemetry metrics, history, and SSE clients."""

    def __init__(self, db: Database, config: AppConfig) -> None:
        self.db = db
        self.config = config
        self._lock = threading.RLock()

        # Bounded time-series history for dashboard graphs
        self.history: deque[dict[str, Any]] = deque(maxlen=config.history_limit)
        self.telemetry_logs: deque[dict[str, Any]] = deque(maxlen=80)
        self.debug_logs: deque[dict[str, Any]] = deque(maxlen=120)

        # Telemetry metrics & quality counters
        self.telemetry: dict[str, Any] = {
            "source": "",
            "last_received_at": None,
            "last_received_monotonic": 0.0,
            "uptime_ms": None,
            "generation": 0,
            "initialized_count": 0,
            "present_count": 6,
            "removed_count": 4,
            "availability_pct": 60.0,
            "all_ready": False,
            "relay_on": False,
            "wifi_connected": False,
            "wifi_ip": "",
            "wifi_rssi": None,
            "api_url": "",
            "api_ok": False,
            "rfid_ok": None,
            "rfid_version": None,
            "free_heap": None,
            "valid_packets": 0,
            "invalid_packets": 0,
            "corrupted_packets": 0,
            "last_packet_error": "",
        }

        self.active_session: dict[str, Any] | None = None
        self.last_unknown_card: dict[str, Any] | None = None
        self._recent_rfid_scans: dict[str, float] = {}
        self._recent_history_at: float = 0.0

        # Multi-client SSE broker
        self._subscribers: set[queue.Queue[tuple[str, dict[str, Any]]]] = set()

        # Seed one initial baseline point from stored slots so charts render immediately
        self._record_history_point(source="INITIAL", min_interval_sec=0.0)

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=64)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_name: str, payload: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait((event_name, payload))
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait((event_name, payload))
                except queue.Full:
                    pass

    def _broadcast_refresh(self, reason: str = "update") -> None:
        self.publish("refresh", {"reason": reason, "at": utc_now_iso()})

    def add_debug_log(self, source: str, text: str) -> None:
        clean = str(text or "").strip()
        if not clean:
            return
        entry = {"at": utc_now_iso(), "source": source, "text": clean}
        with self._lock:
            self.debug_logs.append(entry)
        self.publish("log", {"channel": "debug", **entry})

    def add_telemetry_log(self, source: str, summary: str) -> None:
        entry = {"at": utc_now_iso(), "source": source, "text": summary}
        with self._lock:
            self.telemetry_logs.append(entry)
        self.publish("log", {"channel": "telemetry", **entry})

    def _record_history_point(self, source: str, min_interval_sec: float = 0.8) -> None:
        now_mono = time.monotonic()
        with self._lock:
            if min_interval_sec > 0 and (now_mono - self._recent_history_at) < min_interval_sec:
                return
            self._recent_history_at = now_mono
            slots = self.db.get_slots()
            present_cnt = sum(1 for s in slots if s["present"] == 1)
            removed_cnt = sum(1 for s in slots if s["present"] == 0)
            total = len(slots) or 10
            avail_pct = round((present_cnt * 100.0) / total, 1)
            free_heap = self.telemetry.get("free_heap")
            point = {
                "at": utc_now_iso(),
                "source": source,
                "availability_pct": avail_pct,
                "present_count": present_cnt,
                "removed_count": removed_cnt,
                "free_heap_kb": round(free_heap / 1024.0, 1) if isinstance(free_heap, int) else None,
                "wifi_rssi": self.telemetry.get("wifi_rssi"),
                "session_active": self.get_active_session() is not None,
            }
            self.history.append(point)

    def get_active_session(self) -> dict[str, Any] | None:
        with self._lock:
            if not self.active_session:
                return None
            expires_mono = self.active_session["expires_mono"]
            now_mono = time.monotonic()
            if now_mono >= expires_mono:
                expired = self.active_session
                self.active_session = None
                self.telemetry["relay_on"] = False
                self.db.log_transaction(
                    event_type="SESSION_ENDED",
                    worker_id=expired.get("worker_id"),
                    worker_name=expired.get("worker_name", ""),
                    employee_code=expired.get("employee_code", ""),
                    card_uid=expired.get("card_uid", ""),
                    authorized=True,
                    source=expired.get("source", "SYSTEM"),
                    details=f"Access window expired ({self.config.access_window_sec}s)",
                )
                return None

            rem_sec = max(0, int((expires_mono - now_mono) + 0.999))
            return {
                "active": True,
                "worker_id": self.active_session.get("worker_id"),
                "worker_name": self.active_session.get("worker_name", ""),
                "employee_code": self.active_session.get("employee_code", ""),
                "card_uid": self.active_session.get("card_uid", ""),
                "started_at": self.active_session.get("started_at"),
                "expires_at": self.active_session.get("expires_at"),
                "remaining_sec": rem_sec,
                "source": self.active_session.get("source", ""),
            }

    def end_active_session(self, source: str = "ADMIN", details: str = "Session closed") -> bool:
        with self._lock:
            current = self.get_active_session()
            if not current:
                return False
            self.active_session = None
            self.telemetry["relay_on"] = False
            self.db.log_transaction(
                event_type="SESSION_ENDED",
                worker_id=current.get("worker_id"),
                worker_name=current.get("worker_name", ""),
                employee_code=current.get("employee_code", ""),
                card_uid=current.get("card_uid", ""),
                authorized=True,
                source=source,
                details=details,
            )
        self._broadcast_refresh("session-ended")
        return True

    def process_sensor_samples(
        self,
        samples: list[dict[str, Any]],
        meta: dict[str, Any] | None = None,
        source: str = "USB_SERIAL",
    ) -> dict[str, Any]:
        meta = meta or {}
        now_iso = utc_now_iso()
        now_mono = time.monotonic()

        with self._lock:
            self.telemetry["source"] = source
            self.telemetry["last_received_at"] = now_iso
            self.telemetry["last_received_monotonic"] = now_mono
            for k in (
                "uptime_ms",
                "generation",
                "wifi_connected",
                "wifi_ip",
                "wifi_rssi",
                "api_url",
                "api_ok",
                "rfid_ok",
                "rfid_version",
                "free_heap",
                "relay_on",
            ):
                if k in meta and meta[k] is not None:
                    self.telemetry[k] = meta[k]

            attribution = self.get_active_session()
            movements_recorded = 0

            for sample in samples:
                slot_num = int(sample.get("slot_number", 0))
                if not (1 <= slot_num <= 10):
                    continue
                existing = self.db.get_slot(slot_num)
                if not existing:
                    continue

                if sample.get("initialized") is False:
                    continue

                present = 1 if sample.get("present") else 0
                raw_state = sample.get("raw_state")
                if raw_state not in (0, 1):
                    raw_state = 0 if present == 1 else 1

                changed = existing["present"] != present
                handler = existing["last_handled_by"]
                handler_wid = existing["last_handled_worker_id"]
                movement_at = existing["last_movement_at"]

                if changed:
                    movements_recorded += 1
                    movement_at = now_iso
                    if attribution:
                        emp = attribution.get("employee_code", "")
                        wname = attribution.get("worker_name", "Worker")
                        handler = f"{wname} ({emp})" if emp else wname
                        handler_wid = attribution.get("worker_id")
                    else:
                        handler = "UNKNOWN / UNAUTHORIZED" if existing["is_assigned"] else "—"
                        handler_wid = None

                    self.db.log_transaction(
                        event_type="TOOL_RETURNED" if present == 1 else "TOOL_REMOVED",
                        slot_number=slot_num,
                        gpio_pin=existing["gpio_pin"],
                        tool_name=existing["tool_name"],
                        tool_code=existing["tool_code"],
                        worker_id=attribution.get("worker_id") if attribution else None,
                        worker_name=attribution.get("worker_name") if attribution else "UNKNOWN / UNAUTHORIZED",
                        employee_code=attribution.get("employee_code", "") if attribution else "",
                        card_uid=attribution.get("card_uid", "") if attribution else "",
                        authorized=bool(attribution),
                        source=source,
                        details="Reed sensor HIGH -> LOW" if present == 1 else "Reed sensor LOW -> HIGH",
                    )

                self.db.update_slot_reading(
                    slot_number=slot_num,
                    raw_state=raw_state,
                    present=present,
                    last_handled_by=handler,
                    last_handled_worker_id=handler_wid,
                    last_movement_at=movement_at,
                    last_sensor_update_at=now_iso,
                )

            # Update calculated summary metrics
            slots = self.db.get_slots()
            present_cnt = sum(1 for s in slots if s["present"] == 1)
            removed_cnt = sum(1 for s in slots if s["present"] == 0)
            init_cnt = int(meta.get("initialized_count", len(slots)))
            self.telemetry["present_count"] = present_cnt
            self.telemetry["removed_count"] = removed_cnt
            self.telemetry["initialized_count"] = init_cnt
            self.telemetry["all_ready"] = bool(meta.get("all_ready", init_cnt == 10))
            self.telemetry["availability_pct"] = round((present_cnt * 100.0) / (len(slots) or 10), 1)
            self._record_history_point(source=source, min_interval_sec=0.8)

        self._broadcast_refresh("movement" if movements_recorded else "sensors")
        return {"ok": True, "updated": len(samples), "movements_recorded": movements_recorded}

    def process_rfid_scan(
        self,
        uid_raw: str,
        source: str = "USB_SERIAL",
        dedup_window_sec: float = 2.5,
    ) -> dict[str, Any]:
        uid = normalize_uid(uid_raw)
        if not uid:
            return {"allowed": False, "reason": "Empty card UID", "uid": ""}

        now_mono = time.monotonic()
        now_iso = utc_now_iso()

        with self._lock:
            last_seen = self._recent_rfid_scans.get(uid, 0.0)
            if (now_mono - last_seen) < dedup_window_sec:
                current = self.get_active_session()
                return {
                    "deduped": True,
                    "allowed": current is not None and current.get("card_uid") == uid,
                    "uid": uid,
                    "worker_id": current.get("worker_id") if current else None,
                    "worker_name": current.get("worker_name", "") if current else "",
                    "employee_code": current.get("employee_code", "") if current else "",
                }
            self._recent_rfid_scans[uid] = now_mono
            self.telemetry["last_received_at"] = now_iso
            self.telemetry["last_received_monotonic"] = now_mono

            row = self.db.lookup_rfid_card(uid)
            if not row or row.get("worker_id") is None:
                self.last_unknown_card = {"uid": uid, "scanned_at": now_iso}
                self.db.log_transaction(
                    event_type="ACCESS_DENIED",
                    worker_name="UNKNOWN / UNAUTHORIZED",
                    card_uid=uid,
                    authorized=False,
                    source=source,
                    details="Unassigned or unregistered RFID card",
                )
                self._broadcast_refresh("rfid-denied")
                return {"allowed": False, "reason": "Unassigned RFID card", "uid": uid}

            if row["card_status"] != "Active" or row["worker_status"] != "Active":
                reason = (
                    f"RFID card is {row['card_status']}"
                    if row["card_status"] != "Active"
                    else f"Worker status is {row['worker_status']}"
                )
                self.db.log_transaction(
                    event_type="ACCESS_DENIED",
                    worker_id=row["worker_id"],
                    worker_name=row["worker_name"],
                    employee_code=row["employee_code"],
                    card_uid=uid,
                    authorized=False,
                    source=source,
                    details=reason,
                )
                self._broadcast_refresh("rfid-denied")
                return {
                    "allowed": False,
                    "reason": reason,
                    "uid": uid,
                    "worker_id": row["worker_id"],
                    "worker_name": row["worker_name"],
                    "employee_code": row["employee_code"],
                }

            self.db.mark_card_and_worker_used(row["card_id"], row["worker_id"], now_iso)
            expires_dt = datetime.now(timezone.utc) + timedelta(seconds=self.config.access_window_sec)
            self.active_session = {
                "worker_id": row["worker_id"],
                "worker_name": row["worker_name"],
                "employee_code": row["employee_code"],
                "card_uid": row["card_uid"],
                "started_at": now_iso,
                "expires_at": expires_dt.isoformat(),
                "expires_mono": now_mono + float(self.config.access_window_sec),
                "source": source,
            }
            self.telemetry["relay_on"] = True

            self.db.log_transaction(
                event_type="ACCESS_GRANTED",
                worker_id=row["worker_id"],
                worker_name=row["worker_name"],
                employee_code=row["employee_code"],
                card_uid=row["card_uid"],
                authorized=True,
                source=source,
                details=f"Cabinet unlocked ({self.config.access_window_sec}s access window)",
            )

        self._broadcast_refresh("rfid-granted")
        return {
            "allowed": True,
            "worker_id": row["worker_id"],
            "worker_name": row["worker_name"],
            "employee_code": row["employee_code"],
            "card_uid": row["card_uid"],
            "status": row["worker_status"],
        }

    def ingest_packet(self, packet: ParsedPacket, source: str = "USB_SERIAL") -> dict[str, Any] | None:
        """Apply a parsed telemetry/event/error packet to shared state."""
        if packet.kind == "empty":
            return None

        if packet.kind == "corrupted":
            with self._lock:
                self.telemetry["corrupted_packets"] += 1
                self.telemetry["last_packet_error"] = packet.error
            self.add_debug_log("PACKET_ERR", f"Corrupted packet: {packet.error}")
            self._broadcast_refresh("packet-error")
            return None

        if packet.kind == "invalid":
            with self._lock:
                self.telemetry["invalid_packets"] += 1
                self.telemetry["last_packet_error"] = packet.error
            self.add_debug_log("PACKET_ERR", f"Invalid packet: {packet.error}")
            self._broadcast_refresh("packet-error")
            return None

        if packet.kind == "debug":
            self.add_debug_log(source, packet.data.get("line", ""))
            return None

        if packet.kind == "telemetry":
            d = packet.data
            with self._lock:
                self.telemetry["valid_packets"] += 1
                self.telemetry["last_packet_error"] = ""
            self.process_sensor_samples(d["sensors"], d, source=source)
            self.add_telemetry_log(
                source,
                f"Telemetry: {d['present_count']}/{d['initialized_count']} present "
                f"({d['availability_pct']}%), heap={d.get('free_heap')}B, wifi={d.get('wifi_connected')}",
            )
            return None

        if packet.kind == "movement":
            d = packet.data
            with self._lock:
                self.telemetry["valid_packets"] += 1
            if d.get("gpio_pin") in SUPPORTED_GPIO_PINS:
                self.process_sensor_samples(
                    [
                        {
                            "slot_number": d["slot_number"],
                            "gpio_pin": d["gpio_pin"],
                            "raw_state": 0 if d["present"] else 1,
                            "present": d["present"],
                        }
                    ],
                    {},
                    source=source,
                )
            self.add_telemetry_log(source, f"{d['event']} Slot {d['slot_number']} ({d['tool_name']})")
            return None

        if packet.kind == "rfid_scan":
            d = packet.data
            with self._lock:
                self.telemetry["valid_packets"] += 1
            self.add_telemetry_log(source, f"RFID scan UID {d['uid']}")
            if d.get("pending_usb_auth"):
                return self.process_rfid_scan(d["uid"], source=source)
            # If ESP32 already obtained Wi-Fi decision, make sure dashboard reflects it cleanly
            self.process_rfid_scan(d["uid"], source=source)
            return None

        if packet.kind == "session":
            d = packet.data
            with self._lock:
                self.telemetry["valid_packets"] += 1
            if d["event"] == "SESSION_ENDED":
                self.end_active_session(source=source, details="ESP32 session completed")
            self.add_telemetry_log(source, f"Session event: {d['event']}")
            return None

        if packet.kind == "text_health":
            with self._lock:
                self.telemetry["last_received_at"] = utc_now_iso()
                self.telemetry["last_received_monotonic"] = time.monotonic()
                for k, v in packet.data.items():
                    self.telemetry[k] = v
            self._broadcast_refresh("telemetry")
            return None

        if packet.kind == "text_rfid_scan":
            return self.process_rfid_scan(packet.data["uid"], source=source)

        return None

    def get_dashboard_snapshot(
        self,
        serial_status: dict[str, Any],
        wifi_status: dict[str, Any],
        server_info: dict[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            slots = self.db.get_slots()
            workers = self.db.get_workers_with_cards()
            assignments = self.db.get_card_assignments()
            transactions = self.db.get_transactions(limit=200)
            session = self.get_active_session()

            last_mono = self.telemetry.get("last_received_monotonic", 0.0)
            has_received = self.telemetry.get("last_received_at") is not None
            age_sec = round(time.monotonic() - last_mono, 1) if has_received and last_mono > 0 else None
            is_stale = bool(has_received and age_sec is not None and age_sec > self.config.stale_timeout_sec)

            assigned_tools = [s for s in slots if s["is_assigned"] == 1]
            present_slots = [s for s in slots if s["present"] == 1]
            removed_slots = [s for s in slots if s["present"] == 0]
            active_workers = [w for w in workers if w["status"] == "Active"]
            active_cards = [
                a for a in assignments if a["card_status"] == "Active" and a["worker_status"] == "Active"
            ]

            telemetry_copy = dict(self.telemetry)
            telemetry_copy.pop("last_received_monotonic", None)
            telemetry_copy["data_age_sec"] = age_sec
            telemetry_copy["stale"] = is_stale

            return {
                "slots": slots,
                "workers": workers,
                "assignments": assignments,
                "transactions": transactions,
                "active_session": session,
                "last_unknown_card": self.last_unknown_card,
                "telemetry": telemetry_copy,
                "history": list(self.history),
                "telemetry_logs": list(self.telemetry_logs),
                "debug_logs": list(self.debug_logs),
                "serial": serial_status,
                "wifi": wifi_status,
                "server_info": server_info,
                "stats": {
                    "total_slots": len(slots),
                    "registered_tools": len(assigned_tools),
                    "unassigned_slots": len(slots) - len(assigned_tools),
                    "present_count": len(present_slots),
                    "removed_count": len(removed_slots),
                    "availability_pct": round((len(present_slots) * 100.0) / (len(slots) or 10), 1),
                    "total_workers": len(workers),
                    "active_workers": len(active_workers),
                    "assigned_cards": len(assignments),
                    "active_cards": len(active_cards),
                    "total_transactions": self.db.count_transactions(),
                },
            }
