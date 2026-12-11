"""Thread-safe SQLite database layer for ToolTrack Sentinel."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


SUPPORTED_GPIO_PINS = (13, 14, 16, 17, 25, 26, 32, 33, 34, 35, 36, 39)


def normalize_uid(uid: Any) -> str:
    return str(uid or "").strip().upper()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Thread-safe SQLite store for sensor slots, workers, RFID cards, and transactions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._create_tables()
            self._seed_initial_data()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def _create_tables(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS slots (
              slot_number INTEGER PRIMARY KEY CHECK(slot_number BETWEEN 1 AND 10),
              tool_name TEXT NOT NULL,
              tool_code TEXT NOT NULL DEFAULT '',
              gpio_pin INTEGER NOT NULL UNIQUE,
              is_assigned INTEGER NOT NULL DEFAULT 1,
              status TEXT NOT NULL DEFAULT 'Active',
              photo_url TEXT NOT NULL DEFAULT '',
              reed_raw_state INTEGER NOT NULL DEFAULT 0,
              present INTEGER NOT NULL DEFAULT 1,
              last_handled_by TEXT NOT NULL DEFAULT 'UNKNOWN / UNAUTHORIZED',
              last_handled_worker_id INTEGER,
              last_movement_at TEXT,
              last_sensor_update_at TEXT
            );

            CREATE TABLE IF NOT EXISTS workers (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              name TEXT NOT NULL,
              employee_code TEXT NOT NULL UNIQUE,
              department TEXT NOT NULL DEFAULT 'Workshop',
              role TEXT NOT NULL DEFAULT 'Technician',
              phone TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'Active',
              created_at TEXT NOT NULL,
              last_access_at TEXT
            );

            CREATE TABLE IF NOT EXISTS rfid_cards (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              card_uid TEXT NOT NULL UNIQUE,
              worker_id INTEGER REFERENCES workers(id) ON DELETE SET NULL,
              label TEXT NOT NULL DEFAULT 'Primary RFID Tag',
              status TEXT NOT NULL DEFAULT 'Active',
              assigned_at TEXT NOT NULL,
              last_used_at TEXT
            );

            CREATE TABLE IF NOT EXISTS transactions (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              created_at TEXT NOT NULL,
              event_type TEXT NOT NULL,
              slot_number INTEGER,
              gpio_pin INTEGER,
              tool_name TEXT NOT NULL DEFAULT '',
              tool_code TEXT NOT NULL DEFAULT '',
              worker_id INTEGER,
              worker_name TEXT NOT NULL DEFAULT '',
              employee_code TEXT NOT NULL DEFAULT '',
              card_uid TEXT NOT NULL DEFAULT '',
              authorized INTEGER NOT NULL DEFAULT 0,
              source TEXT NOT NULL DEFAULT 'USB_SERIAL',
              details TEXT NOT NULL DEFAULT ''
            );
            """
        )
        self._conn.commit()

    def _seed_initial_data(self) -> None:
        now = datetime.now(timezone.utc)

        def iso_ago(minutes: int = 0) -> str:
            return (now - timedelta(minutes=minutes)).isoformat()

        slot_cnt = self._conn.execute("SELECT COUNT(*) AS cnt FROM slots").fetchone()["cnt"]
        if slot_cnt == 0:
            initial_slots = [
                (1, "Tube Cutter", "01", 13, 1, "Active", 0, 1, "UNKNOWN / UNAUTHORIZED", iso_ago(62)),
                (2, "Hacksaw Blade", "002", 14, 1, "Active", 0, 1, "UNKNOWN / UNAUTHORIZED", iso_ago(860)),
                (3, "wire cutter", "003", 16, 1, "Active", 1, 0, "UNKNOWN / UNAUTHORIZED", iso_ago(59)),
                (4, "plier", "004", 17, 1, "Active", 1, 0, "UNKNOWN / UNAUTHORIZED", iso_ago(59)),
                (5, "Unassigned tool", "", 35, 0, "Unassigned", 0, 1, "—", iso_ago(3200)),
                (6, "paper cutter", "006", 34, 1, "Active", 0, 1, "UNKNOWN / UNAUTHORIZED", iso_ago(435)),
                (7, "Wrench", "007", 32, 1, "Active", 0, 1, "UNKNOWN / UNAUTHORIZED", iso_ago(60)),
                (8, "Screw Driver", "008", 33, 1, "Active", 1, 0, "UNKNOWN / UNAUTHORIZED", iso_ago(45)),
                (9, "Measuring Tape", "009", 25, 1, "Active", 0, 1, "UNKNOWN / UNAUTHORIZED", iso_ago(60)),
                (10, "electric tape", "010", 26, 1, "Active", 1, 0, "UNKNOWN / UNAUTHORIZED", iso_ago(65)),
            ]
            self._conn.executemany(
                """
                INSERT INTO slots (
                  slot_number, tool_name, tool_code, gpio_pin, is_assigned, status,
                  reed_raw_state, present, last_handled_by, last_movement_at, last_sensor_update_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [(*row, iso_ago(0)) for row in initial_slots],
            )

        worker_cnt = self._conn.execute("SELECT COUNT(*) AS cnt FROM workers").fetchone()["cnt"]
        if worker_cnt == 0:
            seed_workers = [
                ("Aarav Sharma", "EMP-101", "Maintenance", "Senior Technician", "+91 98201 44101", "Active", "C5CCC7D6"),
                ("Priya Verma", "EMP-102", "Electrical", "Electrical Lead", "+91 98201 44102", "Active", "0E19F0066"),
                ("Rohan Patel", "EMP-103", "Assembly", "Maintenance Engineer", "+91 98201 44103", "Active", "28B8B8E7"),
                ("Neha Kapoor", "EMP-104", "Quality Control", "QC Inspector", "+91 98201 44104", "Active", None),
                ("Vikram Singh", "EMP-105", "Machining", "Machine Operator", "+91 98201 44105", "Inactive", None),
            ]
            for name, emp_code, dept, role, phone, status, card_uid in seed_workers:
                cur = self._conn.execute(
                    """
                    INSERT INTO workers (name, employee_code, department, role, phone, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (name, emp_code, dept, role, phone, status, iso_ago(180)),
                )
                if card_uid:
                    self._conn.execute(
                        """
                        INSERT INTO rfid_cards (card_uid, worker_id, label, status, assigned_at)
                        VALUES (?, ?, 'Primary RFID Tag', 'Active', ?)
                        """,
                        (normalize_uid(card_uid), cur.lastrowid, iso_ago(180)),
                    )

        tx_cnt = self._conn.execute("SELECT COUNT(*) AS cnt FROM transactions").fetchone()["cnt"]
        if tx_cnt == 0:
            seed_tx = [
                (iso_ago(180), "CARD_ASSIGNED", None, None, "", "", 1, "Aarav Sharma", "EMP-101", "C5CCC7D6", 1, "ADMIN", "Initial RFID assignment"),
                (iso_ago(179), "CARD_ASSIGNED", None, None, "", "", 2, "Priya Verma", "EMP-102", "0E19F0066", 1, "ADMIN", "Initial RFID assignment"),
                (iso_ago(178), "CARD_ASSIGNED", None, None, "", "", 3, "Rohan Patel", "EMP-103", "28B8B8E7", 1, "ADMIN", "Initial RFID assignment"),
                (iso_ago(65), "TOOL_REMOVED", 10, 26, "electric tape", "010", None, "UNKNOWN / UNAUTHORIZED", "", "", 0, "ESP32", "Reed sensor LOW -> HIGH"),
                (iso_ago(62), "TOOL_RETURNED", 1, 13, "Tube Cutter", "01", None, "UNKNOWN / UNAUTHORIZED", "", "", 0, "ESP32", "Reed sensor HIGH -> LOW"),
                (iso_ago(60), "TOOL_RETURNED", 7, 32, "Wrench", "007", None, "UNKNOWN / UNAUTHORIZED", "", "", 0, "ESP32", "Reed sensor HIGH -> LOW"),
                (iso_ago(60), "TOOL_RETURNED", 9, 25, "Measuring Tape", "009", None, "UNKNOWN / UNAUTHORIZED", "", "", 0, "ESP32", "Reed sensor HIGH -> LOW"),
                (iso_ago(59), "TOOL_REMOVED", 4, 17, "plier", "004", None, "UNKNOWN / UNAUTHORIZED", "", "", 0, "ESP32", "Reed sensor LOW -> HIGH"),
                (iso_ago(59), "TOOL_REMOVED", 3, 16, "wire cutter", "003", None, "UNKNOWN / UNAUTHORIZED", "", "", 0, "ESP32", "Reed sensor LOW -> HIGH"),
                (iso_ago(45), "TOOL_REMOVED", 8, 33, "Screw Driver", "008", None, "UNKNOWN / UNAUTHORIZED", "", "", 0, "ESP32", "Reed sensor LOW -> HIGH"),
            ]
            self._conn.executemany(
                """
                INSERT INTO transactions (
                  created_at, event_type, slot_number, gpio_pin, tool_name, tool_code,
                  worker_id, worker_name, employee_code, card_uid, authorized, source, details
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                seed_tx,
            )

        self._conn.commit()

    def get_slots(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM slots ORDER BY slot_number ASC").fetchall()
            return [dict(r) for r in rows]

    def get_slot(self, slot_number: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM slots WHERE slot_number = ?", (slot_number,)).fetchone()
            return dict(row) if row else None

    def update_slot_reading(
        self,
        slot_number: int,
        raw_state: int,
        present: int,
        last_handled_by: str,
        last_handled_worker_id: int | None,
        last_movement_at: str | None,
        last_sensor_update_at: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE slots
                SET reed_raw_state = ?, present = ?, last_handled_by = ?,
                    last_handled_worker_id = ?, last_movement_at = ?, last_sensor_update_at = ?
                WHERE slot_number = ?
                """,
                (
                    raw_state,
                    present,
                    last_handled_by,
                    last_handled_worker_id,
                    last_movement_at,
                    last_sensor_update_at,
                    slot_number,
                ),
            )
            self._conn.commit()

    def update_slot_config(
        self,
        slot_number: int,
        tool_name: str,
        tool_code: str,
        gpio_pin: int,
        status: str,
    ) -> dict[str, Any]:
        with self._lock:
            existing = self.get_slot(slot_number)
            if not existing:
                raise ValueError("Slot not found")
            conflict = self._conn.execute(
                "SELECT slot_number FROM slots WHERE gpio_pin = ? AND slot_number != ?",
                (gpio_pin, slot_number),
            ).fetchone()
            if conflict:
                raise KeyError(f"GPIO {gpio_pin} is already assigned to Slot {conflict['slot_number']}")

            is_assigned = 0 if (tool_name.lower() == "unassigned tool" and not tool_code) else 1
            handler = existing["last_handled_by"]
            if is_assigned and handler == "—":
                handler = "UNKNOWN / UNAUTHORIZED"
            effective_status = status if is_assigned else "Unassigned"

            self._conn.execute(
                """
                UPDATE slots
                SET tool_name = ?, tool_code = ?, gpio_pin = ?, is_assigned = ?, status = ?, last_handled_by = ?
                WHERE slot_number = ?
                """,
                (tool_name, tool_code, gpio_pin, is_assigned, effective_status, handler, slot_number),
            )
            self._conn.commit()
            return self.get_slot(slot_number)  # type: ignore[return-value]

    def unassign_slot(self, slot_number: int) -> dict[str, Any] | None:
        with self._lock:
            existing = self.get_slot(slot_number)
            if not existing:
                return None
            self._conn.execute(
                """
                UPDATE slots
                SET tool_name = 'Unassigned tool', tool_code = '', is_assigned = 0,
                    status = 'Unassigned', photo_url = '', last_handled_by = '—',
                    last_handled_worker_id = NULL
                WHERE slot_number = ?
                """,
                (slot_number,),
            )
            self._conn.commit()
            return existing

    def set_slot_photo(self, slot_number: int, photo_url: str) -> dict[str, Any] | None:
        with self._lock:
            self._conn.execute("UPDATE slots SET photo_url = ? WHERE slot_number = ?", (photo_url, slot_number))
            self._conn.commit()
            return self.get_slot(slot_number)

    def get_workers_with_cards(self) -> list[dict[str, Any]]:
        with self._lock:
            workers = [dict(r) for r in self._conn.execute("SELECT * FROM workers ORDER BY id ASC").fetchall()]
            cards = [dict(r) for r in self._conn.execute("SELECT * FROM rfid_cards ORDER BY id ASC").fetchall()]
            by_worker: dict[int, list[dict[str, Any]]] = {}
            for card in cards:
                wid = card.get("worker_id")
                if wid is not None:
                    by_worker.setdefault(int(wid), []).append(card)
            for w in workers:
                w["cards"] = by_worker.get(int(w["id"]), [])
            return workers

    def get_card_assignments(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                  c.id,
                  c.card_uid,
                  c.worker_id,
                  c.label,
                  c.status AS card_status,
                  c.assigned_at,
                  c.last_used_at,
                  w.name AS worker_name,
                  w.employee_code,
                  w.department,
                  w.role,
                  w.status AS worker_status
                FROM rfid_cards c
                LEFT JOIN workers w ON w.id = c.worker_id
                ORDER BY c.id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_device_workers(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                  w.id AS worker_id,
                  w.name AS worker_name,
                  w.employee_code,
                  w.status AS worker_status,
                  c.card_uid,
                  c.status AS card_status
                FROM rfid_cards c
                JOIN workers w ON w.id = c.worker_id
                ORDER BY w.id ASC
                """
            ).fetchall()
            out = []
            for r in rows:
                is_active = r["card_status"] == "Active" and r["worker_status"] == "Active"
                status = (
                    "Active"
                    if is_active
                    else (r["card_status"] if r["card_status"] != "Active" else r["worker_status"])
                )
                out.append(
                    {
                        "worker_id": r["worker_id"],
                        "worker_name": r["worker_name"],
                        "employee_code": r["employee_code"],
                        "card_uid": r["card_uid"],
                        "status": status,
                        "active": is_active,
                    }
                )
            return out

    def lookup_rfid_card(self, uid: str) -> dict[str, Any] | None:
        clean = normalize_uid(uid)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                  c.id AS card_id,
                  c.card_uid,
                  c.status AS card_status,
                  c.worker_id,
                  w.name AS worker_name,
                  w.employee_code,
                  w.status AS worker_status
                FROM rfid_cards c
                LEFT JOIN workers w ON w.id = c.worker_id
                WHERE UPPER(c.card_uid) = ?
                """,
                (clean,),
            ).fetchone()
            return dict(row) if row else None

    def mark_card_and_worker_used(self, card_id: int, worker_id: int, now_iso: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE rfid_cards SET last_used_at = ? WHERE id = ?", (now_iso, card_id))
            self._conn.execute("UPDATE workers SET last_access_at = ? WHERE id = ?", (now_iso, worker_id))
            self._conn.commit()

    def create_worker(
        self,
        name: str,
        employee_code: str,
        department: str,
        role: str,
        phone: str,
        status: str,
    ) -> dict[str, Any]:
        with self._lock:
            if not employee_code:
                max_row = self._conn.execute("SELECT MAX(id) AS m FROM workers").fetchone()
                next_num = (max_row["m"] or 0) + 101
                employee_code = f"EMP-{next_num}"
            conflict = self._conn.execute(
                "SELECT id FROM workers WHERE UPPER(employee_code) = ?",
                (employee_code.upper(),),
            ).fetchone()
            if conflict:
                raise KeyError(f"Employee code {employee_code} already exists")

            now_iso = utc_now_iso()
            cur = self._conn.execute(
                """
                INSERT INTO workers (name, employee_code, department, role, phone, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (name, employee_code.upper(), department, role, phone, status, now_iso),
            )
            self._conn.commit()
            worker_id = cur.lastrowid
            return next(w for w in self.get_workers_with_cards() if w["id"] == worker_id)

    def update_worker(self, worker_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            existing = self._conn.execute("SELECT * FROM workers WHERE id = ?", (worker_id,)).fetchone()
            if not existing:
                return None
            name = str(fields.get("name", existing["name"])).strip()
            emp_code = str(fields.get("employee_code", existing["employee_code"])).strip().upper()
            dept = str(fields.get("department", existing["department"])).strip() or "Workshop"
            role = str(fields.get("role", existing["role"])).strip() or "Technician"
            phone = str(fields.get("phone", existing["phone"])).strip()
            status = fields.get("status", existing["status"])
            if status not in ("Active", "Inactive", "Suspended"):
                status = existing["status"]
            if not name or not emp_code:
                raise ValueError("Worker name and employee code are required")

            conflict = self._conn.execute(
                "SELECT id FROM workers WHERE UPPER(employee_code) = ? AND id != ?",
                (emp_code, worker_id),
            ).fetchone()
            if conflict:
                raise KeyError(f"Employee code {emp_code} is already in use")

            self._conn.execute(
                """
                UPDATE workers
                SET name = ?, employee_code = ?, department = ?, role = ?, phone = ?, status = ?
                WHERE id = ?
                """,
                (name, emp_code, dept, role, phone, status, worker_id),
            )
            self._conn.commit()
            return next(w for w in self.get_workers_with_cards() if w["id"] == worker_id)

    def delete_worker(self, worker_id: int) -> bool:
        with self._lock:
            existing = self._conn.execute("SELECT id FROM workers WHERE id = ?", (worker_id,)).fetchone()
            if not existing:
                return False
            self._conn.execute("DELETE FROM rfid_cards WHERE worker_id = ?", (worker_id,))
            self._conn.execute("DELETE FROM workers WHERE id = ?", (worker_id,))
            self._conn.commit()
            return True

    def assign_card(
        self,
        worker_id: int,
        card_uid: str,
        label: str = "Primary RFID Tag",
        status: str = "Active",
        force_reassign: bool = True,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        uid = normalize_uid(card_uid)
        if not uid:
            raise ValueError("RFID Card UID is required")
        with self._lock:
            worker = self._conn.execute("SELECT * FROM workers WHERE id = ?", (worker_id,)).fetchone()
            if not worker:
                raise ValueError("Selected worker does not exist")
            now_iso = utc_now_iso()
            existing = self._conn.execute(
                "SELECT * FROM rfid_cards WHERE UPPER(card_uid) = ?",
                (uid,),
            ).fetchone()
            if existing:
                if existing["worker_id"] != worker["id"] and not force_reassign:
                    raise KeyError(f"RFID card {uid} is already assigned to another worker")
                self._conn.execute(
                    """
                    UPDATE rfid_cards SET worker_id = ?, label = ?, status = ?, assigned_at = ?
                    WHERE id = ?
                    """,
                    (worker["id"], label, status, now_iso, existing["id"]),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO rfid_cards (card_uid, worker_id, label, status, assigned_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (uid, worker["id"], label, status, now_iso),
                )
            self._conn.commit()
            card_row = self._conn.execute(
                "SELECT * FROM rfid_cards WHERE UPPER(card_uid) = ?",
                (uid,),
            ).fetchone()
            return dict(card_row), dict(worker)

    def update_card(self, card_id: int, fields: dict[str, Any]) -> bool:
        with self._lock:
            existing = self._conn.execute("SELECT * FROM rfid_cards WHERE id = ?", (card_id,)).fetchone()
            if not existing:
                return False
            status = fields.get("status", existing["status"])
            if status not in ("Active", "Revoked", "Lost"):
                status = existing["status"]
            worker_id = fields.get("worker_id", existing["worker_id"])
            label = str(fields.get("label", existing["label"])).strip() or existing["label"]
            self._conn.execute(
                "UPDATE rfid_cards SET worker_id = ?, label = ?, status = ? WHERE id = ?",
                (worker_id, label, status, card_id),
            )
            self._conn.commit()
            return True

    def delete_card(self, card_id: int) -> bool:
        with self._lock:
            existing = self._conn.execute("SELECT id FROM rfid_cards WHERE id = ?", (card_id,)).fetchone()
            if not existing:
                return False
            self._conn.execute("DELETE FROM rfid_cards WHERE id = ?", (card_id,))
            self._conn.commit()
            return True

    def log_transaction(
        self,
        event_type: str,
        slot_number: int | None = None,
        gpio_pin: int | None = None,
        tool_name: str = "",
        tool_code: str = "",
        worker_id: int | None = None,
        worker_name: str = "",
        employee_code: str = "",
        card_uid: str = "",
        authorized: bool = False,
        source: str = "USB_SERIAL",
        details: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO transactions (
                  created_at, event_type, slot_number, gpio_pin, tool_name, tool_code,
                  worker_id, worker_name, employee_code, card_uid, authorized, source, details
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now_iso(),
                    event_type,
                    slot_number,
                    gpio_pin,
                    tool_name,
                    tool_code,
                    worker_id,
                    worker_name,
                    employee_code,
                    card_uid,
                    1 if authorized else 0,
                    source,
                    details,
                ),
            )
            self._conn.commit()

    def get_transactions(
        self,
        search: str = "",
        event_type: str = "",
        worker_id: str = "",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if event_type and event_type != "ALL":
            clauses.append("event_type = ?")
            params.append(event_type)
        if worker_id:
            clauses.append("worker_id = ?")
            params.append(int(worker_id))
        if search:
            q = f"%{search}%"
            clauses.append(
                "(tool_name LIKE ? OR tool_code LIKE ? OR worker_name LIKE ? OR "
                "employee_code LIKE ? OR card_uid LIKE ? OR event_type LIKE ? OR details LIKE ?)"
            )
            params.extend([q, q, q, q, q, q, q])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = min(max(int(limit or 200), 1), 1000)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM transactions {where_sql} ORDER BY id DESC LIMIT ?",
                (*params, safe_limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_transactions(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) AS cnt FROM transactions").fetchone()["cnt"])
