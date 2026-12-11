"""End-to-end tests for Flask endpoints, Wi-Fi UDP discovery, history bounds, and multi-client SSE."""

import json
import socket
import threading
import time
import urllib.request

from werkzeug.serving import make_server

from app import create_app
from tooltrack.config import AppConfig


def _make_test_app(tmp_path, **overrides):
    cfg = AppConfig.load(
        overrides={
            "db_path": str(tmp_path / "app.db"),
            "uploads_dir": str(tmp_path / "uploads"),
            "discovery_port": 0,
            "enable_discovery": overrides.pop("enable_discovery", False),
            "history_limit": overrides.pop("history_limit", 25),
            "stale_timeout_sec": overrides.pop("stale_timeout_sec", 0.2),
            **overrides,
        }
    )
    return create_app(cfg, port_lister=lambda: []), cfg


def test_workers_rfid_cards_tools_and_wifi_endpoints(tmp_path):
    app, cfg = _make_test_app(tmp_path)
    ext = app.extensions["tooltrack"]
    client = app.test_client()
    headers = {"X-Device-Key": cfg.device_api_key}

    try:
        # HTML shell served cleanly
        assert client.get("/").status_code == 200

        # Unauthorized device key rejected
        assert client.get("/api/device/slot-pins").status_code == 401

        # Device slot-pins match original 10 slots
        pins = client.get("/api/device/slot-pins", headers=headers).get_json()
        assert len(pins["slots"]) == 10
        assert pins["slots"][0]["tool_name"] == "Tube Cutter"
        assert pins["slots"][4]["tool_name"] == "Unassigned tool"

        # Pre-assigned cards C5CCC7D6, 0E19F0066, 28B8B8E7 all authorized
        for uid in ("C5CCC7D6", "0E19F0066", "28B8B8E7"):
            r = client.post("/api/device/rfid", headers=headers, json={"uid": uid})
            assert r.status_code == 200
            assert r.get_json()["allowed"] is True

        # Wi-Fi sensor snapshot updates slot & attributes movement to active worker (Rohan Patel)
        sres = client.post(
            "/api/device/sensors",
            headers=headers,
            json={"samples": [{"slot_number": 1, "gpio_pin": 13, "raw_state": 1, "present": False}]},
        )
        assert sres.status_code == 200
        assert sres.get_json()["movements_recorded"] == 1

        dash = client.get("/api/dashboard").get_json()
        assert "Rohan Patel" in dash["slots"][0]["last_handled_by"]
        assert "device_api_key" not in json.dumps(dash)

        # Create new worker with card & test GPIO conflict on tool update
        w_res = client.post(
            "/api/workers",
            json={"name": "Kiran Deshmukh", "department": "Toolroom", "card_uid": "ABCD1234"},
        )
        assert w_res.status_code == 201
        assert client.post("/api/simulate/rfid", json={"uid": "ABCD1234"}).get_json()["allowed"] is True

        assert (
            client.put("/api/tools/5", json={"tool_name": "Allen Key", "gpio_pin": 13}).status_code == 409
        )
        assert (
            client.put("/api/tools/5", json={"tool_name": "Allen Key", "tool_code": "005", "gpio_pin": 35}).status_code
            == 200
        )

        # CSV export contains assigned card
        csv_res = client.get("/api/transactions/export.csv")
        assert csv_res.status_code == 200
        assert "ABCD1234" in csv_res.get_data(as_text=True)
    finally:
        ext["shutdown"]()


def test_bounded_history_and_stale_detection(tmp_path):
    app, _ = _make_test_app(tmp_path, history_limit=20, stale_timeout_sec=0.15)
    ext = app.extensions["tooltrack"]
    store = ext["store"]
    client = app.test_client()

    try:
        for idx in range(35):
            store.process_sensor_samples(
                [{"slot_number": 1, "gpio_pin": 13, "raw_state": idx % 2, "present": (idx % 2 == 0)}],
                {"free_heap": 240000 - idx * 100},
                source="USB_SERIAL",
            )
            store._recent_history_at = 0.0  # force recording every sample in test

        # Bounded deque must not exceed configured limit
        assert len(store.history) <= 20

        # Wait past stale threshold and confirm dashboard flags stale=True
        time.sleep(0.22)
        dash = client.get("/api/dashboard").get_json()
        assert dash["telemetry"]["stale"] is True
    finally:
        ext["shutdown"]()


def test_wifi_udp_discovery_and_multiple_sse_clients(tmp_path):
    app, _ = _make_test_app(tmp_path, enable_discovery=True)
    ext = app.extensions["tooltrack"]
    wifi_mgr = ext["wifi"]
    client = app.test_client()

    httpd = make_server("127.0.0.1", 0, app, threaded=True)
    http_port = httpd.server_port
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    udp_port = wifi_mgr.start_discovery(http_port)

    try:
        # 1. Verify UDP discovery responds with actual HTTP port
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(1.5)
        try:
            sock.sendto(b"TOOLTRACK_DISCOVER_V1", ("127.0.0.1", udp_port))
            reply, _ = sock.recvfrom(128)
            assert reply.decode("utf-8") == f"TOOLTRACK_SERVER_V1:{http_port}"
        finally:
            sock.close()

        # 2. Verify two concurrent browser SSE clients both receive live updates
        received = [[], []]
        stop_flags = [threading.Event(), threading.Event()]

        def read_sse(idx: int):
            with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/api/events", timeout=4) as resp:
                while not stop_flags[idx].is_set():
                    line = resp.readline().decode("utf-8", errors="replace")
                    if not line:
                        break
                    if line.startswith("event: "):
                        received[idx].append(line.strip())
                        if "event: refresh" in received[idx]:
                            break

        t0 = threading.Thread(target=read_sse, args=(0,), daemon=True)
        t1 = threading.Thread(target=read_sse, args=(1,), daemon=True)
        t0.start()
        t1.start()

        # Wait briefly until both SSE clients receive initial connected event
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (received[0] and received[1]):
            time.sleep(0.03)

        # Trigger live movement update
        res = client.post("/api/simulate/movement", json={"slot_number": 2, "present": False})
        assert res.status_code == 200

        t0.join(timeout=2.0)
        t1.join(timeout=2.0)
        stop_flags[0].set()
        stop_flags[1].set()

        assert "event: connected" in received[0]
        assert "event: refresh" in received[0]
        assert "event: connected" in received[1]
        assert "event: refresh" in received[1]
    finally:
        httpd.shutdown()
        ext["shutdown"]()
