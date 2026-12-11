"""ToolTrack Sentinel - Flask entry point for USB Serial & Wi-Fi live monitoring."""

from __future__ import annotations

import base64
import csv
import hmac
import io
import json
import queue
import re
import time
from pathlib import Path
from typing import Any, Callable

from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.serving import make_server

from tooltrack.config import BASE_DIR, AppConfig
from tooltrack.db import SUPPORTED_GPIO_PINS, Database, normalize_uid, utc_now_iso
from tooltrack.serial_manager import SerialManager
from tooltrack.state_store import StateStore
from tooltrack.wifi_manager import WifiManager, get_lan_ipv4_addresses


_DATA_URL_RE = re.compile(r"^data:image/(png|jpeg|jpg|webp|gif);base64,([A-Za-z0-9+/=]+)$", re.IGNORECASE)


def create_app(
    config: AppConfig | None = None,
    serial_factory: Callable[..., Any] | None = None,
    port_lister: Callable[[], list[Any]] | None = None,
) -> Flask:
    cfg = config or AppConfig.load()
    cfg.uploads_dir.mkdir(parents=True, exist_ok=True)
    static_dir = BASE_DIR / "static"

    db = Database(cfg.db_path)
    store = StateStore(db, cfg)
    serial_mgr = SerialManager(store, cfg, serial_factory=serial_factory, port_lister=port_lister)
    wifi_mgr = WifiManager(cfg)

    app = Flask(__name__, static_folder=str(static_dir), static_url_path="")
    app.extensions["tooltrack"] = {
        "config": cfg,
        "db": db,
        "store": store,
        "serial": serial_mgr,
        "wifi": wifi_mgr,
    }

    def shutdown_services() -> None:
        serial_mgr.close()
        wifi_mgr.close()
        db.close()

    app.extensions["tooltrack"]["shutdown"] = shutdown_services

    def require_device_key() -> tuple[dict[str, str], int] | None:
        provided = request.headers.get("X-Device-Key", "")
        if not hmac.compare_digest(provided, cfg.device_api_key):
            return {"error": "Unauthorized device key"}, 401
        return None

    def server_info_payload() -> dict[str, Any]:
        wifi_stat = wifi_mgr.get_status()
        return {
            "port": cfg.port,
            "discovery_port": wifi_stat["discovery_port"],
            "lan_ips": get_lan_ipv4_addresses(),
            "supported_gpio_pins": list(SUPPORTED_GPIO_PINS),
            "supported_baud_rates": cfg.supported_baud_rates,
            "default_baud_rate": cfg.default_baud_rate,
            "stale_timeout_sec": cfg.stale_timeout_sec,
        }

    # --- Dashboard Static Files ---
    @app.get("/")
    def index() -> Response:
        return send_from_directory(str(static_dir), "index.html")

    @app.get("/uploads/<path:filename>")
    def serve_upload(filename: str) -> Response | tuple[dict[str, str], int]:
        resolved = (cfg.uploads_dir / filename).resolve()
        if not str(resolved).startswith(str(cfg.uploads_dir.resolve())) or not resolved.exists():
            return {"error": "File not found"}, 404
        return send_from_directory(str(cfg.uploads_dir), resolved.name)

    # --- ESP32 Wi-Fi Device Endpoints ---
    @app.get("/api/device/slot-pins")
    def device_slot_pins() -> Any:
        err = require_device_key()
        if err:
            return jsonify(err[0]), err[1]
        wifi_mgr.record_http_activity(request.remote_addr or "")
        slots = [
            {
                "slot_number": s["slot_number"],
                "gpio_pin": s["gpio_pin"],
                "tool_name": s["tool_name"],
            }
            for s in db.get_slots()
        ]
        return jsonify({"slots": slots})

    @app.get("/api/device/workers")
    def device_workers() -> Any:
        err = require_device_key()
        if err:
            return jsonify(err[0]), err[1]
        wifi_mgr.record_http_activity(request.remote_addr or "")
        return jsonify({"workers": db.get_device_workers()})

    @app.post("/api/device/sensors")
    def device_sensors() -> Any:
        err = require_device_key()
        if err:
            return jsonify(err[0]), err[1]
        wifi_mgr.record_http_activity(request.remote_addr or "")
        body = request.get_json(silent=True) or {}
        samples = body.get("samples")
        if not isinstance(samples, list):
            return jsonify({"error": "Expected samples array"}), 400
        meta = {
            "wifi_connected": True,
            "wifi_ip": request.remote_addr or "",
            "api_ok": True,
        }
        result = store.process_sensor_samples(samples, meta, source="WIFI_HTTP")
        store.add_telemetry_log("WIFI_HTTP", f"Snapshot received ({len(samples)} slots)")
        return jsonify(result)

    @app.post("/api/device/rfid")
    def device_rfid() -> Any:
        err = require_device_key()
        if err:
            return jsonify(err[0]), err[1]
        wifi_mgr.record_http_activity(request.remote_addr or "")
        body = request.get_json(silent=True) or {}
        res = store.process_rfid_scan(body.get("uid", ""), source="WIFI_HTTP")
        return jsonify(res)

    @app.post("/api/device/session")
    def device_session() -> Any:
        err = require_device_key()
        if err:
            return jsonify(err[0]), err[1]
        wifi_mgr.record_http_activity(request.remote_addr or "")
        body = request.get_json(silent=True) or {}
        if body.get("event") == "SESSION_ENDED":
            store.end_active_session(source="WIFI_HTTP", details="ESP32 session completed")
        return jsonify({"ok": True})

    # --- Dashboard Snapshot & SSE Stream ---
    @app.get("/api/dashboard")
    def dashboard_snapshot() -> Any:
        include_ports = request.args.get("ports") == "1"
        return jsonify(
            store.get_dashboard_snapshot(
                serial_status=serial_mgr.get_status(include_ports=include_ports),
                wifi_status=wifi_mgr.get_status(),
                server_info=server_info_payload(),
            )
        )

    @app.get("/api/events")
    def sse_events() -> Response:
        sub_q = store.subscribe()

        def event_stream():
            try:
                yield f"event: connected\ndata: {json.dumps({'at': utc_now_iso()})}\n\n"
                while True:
                    try:
                        event_name, payload = sub_q.get(timeout=15.0)
                        yield f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"
                    except queue.Empty:
                        yield ": keepalive\n\n"
            finally:
                store.unsubscribe(sub_q)

        return Response(
            event_stream(),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    # --- USB Serial COM Management ---
    @app.get("/api/ports")
    def list_ports_api() -> Any:
        return jsonify({"ports": serial_mgr.list_ports(), "serial": serial_mgr.get_status()})

    @app.post("/api/serial/connect")
    def serial_connect() -> Any:
        body = request.get_json(silent=True) or {}
        port = str(body.get("port", "AUTO"))
        baud = int(body.get("baud_rate", cfg.default_baud_rate))
        auto_reconnect = body.get("auto_reconnect")
        try:
            status = serial_mgr.connect(port=port, baud_rate=baud, auto_reconnect=auto_reconnect)
            if body.get("configure_wifi_url"):
                lan_ips = get_lan_ipv4_addresses()
                if lan_ips:
                    serial_mgr.send_line(f"SET_API http://{lan_ips[0]}:{cfg.port}/api")
            return jsonify({"ok": True, "serial": status})
        except (RuntimeError, ValueError) as exc:
            return jsonify({"error": str(exc), "serial": serial_mgr.get_status()}), 400

    @app.post("/api/serial/disconnect")
    def serial_disconnect() -> Any:
        status = serial_mgr.disconnect(keep_error=False)
        return jsonify({"ok": True, "serial": status})

    @app.post("/api/serial/auto-reconnect")
    def serial_auto_reconnect() -> Any:
        body = request.get_json(silent=True) or {}
        status = serial_mgr.set_auto_reconnect(bool(body.get("enabled", True)))
        return jsonify({"ok": True, "serial": status})

    @app.post("/api/serial/send")
    def serial_send() -> Any:
        body = request.get_json(silent=True) or {}
        cmd = str(body.get("command", ""))
        if not serial_mgr.send_line(cmd):
            return jsonify({"error": "USB Serial is not connected or command is empty"}), 400
        return jsonify({"ok": True})

    # --- Tools & Slots ---
    @app.get("/api/tools")
    def get_tools() -> Any:
        return jsonify({"slots": db.get_slots()})

    @app.put("/api/tools/<int:slot_number>")
    def update_tool(slot_number: int) -> Any:
        if not (1 <= slot_number <= 10):
            return jsonify({"error": "Slot number must be between 1 and 10"}), 400
        existing = db.get_slot(slot_number)
        if not existing:
            return jsonify({"error": "Slot not found"}), 404
        body = request.get_json(silent=True) or {}
        tool_name = str(body.get("tool_name", existing["tool_name"])).strip()
        tool_code = str(body.get("tool_code", existing["tool_code"])).strip()
        gpio_pin = int(body.get("gpio_pin", existing["gpio_pin"]))
        status = str(body.get("status", "Active")).strip() or "Active"
        if not tool_name:
            return jsonify({"error": "Tool name is required"}), 400
        if gpio_pin not in SUPPORTED_GPIO_PINS:
            return jsonify({"error": f"GPIO {gpio_pin} is not a supported ESP32 reed input pin"}), 400
        try:
            updated = db.update_slot_config(slot_number, tool_name, tool_code, gpio_pin, status)
        except KeyError as exc:
            return jsonify({"error": exc.args[0]}), 409

        db.log_transaction(
            event_type="TOOL_UPDATED",
            slot_number=slot_number,
            gpio_pin=gpio_pin,
            tool_name=tool_name,
            tool_code=tool_code,
            authorized=True,
            source="ADMIN",
            details=f"Updated Slot {slot_number} ({tool_name}, GPIO {gpio_pin}, {status})",
        )
        if serial_mgr.get_status()["connected"]:
            serial_mgr.send_line(f"SLOT_NAME {slot_number} {tool_name[:23]}")
        store.publish("refresh", {"reason": "tool-updated"})
        return jsonify({"slot": updated})

    @app.delete("/api/tools/<int:slot_number>")
    def delete_tool(slot_number: int) -> Any:
        prev = db.unassign_slot(slot_number)
        if not prev:
            return jsonify({"error": "Slot not found"}), 404
        db.log_transaction(
            event_type="TOOL_UPDATED",
            slot_number=slot_number,
            gpio_pin=prev["gpio_pin"],
            tool_name=prev["tool_name"],
            tool_code=prev["tool_code"],
            authorized=True,
            source="ADMIN",
            details=f"Removed tool registration from Slot {slot_number}",
        )
        store.publish("refresh", {"reason": "tool-removed"})
        return jsonify({"slot": db.get_slot(slot_number)})

    @app.post("/api/tools/<int:slot_number>/photo")
    def upload_tool_photo(slot_number: int) -> Any:
        existing = db.get_slot(slot_number)
        if not existing:
            return jsonify({"error": "Slot not found"}), 404
        body = request.get_json(silent=True) or {}
        data_url = str(body.get("dataUrl", ""))
        m = _DATA_URL_RE.match(data_url)
        if not m:
            return jsonify({"error": "Expected base64 image data URL (PNG, JPG, WEBP, GIF)"}), 400
        ext = "jpg" if m.group(1).lower() == "jpeg" else m.group(1).lower()
        try:
            raw = base64.b64decode(m.group(2), validate=True)
        except Exception:
            return jsonify({"error": "Invalid base64 image data"}), 400
        if len(raw) > 5 * 1024 * 1024:
            return jsonify({"error": "Image must be 5 MB or smaller"}), 400
        filename = f"slot-{slot_number}-{int(time.time() * 1000)}.{ext}"
        (cfg.uploads_dir / filename).write_bytes(raw)
        photo_url = f"/uploads/{filename}"
        slot = db.set_slot_photo(slot_number, photo_url)
        store.publish("refresh", {"reason": "tool-photo"})
        return jsonify({"photo_url": photo_url, "slot": slot})

    # --- Workers Directory ---
    @app.get("/api/workers")
    def get_workers() -> Any:
        return jsonify({"workers": db.get_workers_with_cards()})

    @app.post("/api/workers")
    def create_worker_api() -> Any:
        body = request.get_json(silent=True) or {}
        name = str(body.get("name", "")).strip()
        if not name:
            return jsonify({"error": "Worker name is required"}), 400
        emp_code = str(body.get("employee_code", "")).strip().upper()
        dept = str(body.get("department", "Workshop")).strip() or "Workshop"
        role = str(body.get("role", "Technician")).strip() or "Technician"
        phone = str(body.get("phone", "")).strip()
        status = body.get("status", "Active")
        if status not in ("Active", "Inactive", "Suspended"):
            status = "Active"
        card_uid = normalize_uid(body.get("card_uid", ""))

        try:
            worker = db.create_worker(name, emp_code, dept, role, phone, status)
        except KeyError as exc:
            return jsonify({"error": exc.args[0]}), 409

        if card_uid:
            card_row, _ = db.assign_card(
                worker_id=worker["id"],
                card_uid=card_uid,
                label=str(body.get("card_label", "Primary RFID Tag")).strip() or "Primary RFID Tag",
                status="Active",
                force_reassign=bool(body.get("force_reassign", True)),
            )
            if store.last_unknown_card and store.last_unknown_card.get("uid") == card_row["card_uid"]:
                store.last_unknown_card = None
            db.log_transaction(
                event_type="CARD_ASSIGNED",
                worker_id=worker["id"],
                worker_name=worker["name"],
                employee_code=worker["employee_code"],
                card_uid=card_row["card_uid"],
                authorized=True,
                source="ADMIN",
                details=f"RFID card {card_row['card_uid']} assigned to {worker['name']}",
            )
            worker = next(w for w in db.get_workers_with_cards() if w["id"] == worker["id"])

        store.publish("refresh", {"reason": "worker-added"})
        return jsonify({"worker": worker}), 201

    @app.put("/api/workers/<int:worker_id>")
    def update_worker_api(worker_id: int) -> Any:
        body = request.get_json(silent=True) or {}
        try:
            updated = db.update_worker(worker_id, body)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except KeyError as exc:
            return jsonify({"error": exc.args[0]}), 409
        if not updated:
            return jsonify({"error": "Worker not found"}), 404
        store.publish("refresh", {"reason": "worker-updated"})
        return jsonify({"worker": updated})

    @app.delete("/api/workers/<int:worker_id>")
    def delete_worker_api(worker_id: int) -> Any:
        if not db.delete_worker(worker_id):
            return jsonify({"error": "Worker not found"}), 404
        store.publish("refresh", {"reason": "worker-deleted"})
        return jsonify({"ok": True})

    # --- RFID Card Assignments ---
    @app.get("/api/cards")
    def get_cards() -> Any:
        return jsonify({"assignments": db.get_card_assignments()})

    @app.post("/api/cards/assign")
    def assign_card_api() -> Any:
        body = request.get_json(silent=True) or {}
        try:
            worker_id = int(body.get("worker_id", 0))
        except (TypeError, ValueError):
            return jsonify({"error": "Valid worker_id is required"}), 400
        card_uid = str(body.get("card_uid", ""))
        label = str(body.get("label", "Primary RFID Tag")).strip() or "Primary RFID Tag"
        status = body.get("status", "Active")
        if status not in ("Active", "Revoked", "Lost"):
            status = "Active"
        force_reassign = body.get("force_reassign", True) is not False

        try:
            card_row, worker = db.assign_card(worker_id, card_uid, label, status, force_reassign)
        except (ValueError, KeyError) as exc:
            msg = exc.args[0] if isinstance(exc, KeyError) else str(exc)
            return jsonify({"error": msg}), 400

        if store.last_unknown_card and store.last_unknown_card.get("uid") == card_row["card_uid"]:
            store.last_unknown_card = None

        db.log_transaction(
            event_type="CARD_ASSIGNED",
            worker_id=worker["id"],
            worker_name=worker["name"],
            employee_code=worker["employee_code"],
            card_uid=card_row["card_uid"],
            authorized=True,
            source="ADMIN",
            details=f"RFID card {card_row['card_uid']} assigned to {worker['name']} ({status})",
        )
        store.publish("refresh", {"reason": "card-assigned"})
        return jsonify({"card": card_row, "assignments": db.get_card_assignments()})

    @app.put("/api/cards/<int:card_id>")
    def update_card_api(card_id: int) -> Any:
        body = request.get_json(silent=True) or {}
        if not db.update_card(card_id, body):
            return jsonify({"error": "RFID card assignment not found"}), 404
        store.publish("refresh", {"reason": "card-updated"})
        return jsonify({"assignments": db.get_card_assignments()})

    @app.delete("/api/cards/<int:card_id>")
    def delete_card_api(card_id: int) -> Any:
        if not db.delete_card(card_id):
            return jsonify({"error": "RFID card not found"}), 404
        store.publish("refresh", {"reason": "card-unassigned"})
        return jsonify({"ok": True, "assignments": db.get_card_assignments()})

    # --- Transactions & CSV Export ---
    @app.get("/api/transactions")
    def get_transactions_api() -> Any:
        items = db.get_transactions(
            search=request.args.get("search", ""),
            event_type=request.args.get("event_type", ""),
            worker_id=request.args.get("worker_id", ""),
            limit=int(request.args.get("limit", 200)),
        )
        return jsonify({"transactions": items})

    @app.get("/api/transactions/export.csv")
    def export_transactions_csv() -> Response:
        items = db.get_transactions(
            search=request.args.get("search", ""),
            event_type=request.args.get("event_type", ""),
            limit=1000,
        )
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "ID",
                "Timestamp",
                "Event Type",
                "Slot",
                "GPIO",
                "Tool Name",
                "Tool Code",
                "Worker Name",
                "Employee Code",
                "RFID Card UID",
                "Authorized",
                "Source",
                "Details",
            ]
        )
        for t in items:
            writer.writerow(
                [
                    t["id"],
                    t["created_at"],
                    t["event_type"],
                    t["slot_number"] or "",
                    t["gpio_pin"] or "",
                    t["tool_name"],
                    t["tool_code"],
                    t["worker_name"],
                    t["employee_code"],
                    t["card_uid"],
                    "Yes" if t["authorized"] else "No",
                    t["source"],
                    t["details"],
                ]
            )
        return Response(
            buf.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="tooltrack-transactions.csv"',
                "Cache-Control": "no-store",
            },
        )

    # --- Simulator & Session Actions ---
    @app.post("/api/simulate/rfid")
    def simulate_rfid() -> Any:
        body = request.get_json(silent=True) or {}
        res = store.process_rfid_scan(body.get("uid", ""), source="SIMULATOR", dedup_window_sec=0.0)
        return jsonify(res)

    @app.post("/api/simulate/movement")
    def simulate_movement() -> Any:
        body = request.get_json(silent=True) or {}
        try:
            slot_num = int(body.get("slot_number", 0))
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid slot_number"}), 400
        existing = db.get_slot(slot_num)
        if not existing:
            return jsonify({"error": "Invalid slot_number (1-10)"}), 400
        next_present = bool(body["present"]) if "present" in body else (existing["present"] == 0)
        res = store.process_sensor_samples(
            [
                {
                    "slot_number": slot_num,
                    "gpio_pin": existing["gpio_pin"],
                    "raw_state": 0 if next_present else 1,
                    "present": next_present,
                }
            ],
            {},
            source="SIMULATOR",
        )
        return jsonify(res)

    @app.post("/api/session/end")
    def end_session_api() -> Any:
        ended = store.end_active_session(source="ADMIN", details="Ended manually from dashboard")
        if serial_mgr.get_status()["connected"]:
            serial_mgr.send_line("END_SESSION")
        return jsonify({"ok": True, "ended": ended})

    return app


def main() -> None:
    cfg = AppConfig.load()
    app = create_app(cfg)
    ext = app.extensions["tooltrack"]
    wifi_mgr: WifiManager = ext["wifi"]
    serial_mgr: SerialManager = ext["serial"]

    server = make_server(cfg.host, cfg.port, app, threaded=True)
    actual_port = server.server_port
    cfg.port = actual_port
    disc_port = wifi_mgr.start_discovery(actual_port)

    lan_ips = get_lan_ipv4_addresses()
    ports = serial_mgr.list_ports()
    esp_ports = [p["port"] for p in ports if p["is_esp32_likely"]]

    print("")
    print("============================================================")
    print("   ToolTrack Sentinel - ESP32 Live Monitoring Dashboard")
    print("============================================================")
    print(f"Local Dashboard:   http://localhost:{actual_port}")
    for ip in lan_ips:
        print(f"LAN / Mobile URL:  http://{ip}:{actual_port}")
    print(f"Default COM Baud:  {cfg.default_baud_rate}")
    print(f"Detected COMs:     {', '.join(p['port'] for p in ports) if ports else 'None detected'}")
    if esp_ports:
        print(f"Likely ESP32 COM:  {', '.join(esp_ports)}")
    if disc_port:
        print(f"Wi-Fi Discovery:   UDP Port {disc_port} (active)")
    print("============================================================")
    print("Press Ctrl+C to stop.")
    print("")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down ToolTrack Sentinel...")
    finally:
        server.shutdown()
        ext["shutdown"]()


if __name__ == "__main__":
    main()
