# ToolTrack Sentinel — Smart RFID Tool Cabinet Live Monitoring System

**ToolTrack Sentinel** transforms the ESP32 RFID Smart Tool Tracking cabinet firmware ([tool_tracking.ino](tool_tracking.ino)) into a dual-transport (**USB Serial COM + Wi-Fi**) real-time monitoring platform with a responsive Python dashboard served on `0.0.0.0:8000`.

---

## 1. Architecture Overview

```text
+---------------------------------------------------------------+
| ESP32 DevKit (10 Reed Sensors + MFRC522 RFID + 20x4 I2C LCD)  |
|   - Samples 10 GPIO reed switches @ 10ms + 75ms debounce      |
|   - Polls MFRC522 RFID tags & controls cabinet lock relay     |
+--------------------+------------------------+-----------------+
                     |                        |
        USB Cable (115200 baud)      Wi-Fi (UDP 4210 + HTTP)
        JSONL + Debug Text           /api/device/sensors & rfid
                     |                        |
                     v                        v
+---------------------------------------------------------------+
| Python Backend (app.py on 0.0.0.0:8000)                       |
|   - tooltrack/serial_manager.py  (Single-owner COM worker)    |
|   - tooltrack/wifi_manager.py    (UDP discovery & Wi-Fi API)  |
|   - tooltrack/telemetry.py       (Strict JSONL validator)     |
|   - tooltrack/state_store.py     (Thread-safe history + SSE)  |
|   - tooltrack/db.py              (SQLite slots/workers/cards) |
+--------------------------------+------------------------------+
                                 |
                    HTTP + Server-Sent Events (SSE)
                                 |
                                 v
+---------------------------------------------------------------+
| Responsive Web Dashboard (Desktop, Tablet, Mobile Browsers)   |
|   - USB COM Auto/Manual Selection & Auto-Reconnect            |
|   - Availability & Heap/RSSI Time-Series Trends               |
|   - 10-Slot Status, Tool Inventory, Workers, RFID & History   |
+---------------------------------------------------------------+
```

---

## 2. Firmware Modifications Summary ([tool_tracking.ino](tool_tracking.ino))

All original pin mappings (`RFID_SS_PIN=5`, `RFID_RST_PIN=27`, `RELAY_PIN=4`, `REED_PINS`), `ACCESS_WINDOW_MS=120000`, `REED_DEBOUNCE_MS=75`, LCD output, FreeRTOS tasks, Wi-Fi UDP discovery, and `/device/*` HTTP endpoints are preserved. Only minimal non-blocking telemetry changes were added:

1. **Non-blocking JSONL Telemetry (`emitTelemetryJsonl`, `serialWriteJsonl`)**: Emits newline-delimited JSON (`{"schema":"tooltrack.v1","type":"telemetry",...}`) every `1000 ms`, guarded with `Serial.availableForWrite() >= 64` so USB output never blocks sensor tasks or `loop()`.
2. **Immediate JSONL Event Emission**: Emits `movement` (`TOOL_REMOVED`/`TOOL_RETURNED`), `rfid_scan`, and `session` (`SESSION_STARTED`/`SESSION_ENDED`) JSONL records while keeping existing human-readable Serial diagnostics cleanly separated.
3. **Core-1 Cached RFID Health (`lastRfidOk`, `lastRfidVersion`)**: Prevents Core-0 tasks from touching the SPI bus concurrently with Core-1 MFRC522 polling.
4. **Non-blocking USB Serial Command Reader (`serviceSerialCommands`)**: Supports `END_SESSION`, `SET_API <url>`, `CLEAR_API`, `SLOT_NAME <slot> <name>`, and offline-Wi-Fi `USB_AUTH`/`USB_DENY` fallback so RFID cabinet unlocking works over USB even without Wi-Fi.

---

## 3. Hardware & Software Requirements

### Hardware
- **ESP32 DevKit V1** (30-pin board)
- **MFRC522 RFID Reader** (SPI: SS `GPIO 5`, RST `GPIO 27`)
- **20x4 I2C Character LCD** (default address `0x27`, SDA `GPIO 21`, SCL `GPIO 22`)
- **10 Reed Switches** on GPIOs `13, 14, 16, 17, 26, 25, 32, 33, 34, 35` *(Note: GPIOs `34–39` require external `10kΩ` pull-up resistors to `3.3V`)*
- **Relay Lock (`GPIO 4`)**, **Green LED (`GPIO 12`)**, **Red LED (`GPIO 15`)**, **Buzzer (`GPIO 2`)**
- **USB Data Cable** (CP2102 or CH340/CH9102 USB-UART)

### Software
- **Python 3.10+** (tested on Python 3.12)
- **Arduino IDE 2.x** (or Arduino CLI) with **esp32** board package by Espressif Systems
- Arduino Libraries:
  - `MFRC522` (by GithubCommunity)
  - `LiquidCrystal_I2C` (by Frank de Brabander)

---

## 4. Windows Driver & Device Manager Setup

1. **Install USB-UART Driver** *(only needed if your board does not appear under Ports)*:
   - **CP2102 / CP210x**: Install Silicon Labs CP210x Universal Windows Driver.
   - **CH340 / CH9102**: Install WCH CH341SER Windows Driver.
2. **Identify the COM Port in Windows Device Manager**:
   - Press `Win + X` → **Device Manager** → expand **Ports (COM & LPT)**.
   - Look for `Silicon Labs CP210x USB to UART Bridge (COMx)` or `USB-SERIAL CH340 (COMx)`.
   - **Important:** Close the Arduino Serial Monitor before clicking **Connect USB** in the dashboard—only one application can own a COM port at a time.

---

## 5. Firmware Upload Instructions

1. Open `tool_tracking.ino` in Arduino IDE.
2. Select **Tools → Board → ESP32 Arduino → ESP32 Dev Module**.
3. Before flashing, replace `YOUR_WIFI_SSID`, `YOUR_WIFI_PASSWORD`, and `REPLACE_WITH_A_LONG_RANDOM_DEVICE_KEY` in `tool_tracking.ino` with your own local values. Use a long, unique device key; never commit real credentials. Set the same key in the Python server using `TOOLTRACK_DEVICE_KEY`.
4. Select your ESP32's **Port (`COMx`)** and click **Upload** (`115200` baud monitor).
5. Close Arduino Serial Monitor once upload completes.

---

## 6. Python Installation, Configuration & Startup (Windows)

### Step 1: Create Virtual Environment & Install Dependencies
```powershell
cd "Tool Tracking"
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### Step 2: Optional Configuration
Copy `config.example.json` to `config.json` if you wish to customize port, baud rate, or stale thresholds.
Set your device API key without storing it in `config.json` by using an environment variable. It must match the key configured in your local firmware copy:
```powershell
$env:TOOLTRACK_DEVICE_KEY = "<your-device-key>"
```

### Step 3: Start the Monitoring Server
```powershell
.\.venv\Scripts\python.exe app.py
```
*(Or double-click `start_dashboard.bat`.)*

On startup, `app.py` prints the local and LAN URLs:
- **Laptop / Localhost:** `http://localhost:8000`
- **Mobile / Tablet (same Wi-Fi):** `http://<printed-lan-ip>:8000`

### Step 4: Connect ESP32 Telemetry
- **Via USB Cable (COM):** Open `http://localhost:8000`, keep `Auto-detect ESP32 COM Port` (or pick `COMx`) and `115200 baud`, then click **Connect USB**.
- **Via Wi-Fi:** Ensure the ESP32 and PC are on the same network; UDP discovery (`4210`) connects automatically, or check **Send Wi-Fi server URL over USB on connect** when connecting USB.

---

## 7. Windows Firewall Configuration

To view the dashboard from a phone/tablet on LAN or receive ESP32 Wi-Fi telemetry:
1. Open **Windows Defender Firewall → Allow an app or feature through Windows Defender Firewall**.
2. Allow Python (`python.exe` inside `.venv`) on **Private** networks, or open inbound **TCP Port `8000`** and **UDP Port `4210`** for your private LAN.

---

## 8. Running Automated Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
Tests validate JSONL parsing, corrupted/incomplete/NaN packets, COM VID/PID detection, occupied-port handling, USB unplug/auto-reconnect, communication timeouts, multi-client SSE streaming, UDP discovery, bounded history, stale-data warnings, and all REST APIs using mock serial devices.

---

## 9. Troubleshooting

| Symptom | Likely Cause & Fix |
|---|---|
| `COMx is already open in Arduino Serial Monitor` | Close Arduino IDE's Serial Monitor or any other terminal app holding the port, then click **Connect USB**. |
| `No COM ports detected` | Use a data-capable USB cable (not charge-only) and install CP2102 or CH340 drivers. |
| `Communication Timeout / No data received` | Confirm baud rate is `115200` and ESP32 is powered and not stuck in bootloader mode. |
| `Outdated / Stale Data` indicator | USB cable unplugged or Wi-Fi disconnected; reconnect COM or check ESP32 power. |
| Mobile browser cannot open LAN URL | Confirm phone and PC are on the same Wi-Fi and Windows Firewall allows TCP port `8000`. |
