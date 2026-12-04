#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include <PZEM004Tv30.h>

// ------------------------------------------------------------------
// WiFi credentials
// ------------------------------------------------------------------
const char* WIFI_SSID = "THE METOD ZONE";
const char* WIFI_PASS = "Chabu321+";

// ------------------------------------------------------------------
// Backend configuration
// Use the deployed site, or http://192.168.1.50:5000 for local testing.
// Endpoints used: /api/telemetry, /api/device/config, /api/device/commands,
//                 /api/device/ack
// ------------------------------------------------------------------
const char* SERVER_BASE = "https://automatic-power-factor-correction.onrender.com";
const char* DEVICE_ID   = "esp32-apfc-01";

// UART2 pins for PZEM-004T: RX2 = 33, TX2 = 32
#define PZEM_RX_PIN 33
#define PZEM_TX_PIN 32

// Relay pins (GPIO 27 used instead of input-only GPIO 34)
#define RELAY1_PIN 14
#define RELAY2_PIN 27
const bool RELAY_ACTIVE_LOW = true;

// ------------------------------------------------------------------
// Control parameters (defaults; the server can override these)
// ------------------------------------------------------------------
float targetPf = 0.95;
float pfDeadband = 0.02;
unsigned long switchCooldownMs = 8000;
unsigned long sampleIntervalMs = 3000;
float currentCriticalA = 10.0;
float currentWarningA = 6.5;
String controlMode = "auto";   // "auto" or "manual"
int manualStep = 0;

const unsigned long COMMAND_INTERVAL_MS = 5000;
const unsigned long CONFIG_INTERVAL_MS = 15000;

PZEM004Tv30 pzem(Serial2, PZEM_RX_PIN, PZEM_TX_PIN);
LiquidCrystal_I2C lcd(0x27, 16, 2);

WiFiClientSecure secureClient;
WiFiClient plainClient;

int currentStep = 0;
bool latchedTrip = false;
unsigned long lastSwitchTime = 0;
unsigned long lastSampleTime = 0;
unsigned long lastCommandPoll = 0;
unsigned long lastConfigPoll = 0;
bool lcdPageToggle = false;

void writeRelay(int pin, bool on) {
  if (RELAY_ACTIVE_LOW) {
    digitalWrite(pin, on ? LOW : HIGH);
  } else {
    digitalWrite(pin, on ? HIGH : LOW);
  }
}

void applyStep(int step) {
  currentStep = constrain(step, 0, 2);
  writeRelay(RELAY1_PIN, currentStep >= 1);
  writeRelay(RELAY2_PIN, currentStep >= 2);
  lastSwitchTime = millis();
}

void connectWiFi() {
  if (WiFi.status() == WL_CONNECTED) return;

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  unsigned long startAttempt = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - startAttempt < 10000) {
    delay(250);
  }
}

// ------------------------------------------------------------------
// HTTP helpers (works with both http:// and https://)
// ------------------------------------------------------------------
String httpRequest(const String& path, const char* method, const String& body) {
  if (WiFi.status() != WL_CONNECTED) return "";

  String url = String(SERVER_BASE) + path;
  HTTPClient http;
  http.setTimeout(4000);

  bool started;
  if (url.startsWith("https")) {
    started = http.begin(secureClient, url);
  } else {
    started = http.begin(plainClient, url);
  }
  if (!started) {
    Serial.println("HTTP begin() failed");
    return "";
  }

  http.addHeader("Content-Type", "application/json");
  int code;
  if (String(method) == "GET") {
    code = http.GET();
  } else {
    code = http.POST(body);
  }

  String response = "";
  if (code > 0) {
    response = http.getString();
  } else {
    Serial.printf("HTTP %s failed: %s\n", path.c_str(), http.errorToString(code).c_str());
  }
  http.end();
  return response;
}

void applyConfigFromJson(JsonObject cfg) {
  if (cfg.isNull()) return;
  if (cfg.containsKey("target_pf")) targetPf = cfg["target_pf"].as<float>();
  if (cfg.containsKey("pf_deadband")) pfDeadband = cfg["pf_deadband"].as<float>();
  if (cfg.containsKey("switch_cooldown_ms")) switchCooldownMs = cfg["switch_cooldown_ms"].as<unsigned long>();
  if (cfg.containsKey("sample_interval_ms")) sampleIntervalMs = cfg["sample_interval_ms"].as<unsigned long>();
  if (cfg.containsKey("current_critical_a")) currentCriticalA = cfg["current_critical_a"].as<float>();
  if (cfg.containsKey("current_warning_a")) currentWarningA = cfg["current_warning_a"].as<float>();
  if (cfg.containsKey("mode")) controlMode = cfg["mode"].as<String>();
  if (cfg.containsKey("manual_step")) manualStep = cfg["manual_step"].as<int>();
}

void fetchConfig() {
  String body = httpRequest(String("/api/device/config?device_id=") + DEVICE_ID, "GET", "");
  if (!body.length()) return;

  StaticJsonDocument<768> doc;
  if (deserializeJson(doc, body)) return;
  applyConfigFromJson(doc["config"].as<JsonObject>());
}

void handleCommand(JsonObject cmd) {
  const char* name = cmd["command"] | "";
  if (!strcmp(name, "reset_trip")) {
    latchedTrip = false;
    applyStep(0);
    Serial.println("Remote command: reset_trip");
  } else if (!strcmp(name, "set_mode")) {
    controlMode = cmd["value"].as<String>();
    Serial.printf("Remote command: mode=%s\n", controlMode.c_str());
  } else if (!strcmp(name, "set_step")) {
    manualStep = cmd["value"].as<int>();
    controlMode = "manual";
    if (!latchedTrip) applyStep(manualStep);
    Serial.printf("Remote command: step=%d\n", manualStep);
  } else if (!strcmp(name, "set_target_pf")) {
    targetPf = cmd["value"].as<float>();
    Serial.printf("Remote command: target_pf=%.2f\n", targetPf);
  }
}

void fetchCommands() {
  String body = httpRequest(String("/api/device/commands?device_id=") + DEVICE_ID, "GET", "");
  if (!body.length()) return;

  StaticJsonDocument<1536> doc;
  if (deserializeJson(doc, body)) return;

  // The server also returns the current config with every poll
  applyConfigFromJson(doc["config"].as<JsonObject>());

  JsonArray cmds = doc["commands"].as<JsonArray>();
  StaticJsonDocument<256> ack;
  JsonArray ids = ack.createNestedArray("ids");
  for (JsonObject cmd : cmds) {
    handleCommand(cmd);
    long id = cmd["id"] | 0;
    if (id) ids.add(id);
  }

  if (ids.size() > 0) {
    String payload;
    serializeJson(ack, payload);
    httpRequest("/api/device/ack", "POST", payload);
  }
}

void sendTelemetry(float v, float i, float activeP, float apparentS,
                   float reactiveQ, float pf, float energyKwh) {
  StaticJsonDocument<384> doc;
  doc["device_id"] = DEVICE_ID;
  doc["voltage_v"] = isnan(v) ? 0.0 : v;
  doc["current_a"] = isnan(i) ? 0.0 : i;
  doc["active_power_w"] = isnan(activeP) ? 0.0 : activeP;
  doc["apparent_power_va"] = isnan(apparentS) ? 0.0 : apparentS;
  doc["reactive_power_var"] = isnan(reactiveQ) ? 0.0 : reactiveQ;
  doc["power_factor"] = isnan(pf) ? 0.0 : pf;
  doc["energy_kwh"] = isnan(energyKwh) ? 0.0 : energyKwh;
  doc["capacitor_uf"] = currentStep * 6;
  doc["relay_step"] = currentStep;
  doc["relay1_on"] = currentStep >= 1;
  doc["relay2_on"] = currentStep >= 2;
  doc["relay3_on"] = false;
  doc["tripped"] = latchedTrip;
  doc["mode"] = controlMode;
  doc["target_pf"] = targetPf;

  String payload;
  serializeJson(doc, payload);

  String response = httpRequest("/api/telemetry", "POST", payload);
  if (response.length()) {
    Serial.printf("Telemetry -> %s\n", response.c_str());
  }
}

void updateLcd(float v, float i, float activeP, float reactiveQ, float pf) {
  int capUf = currentStep * 6;

  lcd.setCursor(0, 0);
  if (isnan(activeP) || isnan(reactiveQ)) {
    lcd.print("P:--.-W Q:--.-va");
  } else {
    char line0[17];
    snprintf(line0, sizeof(line0), "P:%5.1fW Q:%5.1f", activeP, reactiveQ);
    lcd.print(line0);
  }

  lcd.setCursor(0, 1);
  char line1[17];
  if (lcdPageToggle) {
    snprintf(line1, sizeof(line1), "PF:%4.2f C:%2duF S%d", isnan(pf) ? 0.0f : pf, capUf, currentStep);
  } else {
    snprintf(line1, sizeof(line1), "V:%5.1f I:%4.2fA ", isnan(v) ? 0.0f : v, isnan(i) ? 0.0f : i);
  }
  lcdPageToggle = !lcdPageToggle;
  lcd.print(line1);
}

void setup() {
  Serial.begin(115200);
  delay(300);

  pinMode(RELAY1_PIN, OUTPUT);
  pinMode(RELAY2_PIN, OUTPUT);
  applyStep(0);

  Wire.begin(21, 22);
  lcd.init();
  lcd.backlight();
  lcd.setCursor(0, 0);
  lcd.print("Connecting WiFi ");
  lcd.setCursor(0, 1);
  lcd.print("THE METOD ZONE  ");

  connectWiFi();
  secureClient.setInsecure();  // skip certificate validation for this project

  lcd.setCursor(0, 0);
  lcd.print(WiFi.status() == WL_CONNECTED ? "WiFi Connected! " : "WiFi Offline    ");
  delay(1200);
  lcd.clear();

  if (WiFi.status() == WL_CONNECTED) {
    fetchConfig();
    fetchCommands();
  }
}

void loop() {
  unsigned long now = millis();

  // Poll remote commands (reset trip, manual mode, step changes)
  if (now - lastCommandPoll >= COMMAND_INTERVAL_MS) {
    lastCommandPoll = now;
    if (WiFi.status() == WL_CONNECTED) fetchCommands();
  }

  // Periodically refresh configuration
  if (now - lastConfigPoll >= CONFIG_INTERVAL_MS) {
    lastConfigPoll = now;
    if (WiFi.status() == WL_CONNECTED) fetchConfig();
  }

  if (now - lastSampleTime >= sampleIntervalMs) {
    lastSampleTime = now;
    connectWiFi();

    float voltage = pzem.voltage();
    float current = pzem.current();
    float activePower = pzem.power();   // W
    float pf = pzem.pf();
    float energyKwh = pzem.energy();    // kWh

    float apparentPower = NAN;
    float reactivePower = NAN;

    if (!isnan(voltage) && !isnan(current) && voltage > 10.0 && current >= 0.0) {
      apparentPower = voltage * current;  // S = V * I (VA)
      float clampedPf = constrain(isnan(pf) ? 0.0f : pf, -1.0f, 1.0f);
      float qMagnitude = sqrtf(fmaxf(0.0f,
        (apparentPower * apparentPower) -
        ((isnan(activePower) ? 0.0f : activePower) * (isnan(activePower) ? 0.0f : activePower))));
      // Lagging (inductive) loads have positive reactive power
      reactivePower = (clampedPf >= 0.0f) ? qMagnitude : -qMagnitude;
    }

    bool validReading = !isnan(voltage) && !isnan(current) && !isnan(pf) &&
                        !isnan(activePower) && voltage > 10.0;

    // Overcurrent protection (latched until a remote/manual reset)
    if (!isnan(current) && current >= currentCriticalA) {
      latchedTrip = true;
    }

    if (latchedTrip) {
      applyStep(0);
    } else if (controlMode == "manual") {
      applyStep(manualStep);
    } else if (validReading && current > 0.05 &&
               (now - lastSwitchTime >= switchCooldownMs)) {
      if (pf < (targetPf - pfDeadband) && currentStep < 2) {
        applyStep(currentStep + 1);
      } else if (pf > (targetPf + pfDeadband) && currentStep > 0) {
        applyStep(currentStep - 1);
      }
    }

    updateLcd(voltage, current, activePower, reactivePower, pf);
    sendTelemetry(voltage, current, activePower, apparentPower, reactivePower, pf, energyKwh);
  }
}
