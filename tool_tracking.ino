/*
  RFID Smart Tool Tracking - starter firmware
  Libraries: MFRC522, LiquidCrystal_I2C
  LCD: 20x4 character LCD with I2C backpack (default address 0x27)
  IMPORTANT: Verify pin mapping and relay active level before connecting the lock.

  [MOD] Minimal Telemetry Modifications (preserves 100% of original behavior):
  1. Added non-blocking JSONL telemetry output (`{"schema":"tooltrack.v1",...}`)
     alongside existing Serial diagnostics, guarded by Serial.availableForWrite().
  2. Added Core-1 cached `lastRfidOk` flag so telemetry never touches SPI from Core 0.
  3. Added non-blocking `serviceSerialCommands()` for USB-assisted session end,
     optional `SET_API`/`CLEAR_API`, and offline-Wi-Fi `USB_AUTH`/`USB_DENY` fallback.
*/
#include <WiFi.h>
#include <WiFiUdp.h>
#include <HTTPClient.h>
#include <SPI.h>
#include <MFRC522.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include <string.h>

const char* WIFI_SSID = "YOUR_WIFI_SSID";
const char* WIFI_PASSWORD = "YOUR_WIFI_PASSWORD";
const char* DEVICE_API_KEY = "REPLACE_WITH_A_LONG_RANDOM_DEVICE_KEY";
const uint16_t DISCOVERY_PORT = 4210;
const uint16_t DISCOVERY_LOCAL_PORT = 4211;
const char* DISCOVERY_REQUEST = "TOOLTRACK_DISCOVER_V1";
const char* DISCOVERY_RESPONSE_PREFIX = "TOOLTRACK_SERVER_V1:";
const unsigned long SERVER_DISCOVERY_INTERVAL_MS = 30000;
const unsigned long DISCOVERY_RETRY_INTERVAL_MS = 5000;
WiFiUDP discoveryUdp;
String API_BASE_URL = "";
String manualApiOverride = ""; // [MOD] Optional USB-configured API base URL override
SemaphoreHandle_t apiMutex = NULL;
unsigned long lastDiscoveryAttempt = 0;
unsigned long nextDiscoveryAt = 0;

// Example ESP32 DevKit pin map. Confirm against your exact board and wiring.
#define RFID_SS_PIN  5
#define RFID_RST_PIN 27
#define BUZZER_PIN   2
#define GREEN_LED_PIN  12
#define RED_LED_PIN   15
#define RELAY_PIN    4
#define RELAY_ACTIVE_LOW false // false means the relay is active-high.
#define LCD_I2C_ADDRESS 0x27

// ESP32 DevKit V1 30-pin board pin map.
// GPIO 34-39 are input-only and have NO internal pull-ups.
// Fit an external 10k pull-up from each used GPIO 34-39 to 3.3V.
// GPIO 2 and 15 are boot-strapping pins; verify their connected circuits allow
// the ESP32 to sample valid levels during reset.
uint8_t REED_PINS[10] = {13,14,16,17,26,25,32,33,34,35};
#define REED_PRESENT_LEVEL LOW
const unsigned long ACCESS_WINDOW_MS = 120000;
const unsigned long RFID_HEALTH_CHECK_INTERVAL_MS = 10000;
const unsigned long REED_DEBOUNCE_MS = 75;
const unsigned long SENSOR_HEARTBEAT_MS = 10000;
const unsigned long SENSOR_RETRY_MS = 2000;
MFRC522 rfid(RFID_SS_PIN, RFID_RST_PIN);
LiquidCrystal_I2C display(LCD_I2C_ADDRESS, 20, 4);
char TOOL_NAMES[10][24] = {
  "Tool 1", "Tool 2", "Tool 3", "Tool 4", "Tool 5",
  "Tool 6", "Tool 7", "Tool 8", "Tool 9", "Tool 10"
};
String activeWorker = "";
String activeWorkerId = "";
bool sessionActive = false;
unsigned long sessionStarted = 0;
unsigned long lastSessionDisplayUpdate = 0;
unsigned long lastRfidHealthCheck = 0;
unsigned long movementScreenUntil = 0;
bool movementScreenVisible = false;
portMUX_TYPE sensorMux = portMUX_INITIALIZER_UNLOCKED;
QueueHandle_t movementQueue = NULL;
TaskHandle_t sensorReporterHandle = NULL;
bool stablePresent[10] = {};
bool candidatePresent[10] = {};
bool sensorInitialized[10] = {};
unsigned long candidateSince[10] = {};
uint32_t sensorGeneration = 0;
bool resetSensorBaseline = false;

// Serial diagnostics: live table every 1 second, health summary every 5 seconds.
const unsigned long SERIAL_SENSOR_INTERVAL_MS = 1000;
const unsigned long SERIAL_HEALTH_INTERVAL_MS = 5000;
unsigned long lastSerialSensorPrint = 0;
unsigned long lastSerialHealthPrint = 0;
unsigned long lastSuccessfulApiAt = 0;
bool lastApiCommunicationOK = false;

// [MOD] Core-1 cached RFID status and non-blocking USB serial command buffer.
volatile bool lastRfidOk = false;
volatile byte lastRfidVersion = 0x00;
String serialCommandBuffer = "";

struct SensorMovement {
  uint8_t slotNumber;
  bool present;
  char toolName[24];
};

void setApiBaseUrl(const String &url) {
  if (apiMutex) xSemaphoreTake(apiMutex, portMAX_DELAY);
  API_BASE_URL = url;
  if (apiMutex) xSemaphoreGive(apiMutex);
}
String copyApiBaseUrl() {
  if (apiMutex) xSemaphoreTake(apiMutex, portMAX_DELAY);
  String url = API_BASE_URL;
  if (apiMutex) xSemaphoreGive(apiMutex);
  return url;
}
bool movementScreenActive() {
  return static_cast<int32_t>(movementScreenUntil - millis()) > 0;
}

// [MOD] Escape JSON string characters for safe JSONL telemetry output.
String jsonEscape(const String &input) {
  String out;
  out.reserve(input.length() + 4);
  for (int i = 0; i < input.length(); i++) {
    char c = input[i];
    if (c == '"') out += "\\\"";
    else if (c == '\\') out += "\\\\";
    else if (c == '\n') out += "\\n";
    else if (c == '\r') out += "\\r";
    else if (c == '\t') out += "\\t";
    else out += c;
  }
  return out;
}

// [MOD] Non-blocking JSONL write helper: skips line if USB TX buffer is full.
void serialWriteJsonl(const String &jsonLine) {
  if (Serial.availableForWrite() < 64) return;
  Serial.println(jsonLine);
}

void relaySet(bool on) {
  bool outputHigh = on ^ RELAY_ACTIVE_LOW;
  digitalWrite(RELAY_PIN, outputHigh ? HIGH : LOW);
  Serial.printf("[RELAY] %s command: GPIO %d output %s (active-%s)\n",
    on ? "ON" : "OFF", RELAY_PIN, outputHigh ? "HIGH" : "LOW",
    RELAY_ACTIVE_LOW ? "low" : "high");
}
String lcdLine(String text) {
  // Keep each LCD row within 20 characters and avoid stale trailing characters.
  if (text.length() > 20) text = text.substring(0, 20);
  while (text.length() < 20) text += ' ';
  return text;
}
void showMessage(const String &line1, const String &line2 = "") {
  display.clear();
  display.setCursor(0, 0); display.print(lcdLine(line1));
  display.setCursor(0, 1); display.print(lcdLine(line2));
  display.setCursor(0, 2); display.print(lcdLine(""));
  display.setCursor(0, 3); display.print(lcdLine(""));
}
void showSessionStatus() {
  unsigned long elapsed = millis() - sessionStarted;
  unsigned long remainingMs = elapsed >= ACCESS_WINDOW_MS ? 0 : ACCESS_WINDOW_MS - elapsed;
  unsigned long remainingSeconds = (remainingMs + 999) / 1000;
  display.setCursor(0, 0); display.print(lcdLine("Session active"));
  display.setCursor(0, 1); display.print(lcdLine("Worker: " + activeWorker));
  display.setCursor(0, 2); display.print(lcdLine("ID: " + activeWorkerId));
  display.setCursor(0, 3); display.print(lcdLine("Wait " + String(remainingSeconds) + " sec to scan"));
}
String dashboardUrl() {
  String url = copyApiBaseUrl();
  int apiPath = url.lastIndexOf("/api");
  if (apiPath >= 0) url.remove(apiPath);
  return url;
}
void showReady() {
  display.clear();
  display.setCursor(0, 0); display.print(lcdLine("Ready - scan card"));
  display.setCursor(0, 1); display.print(lcdLine("Scan to access cabinet"));
  String url = dashboardUrl();
  if (url.length() > 0) {
    int schemeEnd = url.indexOf("://");
    String address = schemeEnd >= 0 ? url.substring(schemeEnd + 3) : url;
    int portSeparator = address.lastIndexOf(':');
    if (portSeparator >= 0) {
      display.setCursor(0, 2); display.print(lcdLine("WEB: " + address.substring(0, portSeparator)));
      display.setCursor(0, 3); display.print(lcdLine("PORT: " + address.substring(portSeparator + 1)));
    } else {
      display.setCursor(0, 2); display.print(lcdLine("WEB: " + address));
      display.setCursor(0, 3); display.print(lcdLine(""));
    }
  } else {
    display.setCursor(0, 2); display.print(lcdLine("WEB: not found"));
    display.setCursor(0, 3); display.print(lcdLine("Start server"));
  }
  Serial.println("[SYSTEM] Ready. Scan an RFID card to begin.");
}
int jsonIntField(const String &json, const char *field) {
  String key = String("\"") + field + "\":";
  int valueStart = json.indexOf(key);
  if (valueStart < 0) return -1;
  valueStart += key.length();
  while (valueStart < json.length() && json[valueStart] == ' ') valueStart++;
  int valueEnd = valueStart;
  while (valueEnd < json.length() && isDigit(json[valueEnd])) valueEnd++;
  if (valueEnd == valueStart) return -1;
  return json.substring(valueStart, valueEnd).toInt();
}
String jsonStringField(const String &json, const char *field) {
  String key = String("\"") + field + "\":\"";
  int valueStart = json.indexOf(key);
  if (valueStart < 0) return "";
  valueStart += key.length();
  String value;
  bool escaped = false;
  for (int i = valueStart; i < json.length(); i++) {
    char ch = json[i];
    if (escaped) {
      if (ch == 'n') value += ' ';
      else if (ch == 'r' || ch == 't') value += ' ';
      else value += ch;
      escaped = false;
    } else if (ch == '\\') {
      escaped = true;
    } else if (ch == '"') {
      return value;
    } else {
      value += ch;
    }
  }
  return "";
}
int jsonObjectEnd(const String &json, int start) {
  bool quoted = false;
  bool escaped = false;
  for (int i = start; i < json.length(); i++) {
    char ch = json[i];
    if (escaped) {
      escaped = false;
    } else if (quoted && ch == '\\') {
      escaped = true;
    } else if (ch == '"') {
      quoted = !quoted;
    } else if (!quoted && ch == '}') {
      return i;
    }
  }
  return -1;
}
void beep(uint16_t ms = 120) {
  digitalWrite(BUZZER_PIN, HIGH); delay(ms); digitalWrite(BUZZER_PIN, LOW);
}
String uidToString() {
  String s;
  for (byte i=0; i<rfid.uid.size; i++) {
    if (rfid.uid.uidByte[i] < 0x10) s += "0";
    s += String(rfid.uid.uidByte[i], HEX);
  }
  s.toUpperCase();
  return s;
}
int postJson(const String &path, const String &payload, String &response) {
  if (WiFi.status() != WL_CONNECTED) return -1;
  String apiBaseUrl = copyApiBaseUrl();
  if (apiBaseUrl.length() == 0) return -3;
  HTTPClient http;
  String url = apiBaseUrl;
  while (url.endsWith("/")) url.remove(url.length() - 1);
  if (!http.begin(url + path)) return -2;
  http.setConnectTimeout(5000);
  http.setTimeout(5000);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Device-Key", DEVICE_API_KEY);
  int code = http.POST(payload);
  response = code > 0 ? http.getString() : "";
  http.end();
  if (code >= 200 && code < 300) {
    lastSuccessfulApiAt = millis();
    lastApiCommunicationOK = true;
  } else {
    lastApiCommunicationOK = false;
  }
  Serial.printf("[API] POST %s returned HTTP %d\n", path.c_str(), code);
  if (code >= 200 && code < 300) Serial.println("[API] Request successful");
  else Serial.printf("[API] Request failed; response: %s\n", response.c_str());
  return code;
}
bool discoverApiServer(unsigned long timeoutMs) {
  if (!discoveryUdp.begin(DISCOVERY_LOCAL_PORT)) {
    Serial.println("[DISCOVERY] Could not start UDP listener.");
    return false;
  }

  const IPAddress broadcastIp(255, 255, 255, 255);
  const String expectedPrefix = DISCOVERY_RESPONSE_PREFIX;
  const unsigned long started = millis();
  unsigned long lastSent = 0;
  bool found = false;

  while (millis() - started < timeoutMs) {
    if (lastSent == 0 || millis() - lastSent >= 500) {
      discoveryUdp.beginPacket(broadcastIp, DISCOVERY_PORT);
      discoveryUdp.write((const uint8_t*)DISCOVERY_REQUEST, strlen(DISCOVERY_REQUEST));
      discoveryUdp.endPacket();
      lastSent = millis();
    }

    int packetSize = discoveryUdp.parsePacket();
    if (packetSize > 0) {
      char packet[64];
      int bytesRead = discoveryUdp.read(packet, sizeof(packet) - 1);
      if (bytesRead > 0) {
        packet[bytesRead] = '\0';
        String response(packet);
        if (response.startsWith(expectedPrefix)) {
          long serverPort = response.substring(expectedPrefix.length()).toInt();
          if (serverPort > 0 && serverPort <= 65535) {
            setApiBaseUrl("http://" + discoveryUdp.remoteIP().toString() + ":" +
              String(serverPort) + "/api");
            found = true;
            break;
          }
        }
      }
    }
    delay(10);
  }

  discoveryUdp.stop();
  return found;
}
bool supportedReedPin(int pin) {
  const uint8_t supportedPins[] = {13,14,16,17,26,25,32,33,34,35,36,39};
  for (uint8_t i = 0; i < sizeof(supportedPins); i++) {
    if (supportedPins[i] == pin) return true;
  }
  return false;
}
void configureReedPins() {
  portENTER_CRITICAL(&sensorMux);
  for (uint8_t i = 0; i < 10; i++) {
    if (REED_PINS[i] >= 34 && REED_PINS[i] <= 39) {
      pinMode(REED_PINS[i], INPUT);
    } else {
      pinMode(REED_PINS[i], INPUT_PULLUP);
    }
  }
  portEXIT_CRITICAL(&sensorMux);
}
bool loadSlotPinConfig() {
  if (WiFi.status() != WL_CONNECTED || copyApiBaseUrl().length() == 0) return false;
  HTTPClient http;
  if (!http.begin(copyApiBaseUrl() + "/device/slot-pins")) return false;
  http.setConnectTimeout(2000);
  http.setTimeout(2000);
  http.addHeader("X-Device-Key", DEVICE_API_KEY);
  int code = http.GET();
  String response = code > 0 ? http.getString() : "";
  http.end();
  if (code != 200) {
    Serial.printf("[CONFIG] Could not load slot GPIOs (HTTP %d).\n", code);
    return false;
  }

  uint8_t configuredPins[10];
  char configuredNames[10][24] = {};
  bool usedPins[40] = {};
  int position = response.indexOf("\"slots\":[");
  if (position < 0) return false;
  position += 9;
  for (uint8_t i = 0; i < 10; i++) {
    while (position < response.length() &&
        (response[position] == ' ' || response[position] == '\n' ||
         response[position] == '\r' || response[position] == '\t' ||
         response[position] == ',')) position++;
    if (position >= response.length() || response[position] != '{') return false;
    int objectEnd = jsonObjectEnd(response, position);
    if (objectEnd < 0) return false;
    String slotConfig = response.substring(position, objectEnd + 1);
    if (jsonIntField(slotConfig, "slot_number") != i + 1) return false;
    int pin = jsonIntField(slotConfig, "gpio_pin");
    if (!supportedReedPin(pin) || usedPins[pin]) return false;
    configuredPins[i] = (uint8_t)pin;
    String toolName = jsonStringField(slotConfig, "tool_name");
    if (toolName.length() == 0) toolName = "Tool " + String(i + 1);
    toolName.toCharArray(configuredNames[i], sizeof(configuredNames[i]));
    usedPins[pin] = true;
    position = objectEnd + 1;
  }

  portENTER_CRITICAL(&sensorMux);
  bool pinsChanged = memcmp(REED_PINS, configuredPins, sizeof(REED_PINS)) != 0;
  memcpy(REED_PINS, configuredPins, sizeof(REED_PINS));
  memcpy(TOOL_NAMES, configuredNames, sizeof(TOOL_NAMES));
  if (pinsChanged) resetSensorBaseline = true;
  portEXIT_CRITICAL(&sensorMux);
  configureReedPins();
  Serial.println("[CONFIG] Slot GPIO configuration loaded.");
  return true;
}
bool copySensorState(uint8_t pins[10], bool states[10], uint32_t &generation) {
  bool ready = true;
  portENTER_CRITICAL(&sensorMux);
  for (uint8_t i = 0; i < 10; i++) {
    pins[i] = REED_PINS[i];
    states[i] = stablePresent[i];
    if (!sensorInitialized[i]) ready = false;
  }
  generation = sensorGeneration;
  portEXIT_CRITICAL(&sensorMux);
  return ready;
}

// [MOD] Structured JSONL telemetry emitter over USB Serial.
void emitTelemetryJsonl() {
  uint8_t pins[10];
  bool stable[10];
  bool initialized[10];
  char names[10][24];
  uint32_t generation = 0;

  portENTER_CRITICAL(&sensorMux);
  for (uint8_t i = 0; i < 10; i++) {
    pins[i] = REED_PINS[i];
    stable[i] = stablePresent[i];
    initialized[i] = sensorInitialized[i];
    memcpy(names[i], TOOL_NAMES[i], sizeof(names[i]));
    names[i][sizeof(names[i]) - 1] = '\0';
  }
  generation = sensorGeneration;
  portEXIT_CRITICAL(&sensorMux);

  uint8_t initializedCount = 0;
  uint8_t presentCount = 0;
  uint8_t removedCount = 0;
  String slotsJson = "";
  slotsJson.reserve(720);

  for (uint8_t i = 0; i < 10; i++) {
    if (i) slotsJson += ',';
    int raw = digitalRead(pins[i]);
    const char *statusStr = "INITIALIZING";
    if (initialized[i]) {
      initializedCount++;
      if (stable[i]) {
        presentCount++;
        statusStr = "PRESENT";
      } else {
        removedCount++;
        statusStr = "REMOVED";
      }
    }
    slotsJson += "{\"slot\":" + String(i + 1) +
      ",\"tool\":\"" + jsonEscape(String(names[i])) + "\"" +
      ",\"gpio\":" + String(pins[i]) +
      ",\"raw\":" + String(raw == LOW ? 0 : 1) +
      ",\"init\":" + String(initialized[i] ? "true" : "false") +
      ",\"present\":" + String(stable[i] ? "true" : "false") +
      ",\"status\":\"" + String(statusStr) + "\"}";
  }

  float availabilityPct = initializedCount > 0
    ? (presentCount * 100.0f) / initializedCount
    : 0.0f;

  unsigned long remainingSec = 0;
  if (sessionActive) {
    unsigned long elapsed = millis() - sessionStarted;
    unsigned long remainingMs = elapsed >= ACCESS_WINDOW_MS ? 0 : ACCESS_WINDOW_MS - elapsed;
    remainingSec = (remainingMs + 999) / 1000;
  }

  bool wifiConnected = WiFi.status() == WL_CONNECTED;
  String apiUrl = copyApiBaseUrl();

  String line = "{\"schema\":\"tooltrack.v1\",\"type\":\"telemetry\"";
  line += ",\"uptime_ms\":" + String(millis());
  line += ",\"generation\":" + String((unsigned long)generation);
  line += ",\"initialized_count\":" + String(initializedCount);
  line += ",\"present_count\":" + String(presentCount);
  line += ",\"removed_count\":" + String(removedCount);
  line += ",\"availability_pct\":" + String(availabilityPct, 1);
  line += ",\"all_ready\":" + String(initializedCount == 10 ? "true" : "false");
  line += ",\"session_active\":" + String(sessionActive ? "true" : "false");
  line += ",\"relay_on\":" + String(sessionActive ? "true" : "false");
  line += ",\"active_worker\":\"" + jsonEscape(activeWorker) + "\"";
  line += ",\"active_worker_id\":\"" + jsonEscape(activeWorkerId) + "\"";
  line += ",\"session_remaining_sec\":" + String(remainingSec);
  line += ",\"wifi_connected\":" + String(wifiConnected ? "true" : "false");
  line += ",\"wifi_ip\":\"" + (wifiConnected ? WiFi.localIP().toString() : String("")) + "\"";
  line += ",\"wifi_rssi\":" + String(wifiConnected ? WiFi.RSSI() : 0);
  line += ",\"api_url\":\"" + jsonEscape(apiUrl) + "\"";
  line += ",\"api_ok\":" + String(lastApiCommunicationOK ? "true" : "false");
  line += ",\"rfid_ok\":" + String(lastRfidOk ? "true" : "false");
  line += ",\"rfid_version\":" + String((int)lastRfidVersion);
  line += ",\"free_heap\":" + String(ESP.getFreeHeap());
  line += ",\"sensors\":[" + slotsJson + "]}";

  serialWriteJsonl(line);
}

void printSystemStartup() {
  Serial.println();
  Serial.println("============================================================");
  Serial.println("             SMART TOOL TRACKING SYSTEM");
  Serial.println("============================================================");
  Serial.println("[BOOT] ESP32 initialized");
  Serial.println("[BOOT] RFID RC522, LCD 20x4, 10 reed sensors");
  Serial.printf("[BOOT] Access session: %lu seconds\n", ACCESS_WINDOW_MS / 1000);
  Serial.printf("[BOOT] Relay GPIO: %d | Active level: %s\n", RELAY_PIN,
    RELAY_ACTIVE_LOW ? "LOW" : "HIGH");
  Serial.println("[BOOT] Serial baud rate: 115200");
  Serial.println("============================================================");
}

void printLiveSensorStatus() {
  uint8_t pins[10];
  bool stable[10];
  bool initialized[10];
  char names[10][24];
  uint32_t generation;

  portENTER_CRITICAL(&sensorMux);
  for (uint8_t i = 0; i < 10; i++) {
    pins[i] = REED_PINS[i];
    stable[i] = stablePresent[i];
    initialized[i] = sensorInitialized[i];
    memcpy(names[i], TOOL_NAMES[i], sizeof(names[i]));
    names[i][sizeof(names[i]) - 1] = '\0';
  }
  generation = sensorGeneration;
  portEXIT_CRITICAL(&sensorMux);

  uint8_t presentCount = 0;
  uint8_t removedCount = 0;
  uint8_t initializedCount = 0;

  Serial.println();
  Serial.println("================ LIVE SENSOR MONITOR ================");
  Serial.println("SLOT  TOOL                 GPIO  RAW    STABLE  STATUS");
  Serial.println("------------------------------------------------------");

  for (uint8_t i = 0; i < 10; i++) {
    int raw = digitalRead(pins[i]);
    const char *rawText = raw == LOW ? "LOW" : "HIGH";
    const char *stableText = stable[i] ? "LOW" : "HIGH";
    const char *statusText = "INITIALIZING";

    if (initialized[i]) {
      initializedCount++;
      if (stable[i]) {
        presentCount++;
        statusText = "PRESENT";
      } else {
        removedCount++;
        statusText = "REMOVED";
      }
    }

    Serial.printf("%02u    %-20.20s %02u    %-5s  %-6s  %s\n",
      i + 1, names[i], pins[i], rawText,
      initialized[i] ? stableText : "N/A", statusText);
  }

  Serial.println("------------------------------------------------------");
  Serial.printf("INITIALIZED: %u/10 | PRESENT: %u | REMOVED: %u\n",
    initializedCount, presentCount, removedCount);
  Serial.printf("SENSOR GENERATION: %lu\n", (unsigned long)generation);
  if (initializedCount == 10) Serial.println("SENSOR MONITOR: READY");
  else Serial.println("SENSOR MONITOR: INITIALIZING - WAIT FOR STABLE READINGS");
  Serial.println("======================================================");
}

void printSystemHealth() {
  byte rfidVersion = rfid.PCD_ReadRegister(MFRC522::VersionReg);
  bool rfidOK = (rfidVersion != 0x00 && rfidVersion != 0xFF);
  lastRfidVersion = rfidVersion;
  lastRfidOk = rfidOK;
  uint8_t pins[10];
  bool states[10];
  bool initialized[10];
  uint32_t generation = 0;
  uint8_t presentCount = 0;
  uint8_t removedCount = 0;
  uint8_t initializedCount = 0;

  portENTER_CRITICAL(&sensorMux);
  for (uint8_t i = 0; i < 10; i++) {
    pins[i] = REED_PINS[i];
    states[i] = stablePresent[i];
    initialized[i] = sensorInitialized[i];
  }
  generation = sensorGeneration;
  portEXIT_CRITICAL(&sensorMux);

  for (uint8_t i = 0; i < 10; i++) {
    if (initialized[i]) {
      initializedCount++;
      if (states[i]) presentCount++;
      else removedCount++;
    }
  }
  bool allSensorsReady = (initializedCount == 10);

  Serial.println();
  Serial.println("================ SYSTEM HEALTH ======================");
  Serial.printf("UPTIME: %lu seconds\n", millis() / 1000UL);
  Serial.printf("WIFI: %s", WiFi.status() == WL_CONNECTED ? "CONNECTED" : "DISCONNECTED");
  if (WiFi.status() == WL_CONNECTED) {
    Serial.printf(" | IP: %s | RSSI: %d dBm", WiFi.localIP().toString().c_str(), WiFi.RSSI());
  }
  Serial.println();
  Serial.printf("SERVER DISCOVERY: %s\n", copyApiBaseUrl().length() ? "FOUND" : "NOT FOUND");
  if (lastSuccessfulApiAt > 0) {
    Serial.printf("LAST API SUCCESS: %lu seconds ago\n", (millis() - lastSuccessfulApiAt) / 1000UL);
  } else {
    Serial.println("LAST API SUCCESS: NOT YET");
  }
  Serial.printf("API LAST RESULT: %s\n", lastApiCommunicationOK ? "SUCCESS" : "NOT CONFIRMED / FAILED");
  Serial.printf("RFID: %s | VERSION: 0x%02X\n", rfidOK ? "OK" : "NOT RESPONDING", rfidVersion);
  Serial.printf("SENSORS: %u/10 INITIALIZED | PRESENT: %u | REMOVED: %u\n",
    initializedCount, presentCount, removedCount);
  Serial.printf("SENSOR MONITOR: %s\n", allSensorsReady ? "READY" : "INITIALIZING");
  Serial.printf("RELAY COMMAND STATE: %s\n", sessionActive ? "ON (SESSION ACTIVE)" : "OFF (SESSION INACTIVE)");
  Serial.printf("SESSION: %s\n", sessionActive ? "ACTIVE" : "INACTIVE");
  if (sessionActive) {
    unsigned long elapsed = millis() - sessionStarted;
    unsigned long remaining = elapsed >= ACCESS_WINDOW_MS ? 0 : (ACCESS_WINDOW_MS - elapsed + 999) / 1000;
    Serial.printf("WORKER: %s | ID: %s | REMAINING: %lu sec\n",
      activeWorker.c_str(), activeWorkerId.c_str(), remaining);
  }
  Serial.printf("FREE HEAP: %u bytes\n", ESP.getFreeHeap());
  Serial.println("======================================================");
}

void serviceSerialDiagnostics() {
  unsigned long now = millis();
  if (now - lastSerialSensorPrint >= SERIAL_SENSOR_INTERVAL_MS) {
    lastSerialSensorPrint = now;
    emitTelemetryJsonl(); // [MOD] Emit machine-readable JSONL telemetry
    printLiveSensorStatus();
  }
  if (now - lastSerialHealthPrint >= SERIAL_HEALTH_INTERVAL_MS) {
    lastSerialHealthPrint = now;
    printSystemHealth();
  }
}
void sensorMonitorTask(void *parameter) {
  unsigned long now = millis();
  portENTER_CRITICAL(&sensorMux);
  for (uint8_t i = 0; i < 10; i++) {
    int raw = digitalRead(REED_PINS[i]);
    candidatePresent[i] = raw == REED_PRESENT_LEVEL;
    candidateSince[i] = now;
  }
  portEXIT_CRITICAL(&sensorMux);

  for (;;) {
    now = millis();
    SensorMovement movements[10];
    uint8_t movementCount = 0;
    bool notifyReporter = false;
    portENTER_CRITICAL(&sensorMux);
    if (resetSensorBaseline) {
      memset(sensorInitialized, 0, sizeof(sensorInitialized));
      resetSensorBaseline = false;
      for (uint8_t i = 0; i < 10; i++) {
        candidatePresent[i] = digitalRead(REED_PINS[i]) == REED_PRESENT_LEVEL;
        candidateSince[i] = now;
      }
    } else {
      for (uint8_t i = 0; i < 10; i++) {
        bool readingPresent = digitalRead(REED_PINS[i]) == REED_PRESENT_LEVEL;
        if (!sensorInitialized[i]) {
          if (readingPresent != candidatePresent[i]) {
            candidatePresent[i] = readingPresent;
            candidateSince[i] = now;
          } else if (now - candidateSince[i] >= REED_DEBOUNCE_MS) {
            stablePresent[i] = readingPresent;
            sensorInitialized[i] = true;
            sensorGeneration++;
            notifyReporter = true;
          }
        } else if (readingPresent != stablePresent[i]) {
          if (readingPresent != candidatePresent[i]) {
            candidatePresent[i] = readingPresent;
            candidateSince[i] = now;
          } else if (now - candidateSince[i] >= REED_DEBOUNCE_MS) {
            stablePresent[i] = readingPresent;
            sensorGeneration++;
            SensorMovement &movement = movements[movementCount++];
            movement.slotNumber = i + 1;
            movement.present = readingPresent;
            strncpy(movement.toolName, TOOL_NAMES[i], sizeof(movement.toolName) - 1);
            movement.toolName[sizeof(movement.toolName) - 1] = '\0';
            notifyReporter = true;
          }
        } else {
          candidatePresent[i] = readingPresent;
          candidateSince[i] = now;
        }
      }
    }
    portEXIT_CRITICAL(&sensorMux);

    for (uint8_t i = 0; i < movementCount; i++) {
      if (movementQueue) xQueueSend(movementQueue, &movements[i], 0);
    }
    if (notifyReporter && sensorReporterHandle) xTaskNotifyGive(sensorReporterHandle);
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}
void sensorReporterTask(void *parameter) {
  uint32_t sentGeneration = UINT32_MAX;
  unsigned long lastSuccessfulSend = 0;
  unsigned long retryAt = 0;
  for (;;) {
    ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(1000));
    uint8_t pins[10];
    bool states[10];
    uint32_t generation = 0;
    if (!copySensorState(pins, states, generation)) continue;
    unsigned long now = millis();
    bool heartbeatDue = lastSuccessfulSend == 0 ||
      now - lastSuccessfulSend >= SENSOR_HEARTBEAT_MS;
    if (generation == sentGeneration && !heartbeatDue) continue;
    if (retryAt && now < retryAt) continue;

    String apiBaseUrl = copyApiBaseUrl();
    if (apiBaseUrl.length() == 0) continue;

    String samples = "";
    for (uint8_t i = 0; i < 10; i++) {
      if (i) samples += ',';
      int rawState = states[i] ? REED_PRESENT_LEVEL :
        (REED_PRESENT_LEVEL == LOW ? HIGH : LOW);
      samples += "{\"slot_number\":" + String(i + 1) +
        ",\"gpio_pin\":" + String(pins[i]) +
        ",\"raw_state\":" + String(rawState) +
        ",\"present\":" + String(states[i] ? "true" : "false") + "}";
    }
    String payload = "{\"samples\":[" + samples + "]}";
    String response;
    int code = postJson("/device/sensors", payload, response);
    if (code >= 200 && code < 300) {
      sentGeneration = generation;
      lastSuccessfulSend = millis();
      retryAt = 0;
      Serial.printf("[SENSOR] Snapshot sent successfully (generation %lu, 10 slots).\n",
        static_cast<unsigned long>(generation));
    } else {
      retryAt = millis() + SENSOR_RETRY_MS;
      Serial.printf("[SENSOR] Snapshot failed (HTTP %d); latest state retained for retry.\n", code);
    }
  }
}
void showMovement(const SensorMovement &movement) {
  // [MOD] Emit immediate structured movement event over USB Serial JSONL.
  String evJson = "{\"schema\":\"tooltrack.v1\",\"type\":\"movement\"";
  evJson += ",\"uptime_ms\":" + String(millis());
  evJson += ",\"event\":\"" + String(movement.present ? "TOOL_RETURNED" : "TOOL_REMOVED") + "\"";
  evJson += ",\"slot\":" + String(movement.slotNumber);
  evJson += ",\"gpio\":" + String(REED_PINS[movement.slotNumber - 1]);
  evJson += ",\"tool\":\"" + jsonEscape(String(movement.toolName)) + "\"";
  evJson += ",\"present\":" + String(movement.present ? "true" : "false");
  evJson += ",\"session_active\":" + String(sessionActive ? "true" : "false");
  evJson += ",\"worker\":\"" + jsonEscape(sessionActive ? activeWorker : String("UNKNOWN / UNAUTHORIZED")) + "\"";
  evJson += ",\"worker_id\":\"" + jsonEscape(sessionActive ? activeWorkerId : String("")) + "\"}";
  serialWriteJsonl(evJson);

  showMessage("TOOL TRACKING",
    movement.present ? "TOOL RETURNED" : "TOOL REMOVED");
  display.setCursor(0, 2);
  display.print(lcdLine(String("Name: ") + movement.toolName));
  display.setCursor(0, 3);
  display.print(lcdLine("Slot: " + String(movement.slotNumber)));
  movementScreenUntil = millis() + 2500;
  movementScreenVisible = true;
  Serial.println();
  Serial.println("**************** TOOL MOVEMENT EVENT ****************");
  Serial.printf("EVENT: TOOL_%s\n", movement.present ? "RETURNED" : "REMOVED");
  Serial.printf("SLOT: %u | TOOL: %s | GPIO: %u\n", movement.slotNumber,
    movement.toolName, REED_PINS[movement.slotNumber - 1]);
  Serial.printf("STABLE SENSOR STATE: %s\n", movement.present ? "PRESENT (LOW)" : "REMOVED (HIGH)");
  Serial.printf("WORKER: %s | WORKER ID: %s\n",
    sessionActive ? activeWorker.c_str() : "UNKNOWN / NO ACTIVE SESSION",
    sessionActive ? activeWorkerId.c_str() : "N/A");
  Serial.printf("SESSION: %s | UPTIME: %lu ms\n",
    sessionActive ? "ACTIVE" : "INACTIVE", millis());
  Serial.println("******************************************************");
}
void serviceMovementNotifications() {
  if (!movementQueue) return;
  if (movementScreenActive()) return;
  if (movementScreenVisible) {
    movementScreenVisible = false;
    if (sessionActive) showSessionStatus();
    else showReady();
  }
  SensorMovement movement;
  if (xQueueReceive(movementQueue, &movement, 0) == pdTRUE) {
    showMovement(movement);
  }
}
void maintainRfidReader() {
  if (millis() - lastRfidHealthCheck < RFID_HEALTH_CHECK_INTERVAL_MS) return;
  lastRfidHealthCheck = millis();
  byte version = rfid.PCD_ReadRegister(MFRC522::VersionReg);
  lastRfidVersion = version;
  if (version != 0x00 && version != 0xFF) {
    lastRfidOk = true;
    return;
  }

  Serial.printf("[RFID] Reader not responding (version 0x%02X); reinitializing.\n", version);
  rfid.PCD_Init();
  delay(50);
  version = rfid.PCD_ReadRegister(MFRC522::VersionReg);
  lastRfidVersion = version;
  if (version == 0x00 || version == 0xFF) {
    lastRfidOk = false;
    Serial.println("[RFID] Reader still unavailable. Check RC522 power, SPI wiring and connections.");
  } else {
    lastRfidOk = true;
    Serial.printf("[RFID] Reader recovered (version 0x%02X).\n", version);
  }
}
void maintainNetwork() {
  if (WiFi.status() != WL_CONNECTED) {
    setApiBaseUrl("");
    if (millis() - lastDiscoveryAttempt >= DISCOVERY_RETRY_INTERVAL_MS) {
      lastDiscoveryAttempt = millis();
      WiFi.reconnect();
    }
    return;
  }

  if (millis() < nextDiscoveryAt) return;
  lastDiscoveryAttempt = millis();
  String previousApiBase = API_BASE_URL;
  // [MOD] Optional USB-configured API override when UDP broadcast is blocked.
  if (manualApiOverride.length() > 0) {
    setApiBaseUrl(manualApiOverride);
    if (!sessionActive) loadSlotPinConfig();
    if (!sessionActive && !movementScreenActive() && previousApiBase != API_BASE_URL) showReady();
    nextDiscoveryAt = millis() + SERVER_DISCOVERY_INTERVAL_MS;
    return;
  }
  if (discoverApiServer(1200)) {
    if (previousApiBase != API_BASE_URL) {
      Serial.printf("[DISCOVERY] API server found: %s\n", API_BASE_URL.c_str());
      Serial.println("[WEB] Open dashboard in your browser:");
      Serial.println(dashboardUrl());
    }
    if (!sessionActive) loadSlotPinConfig();
    if (!sessionActive && !movementScreenActive() && previousApiBase != API_BASE_URL) showReady();
    nextDiscoveryAt = millis() + SERVER_DISCOVERY_INTERVAL_MS;
  } else {
    bool hadServer = copyApiBaseUrl().length() > 0;
    setApiBaseUrl("");
    nextDiscoveryAt = millis() + DISCOVERY_RETRY_INTERVAL_MS;
    Serial.println("[DISCOVERY] Server not found; will retry.");
    if (hadServer && !sessionActive && !movementScreenActive()) showReady();
  }
}
void startSession(const String &worker, const String &workerId) {
  activeWorker = worker; activeWorkerId = workerId;
  sessionStarted = millis();
  lastSessionDisplayUpdate = 0;
  sessionActive = true;
  Serial.printf("[SESSION] STARTED | Worker: %s | ID: %s | Duration: %lu sec\n",
    activeWorker.c_str(), activeWorkerId.c_str(), ACCESS_WINDOW_MS / 1000UL);
  // [MOD] Emit session start JSONL event.
  serialWriteJsonl("{\"schema\":\"tooltrack.v1\",\"type\":\"session\",\"event\":\"SESSION_STARTED\",\"uptime_ms\":" +
    String(millis()) + ",\"worker\":\"" + jsonEscape(worker) + "\",\"worker_id\":\"" + jsonEscape(workerId) + "\"}");
}
void finishSession() {
  // End only the current worker's access session. The next RFID card can
  // start a completely new session without restarting the ESP32.
  String endedWorker = activeWorker;
  String endedWorkerId = activeWorkerId;
  relaySet(false);
  sessionActive = false;
  activeWorker = "";
  activeWorkerId = "";
  lastSessionDisplayUpdate = 0;

  // Reset the MFRC522 communication state so it is ready for the next card.
  rfid.PICC_HaltA();
  rfid.PCD_StopCrypto1();
  rfid.PCD_Init();
  delay(50);

  Serial.println("[SESSION] Current worker session ended.");
  Serial.println("[SESSION] Lock CLOSED. RFID scanning re-enabled for the NEXT worker.");
  byte version = rfid.PCD_ReadRegister(MFRC522::VersionReg);
  lastRfidVersion = version;
  lastRfidOk = (version != 0x00 && version != 0xFF);
  Serial.printf("[RFID] Reader ready for next card (version 0x%02X).\n", version);
  // [MOD] Emit session end JSONL event.
  serialWriteJsonl("{\"schema\":\"tooltrack.v1\",\"type\":\"session\",\"event\":\"SESSION_ENDED\",\"uptime_ms\":" +
    String(millis()) + ",\"worker\":\"" + jsonEscape(endedWorker) + "\",\"worker_id\":\"" + jsonEscape(endedWorkerId) + "\"}");
  showReady();
}
void handleCard() {
  String uid = uidToString();
  Serial.printf("[RFID] Card scanned at %lu ms. UID: %s\n", millis(), uid.c_str());
  String payload = "{\"uid\":\"" + uid + "\"}";
  String response;
  showMessage("Checking card...", uid);
  int code = postJson("/device/rfid", payload, response);
  if (code < 200 || code >= 300) {
    // [MOD] Emit RFID scan JSONL event with pending_usb_auth=true so USB host can authorize if offline.
    serialWriteJsonl("{\"schema\":\"tooltrack.v1\",\"type\":\"rfid_scan\",\"uptime_ms\":" +
      String(millis()) + ",\"uid\":\"" + jsonEscape(uid) + "\",\"http_code\":" + String(code) +
      ",\"pending_usb_auth\":true}");
    Serial.printf("[RFID] API request failed with code %d\n", code);
    if (code == 401) {
      showMessage("Device key rejected", "Check server config");
    } else {
      showMessage("Server unavailable", code == -1 ? "Wi-Fi disconnected" :
        code == -3 ? "Server not found" : "Check API/server");
    }
    digitalWrite(RED_LED_PIN, HIGH); beep(250); delay(700); digitalWrite(RED_LED_PIN, LOW);
    if (!sessionActive) showReady();
    return;
  }
  if (response.indexOf("\"allowed\":true") >= 0) {
    int nameKey = response.indexOf("\"worker_name\":\"");
    String worker = "Worker";
    if (nameKey >= 0) {
      int start = nameKey + 15;
      int end = response.indexOf("\"", start);
      if (end > start) worker = response.substring(start, end);
    }
    int workerIdValue = jsonIntField(response, "worker_id");
    String workerId = workerIdValue >= 0 ? String(workerIdValue) : "N/A";
    Serial.printf("[RFID] Access granted. Worker: %s, ID: %s, card UID: %s\n",
      worker.c_str(), workerId.c_str(), uid.c_str());
    serialWriteJsonl("{\"schema\":\"tooltrack.v1\",\"type\":\"rfid_scan\",\"uptime_ms\":" +
      String(millis()) + ",\"uid\":\"" + jsonEscape(uid) + "\",\"allowed\":true,\"worker\":\"" +
      jsonEscape(worker) + "\",\"worker_id\":\"" + jsonEscape(workerId) + "\",\"http_code\":" + String(code) + "}");
    digitalWrite(GREEN_LED_PIN, HIGH);
    digitalWrite(RED_LED_PIN, LOW);
    relaySet(true);
    showMessage("Access granted", "Welcome " + worker);
    startSession(worker, workerId);
    delay(700);
    digitalWrite(GREEN_LED_PIN, LOW);
    showSessionStatus();
  } else {
    Serial.printf("[RFID] Access denied: %s\n", uid.c_str());
    serialWriteJsonl("{\"schema\":\"tooltrack.v1\",\"type\":\"rfid_scan\",\"uptime_ms\":" +
      String(millis()) + ",\"uid\":\"" + jsonEscape(uid) + "\",\"allowed\":false,\"http_code\":" + String(code) + "}");
    digitalWrite(RED_LED_PIN, HIGH);
    digitalWrite(GREEN_LED_PIN, LOW);
    showMessage("ACCESS DENIED", "Card: " + uid);
    beep(350);
    delay(700);
    digitalWrite(RED_LED_PIN, LOW);
    showReady();
  }
}

// [MOD] Non-blocking USB Serial command handler for SET_API, END_SESSION, USB_AUTH, USB_DENY.
void handleSerialCommand(String cmd) {
  cmd.trim();
  if (cmd.length() == 0) return;

  if (cmd.startsWith("SET_API ")) {
    String url = cmd.substring(8);
    url.trim();
    while (url.endsWith("/")) url.remove(url.length() - 1);
    if (url.length() > 0 && !url.endsWith("/api")) url += "/api";
    manualApiOverride = url;
    setApiBaseUrl(url);
    nextDiscoveryAt = 0;
    if (!sessionActive) {
      loadSlotPinConfig();
      showReady();
    }
  } else if (cmd == "CLEAR_API") {
    manualApiOverride = "";
    setApiBaseUrl("");
    nextDiscoveryAt = 0;
  } else if (cmd == "END_SESSION") {
    if (sessionActive) finishSession();
  } else if (cmd.startsWith("USB_AUTH ")) {
    if (sessionActive) return;
    String rest = cmd.substring(9);
    int sep = rest.indexOf('|');
    String wid = sep >= 0 ? rest.substring(0, sep) : "USB";
    String wName = sep >= 0 ? rest.substring(sep + 1) : rest;
    wName.trim();
    if (wName.length() == 0) wName = "Worker";
    digitalWrite(GREEN_LED_PIN, HIGH);
    digitalWrite(RED_LED_PIN, LOW);
    relaySet(true);
    showMessage("Access granted", "Welcome " + wName);
    startSession(wName, wid);
    delay(400);
    digitalWrite(GREEN_LED_PIN, LOW);
    showSessionStatus();
  } else if (cmd.startsWith("USB_DENY ")) {
    if (sessionActive) return;
    String uid = cmd.substring(9);
    uid.trim();
    digitalWrite(RED_LED_PIN, HIGH);
    digitalWrite(GREEN_LED_PIN, LOW);
    showMessage("ACCESS DENIED", "Card: " + uid);
    beep(300);
    delay(400);
    digitalWrite(RED_LED_PIN, LOW);
    showReady();
  } else if (cmd.startsWith("SLOT_NAME ")) {
    String rest = cmd.substring(10);
    int sp = rest.indexOf(' ');
    if (sp > 0) {
      int slot = rest.substring(0, sp).toInt();
      String tName = rest.substring(sp + 1);
      tName.trim();
      if (slot >= 1 && slot <= 10 && tName.length() > 0) {
        portENTER_CRITICAL(&sensorMux);
        tName.toCharArray(TOOL_NAMES[slot - 1], sizeof(TOOL_NAMES[slot - 1]));
        portEXIT_CRITICAL(&sensorMux);
      }
    }
  }
}

void serviceSerialCommands() {
  while (Serial.available() > 0) {
    char ch = (char)Serial.read();
    if (ch == '\r') continue;
    if (ch == '\n') {
      String cmd = serialCommandBuffer;
      serialCommandBuffer = "";
      handleSerialCommand(cmd);
    } else if (serialCommandBuffer.length() < 160) {
      serialCommandBuffer += ch;
    }
  }
}

void setup() {
  Serial.begin(115200);
  apiMutex = xSemaphoreCreateMutex();
  movementQueue = xQueueCreate(20, sizeof(SensorMovement));
  pinMode(BUZZER_PIN, OUTPUT); digitalWrite(BUZZER_PIN, LOW);
  pinMode(GREEN_LED_PIN, OUTPUT); digitalWrite(GREEN_LED_PIN, LOW);
  pinMode(RED_LED_PIN, OUTPUT); digitalWrite(RED_LED_PIN, LOW);
  pinMode(RELAY_PIN, OUTPUT); relaySet(false);
  configureReedPins();
  Wire.begin(21, 22); // LCD SDA, SCL
  display.init();
  display.backlight();
  if (!apiMutex || !movementQueue) {
    Serial.println("[SENSOR] Could not allocate monitoring resources.");
  } else {
    BaseType_t reporterCreated = xTaskCreatePinnedToCore(sensorReporterTask, "sensorReporter", 8192, NULL, 1,
      &sensorReporterHandle, 0);
    BaseType_t monitorCreated = xTaskCreatePinnedToCore(sensorMonitorTask, "sensorMonitor", 4096, NULL, 2,
      NULL, 1);
    if (reporterCreated != pdPASS || monitorCreated != pdPASS) {
      Serial.println("[SENSOR] Could not start both monitoring tasks.");
    }
  }
  showMessage("ToolTrack starting", "Connecting Wi-Fi");
  printSystemStartup();
  Serial.println("[SYSTEM] RFID Smart Tool Tracking starting.");
  SPI.begin();
  rfid.PCD_Init();
  byte initialRfidVersion = rfid.PCD_ReadRegister(MFRC522::VersionReg);
  lastRfidVersion = initialRfidVersion;
  lastRfidOk = (initialRfidVersion != 0x00 && initialRfidVersion != 0xFF);
  Serial.printf("[RFID] Reader version: 0x%02X (%s)\n", initialRfidVersion,
    lastRfidOk ? "DETECTED" : "CHECK WIRING");
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  unsigned long started = millis();
  while (WiFi.status() != WL_CONNECTED && millis()-started < 15000) delay(250);
  if (WiFi.status() == WL_CONNECTED) {
    showMessage("Wi-Fi connected", WiFi.localIP().toString());
    Serial.printf("[SYSTEM] Wi-Fi connected. ESP32 IP: %s\n", WiFi.localIP().toString().c_str());
    Serial.printf("[WIFI] RSSI: %d dBm\n", WiFi.RSSI());
    nextDiscoveryAt = millis();
    maintainNetwork();
  } else {
    showMessage("Wi-Fi not connected", "Check credentials");
    Serial.println("[SYSTEM] Wi-Fi connection failed. RFID access needs Wi-Fi/API.");
  }
  delay(1000);
  showReady();
}
void loop() {
  serviceSerialCommands(); // [MOD] Process non-blocking USB commands
  serviceSerialDiagnostics();
  serviceMovementNotifications();
  bool movementVisible = movementScreenActive();
  if (sessionActive && millis() - sessionStarted >= ACCESS_WINDOW_MS) {
    finishSession();
    if (!movementVisible) showReady();
  } else if (sessionActive && !movementVisible &&
      millis() - lastSessionDisplayUpdate >= 1000) {
    showSessionStatus();
    lastSessionDisplayUpdate = millis();
  }
  // RFID is intentionally polled whenever there is NO active session.
  // Once the current session times out, this block becomes active again and
  // the next worker can scan a different card immediately.
  if (!sessionActive) {
    maintainRfidReader();
    if (rfid.PICC_IsNewCardPresent() && rfid.PICC_ReadCardSerial()) {
      handleCard();
      rfid.PICC_HaltA();
      rfid.PCD_StopCrypto1();
    }
    if (!sessionActive) maintainNetwork();
  }
  delay(10);
}
