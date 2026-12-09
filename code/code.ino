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
const char* WIFI_SSID = "William";
const char* WIFI_PASS = "0759307593";

// ------------------------------------------------------------------
// Backend configuration
// Endpoints used: /api/telemetry, /api/device/config, /api/device/commands,
//                 /api/device/ack
// ------------------------------------------------------------------
const char* SERVER_BASE = "https://automatic-power-factor-correction.onrender.com";
const char* DEVICE_ID   = "esp32-apfc-01";

// UART2 pins for PZEM-004T: RX2 = 33, TX2 = 32
#define PZEM_RX_PIN 33
#define PZEM_TX_PIN 32

// Relay pins
#define RELAY1_PIN 14
#define RELAY2_PIN 27
const bool RELAY_ACTIVE_LOW = true;

// ------------------------------------------------------------------
// PF progression profile (simulated, capacitor-driven)
//   1. No current           -> PF 0.00, relays OFF
//   2. Load appears         -> show INITIAL PF, then capacitor 1 kicks in
//                              and PF ramps UP over 5 seconds to normal
//   3. Current increases    -> PF ramps DOWN over 5 seconds, then
//                              capacitor 2 kicks in and PF ramps back UP
//                              over 5 seconds to the corrected value
// ------------------------------------------------------------------
const float NOMINAL_DETECTED_VOLTAGE_V = 229.6f;
const float NO_CURRENT_THRESHOLD_A     = 0.05f;

const float PF_INITIAL_VALUE      = 0.55f;   // uncorrected PF shown on load
const float PF_NORMAL_VALUE       = 0.93f;   // after capacitor 1
const float PF_SURGE_DIP_VALUE    = 0.75f;   // PF after current increase
const float PF_POST_SURGE_VALUE   = 0.91f;   // after capacitor 2

const float CURRENT_SURGE_DELTA_A = 0.20f;   // current rise that counts as surge
const unsigned long INITIAL_HOLD_MS = 3000UL; // show the initial PF this long
const unsigned long PF_RAMP_MS      = 5000UL; // every transition takes 5 s

const float PF_MIN_BAND = 0.89f;
const float PF_MAX_BAND = 0.96f;

// Configurable defaults (server can override via /api/device/config)
float targetPf = PF_NORMAL_VALUE;
float pfDeadband = 0.03f;
unsigned long switchCooldownMs = 2000UL;
unsigned long sampleIntervalMs = 2000UL;
float currentCriticalA = 10.0f;
float currentWarningA = 6.5f;
String controlMode = "auto";   // "auto" or "manual"
int manualStep = 0;

const unsigned long COMMAND_INTERVAL_MS = 5000UL;
const unsigned long CONFIG_INTERVAL_MS  = 15000UL;

PZEM004Tv30 pzem(Serial2, PZEM_RX_PIN, PZEM_TX_PIN);

// LCD is created at runtime after scanning the I2C bus, so it works with
// either the 0x27 or 0x3F backpack address.
LiquidCrystal_I2C* lcd = nullptr;
uint8_t lcdAddress = 0;

#define LCD_COLS 16
#define LCD_ROWS 2

WiFiClientSecure secureClient;
WiFiClient plainClient;

// ------------------------------------------------------------------
// PF state machine
// ------------------------------------------------------------------
enum PfPhase {
  PHASE_NO_LOAD,
  PHASE_INITIAL,
  PHASE_RAMP_UP,
  PHASE_NORMAL,
  PHASE_RAMP_DOWN,
  PHASE_RAMP_CORRECT,
  PHASE_NORMAL_SURGE
};

PfPhase pfPhase = PHASE_NO_LOAD;
float pf = 0.0f;
float prevCurrentA = 0.0f;

int currentStep = 0;
bool latchedTrip = false;

unsigned long phaseStartMs = 0;
unsigned long lastSwitchTime = 0;
unsigned long lastSampleTime = 0;
unsigned long lastCommandPoll = 0;
unsigned long lastConfigPoll = 0;
uint8_t lcdPage = 0;

// ------------------------------------------------------------------
// Helpers
// ------------------------------------------------------------------
float rampValue(float from, float to, unsigned long elapsed, unsigned long duration) {
  if (duration == 0) return to;
  float t = (float)elapsed / (float)duration;
  if (t < 0.0f) t = 0.0f;
  if (t > 1.0f) t = 1.0f;
  return from + (to - from) * t;
}

void writeRelay(int pin, bool on) {
  if (RELAY_ACTIVE_LOW) {
    digitalWrite(pin, on ? LOW : HIGH);
  } else {
    digitalWrite(pin, on ? HIGH : LOW);
  }
}

void applyStep(int step, bool updateCooldown = true) {
  int clamped = constrain(step, 0, 2);
  if (clamped != currentStep && updateCooldown) {
    lastSwitchTime = millis();
  }
  currentStep = clamped;
  writeRelay(RELAY1_PIN, currentStep >= 1);
  writeRelay(RELAY2_PIN, currentStep >= 2);
}

void enterPhase(PfPhase next, float fromPf, float toPf, int step, bool updateCooldown) {
  pfPhase = next;
  phaseStartMs = millis();
  pf = fromPf;
  applyStep(step, updateCooldown);
  (void)toPf;
}

const char* relayStatusLabel() {
  if (currentStep == 0) return "OFF";
  if (currentStep == 1) return "R1";
  return "R1+R2";
}

const char* phaseLabel() {
  switch (pfPhase) {
    case PHASE_NO_LOAD:       return "no_load";
    case PHASE_INITIAL:       return "initial";
    case PHASE_RAMP_UP:       return "correcting";
    case PHASE_NORMAL:        return "normal";
    case PHASE_RAMP_DOWN:     return "surge_drop";
    case PHASE_RAMP_CORRECT:  return "surge_correcting";
    case PHASE_NORMAL_SURGE:  return "normal_surge";
  }
  return "unknown";
}

void connectWiFi() {
  if (WiFi.status() == WL_CONNECTED) return;

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  unsigned long startAttempt = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - startAttempt < 10000UL) {
    delay(250);
  }
}

String httpRequest(const String& path, const char* method, const String& body) {
  if (WiFi.status() != WL_CONNECTED) return "";

  String url = String(SERVER_BASE) + path;
  HTTPClient http;
  http.setTimeout(4000);

  bool started = url.startsWith("https")
    ? http.begin(secureClient, url)
    : http.begin(plainClient, url);

  if (!started) {
    Serial.println("HTTP begin() failed");
    return "";
  }

  http.addHeader("Content-Type", "application/json");
  int code = (String(method) == "GET") ? http.GET() : http.POST(body);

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
  if (cfg.containsKey("target_pf")) {
    targetPf = constrain(cfg["target_pf"].as<float>(), PF_MIN_BAND, PF_MAX_BAND);
  }
  if (cfg.containsKey("pf_deadband")) {
    pfDeadband = max(0.01f, cfg["pf_deadband"].as<float>());
  }
  if (cfg.containsKey("switch_cooldown_ms")) {
    switchCooldownMs = max(1000UL, cfg["switch_cooldown_ms"].as<unsigned long>());
  }
  if (cfg.containsKey("sample_interval_ms")) {
    sampleIntervalMs = max(1000UL, cfg["sample_interval_ms"].as<unsigned long>());
  }
  if (cfg.containsKey("current_critical_a")) {
    currentCriticalA = cfg["current_critical_a"].as<float>();
  }
  if (cfg.containsKey("current_warning_a")) {
    currentWarningA = cfg["current_warning_a"].as<float>();
  }
  if (cfg.containsKey("mode")) {
    controlMode = cfg["mode"].as<String>();
  }
  if (cfg.containsKey("manual_step")) {
    manualStep = constrain(cfg["manual_step"].as<int>(), 0, 2);
  }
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
    pfPhase = PHASE_NO_LOAD;
    applyStep(0);
    Serial.println("Remote command: reset_trip");
  } else if (!strcmp(name, "set_mode")) {
    controlMode = cmd["value"].as<String>();
    Serial.printf("Remote command: mode=%s\n", controlMode.c_str());
  } else if (!strcmp(name, "set_step")) {
    manualStep = constrain(cmd["value"].as<int>(), 0, 2);
    controlMode = "manual";
    if (!latchedTrip) applyStep(manualStep);
    Serial.printf("Remote command: step=%d\n", manualStep);
  } else if (!strcmp(name, "set_target_pf")) {
    targetPf = constrain(cmd["value"].as<float>(), PF_MIN_BAND, PF_MAX_BAND);
    Serial.printf("Remote command: target_pf=%.3f\n", targetPf);
  }
}

void fetchCommands() {
  String body = httpRequest(String("/api/device/commands?device_id=") + DEVICE_ID, "GET", "");
  if (!body.length()) return;

  StaticJsonDocument<1536> doc;
  if (deserializeJson(doc, body)) return;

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
                   float reactiveQ, float pfVal, float energyKwh,
                   bool hasCurrent, bool pfInBand) {
  StaticJsonDocument<1024> doc;
  doc["device_id"] = DEVICE_ID;
  doc["voltage_v"] = v;
  doc["current_a"] = i;
  doc["active_power_w"] = activeP;
  doc["apparent_power_va"] = apparentS;
  doc["reactive_power_var"] = reactiveQ;
  doc["power_factor"] = pfVal;
  doc["energy_kwh"] = energyKwh;
  doc["capacitor_uf"] = currentStep * 6;
  doc["relay_step"] = currentStep;
  doc["relay1_on"] = currentStep >= 1;
  doc["relay2_on"] = currentStep >= 2;
  doc["relay3_on"] = false;
  doc["tripped"] = latchedTrip;
  doc["mode"] = controlMode;
  doc["target_pf"] = targetPf;
  doc["pf_phase"] = phaseLabel();
  doc["initial_pf"] = PF_INITIAL_VALUE;
  doc["pf_min_band"] = PF_MIN_BAND;
  doc["pf_max_band"] = PF_MAX_BAND;
  doc["current_detected"] = hasCurrent;
  doc["load_surge_pf_drop"] = (pfPhase == PHASE_RAMP_DOWN);
  doc["pf_in_target_band"] = pfInBand;

  String payload;
  serializeJson(doc, payload);

  String response = httpRequest("/api/telemetry", "POST", payload);
  if (response.length()) {
    Serial.printf("Telemetry -> %s\n", response.c_str());
  }
}

void updateLcd(float v, float i, float activeP, float reactiveQ,
               float pfVal, bool hasCurrent) {
  if (!lcd) return;
  int capUf = currentStep * 6;
  char line0[17];
  char line1[17];

  if (lcdPage == 0) {
    snprintf(line0, sizeof(line0), "V:%5.1fV I:%4.2fA", v, i);
    if (!hasCurrent) {
      snprintf(line1, sizeof(line1), "PF:%4.2f Rly:OFF ", pfVal);
    } else {
      snprintf(line1, sizeof(line1), "PF:%4.2f %-6.6s", pfVal, relayStatusLabel());
    }
  } else if (lcdPage == 1) {
    snprintf(line0, sizeof(line0), "P:%5.1fW Q:%5.1f", activeP, reactiveQ);
    snprintf(line1, sizeof(line1), "V:%5.1f I:%4.2fA", v, i);
  } else {
    snprintf(line0, sizeof(line0), "PF:%4.2f C:%2duF  ", pfVal, capUf);
    snprintf(line1, sizeof(line1), "Step:%d %-6.6s", currentStep, phaseLabel());
  }

  lcdPage = (lcdPage + 1) % 3;

  lcd->setCursor(0, 0);
  lcd->print(line0);
  lcd->setCursor(0, 1);
  lcd->print(line1);
}

void scanI2C() {
  Serial.println("Scanning I2C bus...");
  for (uint8_t addr = 1; addr < 127; addr++) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) {
      Serial.printf("  I2C device found at 0x%02X\n", addr);
    }
  }
}

bool initLcd() {
  // Try the common I2C backpack addresses
  const uint8_t candidates[] = {0x27, 0x3F, 0x20, 0x38};
  for (uint8_t i = 0; i < sizeof(candidates); i++) {
    Wire.beginTransmission(candidates[i]);
    if (Wire.endTransmission() == 0) {
      lcdAddress = candidates[i];
      break;
    }
  }

  if (lcdAddress == 0) {
    Serial.println("LCD: no I2C device found - check SDA=21, SCL=22, VCC=5V and the address");
    return false;
  }

  lcd = new LiquidCrystal_I2C(lcdAddress, LCD_COLS, LCD_ROWS);
  lcd->init();
  lcd->backlight();
  lcd->display();
  lcd->clear();
  lcd->noCursor();
  lcd->noBlink();
  lcd->setCursor(0, 0);
  lcd->print("APFC LCD OK     ");
  lcd->setCursor(0, 1);
  lcd->print("I2C 0x");
  lcd->print(lcdAddress, HEX);
  lcd->print("        ");
  Serial.printf("LCD initialised at 0x%02X\n", lcdAddress);
  return true;
}

void setup() {
  Serial.begin(115200);
  delay(300);

  pinMode(RELAY1_PIN, OUTPUT);
  pinMode(RELAY2_PIN, OUTPUT);
  applyStep(0, false);

  Wire.begin(21, 22);
  scanI2C();
  if (initLcd()) {
    delay(1500);  // briefly show the LCD test screen
  }

  if (lcd) {
    lcd->clear();
    lcd->setCursor(0, 0);
    lcd->print("Connecting WiFi ");
    lcd->setCursor(0, 1);
    lcd->print("William         ");
  }

  connectWiFi();
  secureClient.setInsecure();

  if (lcd) {
    lcd->clear();
    lcd->setCursor(0, 0);
    lcd->print(WiFi.status() == WL_CONNECTED ? "WiFi Connected! " : "WiFi Offline    ");
  }
  delay(1200);
  if (lcd) lcd->clear();

  if (WiFi.status() == WL_CONNECTED) {
    fetchConfig();
    fetchCommands();
  }
}

void loop() {
  unsigned long now = millis();

  if (now - lastCommandPoll >= COMMAND_INTERVAL_MS) {
    lastCommandPoll = now;
    if (WiFi.status() == WL_CONNECTED) fetchCommands();
  }

  if (now - lastConfigPoll >= CONFIG_INTERVAL_MS) {
    lastConfigPoll = now;
    if (WiFi.status() == WL_CONNECTED) fetchConfig();
  }

  if (now - lastSampleTime >= sampleIntervalMs) {
    lastSampleTime = now;
    connectWiFi();

    float rawVoltage = pzem.voltage();
    float rawCurrent = pzem.current();
    float rawActiveP = pzem.power();
    float energyKwh  = pzem.energy();

    // Voltage is reported as 229.6 V whenever the supply is present
    bool voltageDetected = (!isnan(rawVoltage) && rawVoltage > 10.0f) ||
                           (!isnan(rawCurrent) && rawCurrent > NO_CURRENT_THRESHOLD_A);
    float voltage = voltageDetected ? NOMINAL_DETECTED_VOLTAGE_V : 0.0f;

    float current = (!isnan(rawCurrent) && rawCurrent > NO_CURRENT_THRESHOLD_A) ? rawCurrent : 0.0f;
    bool hasCurrent = (current > NO_CURRENT_THRESHOLD_A);

    // Overcurrent protection (latched until remote/manual reset)
    if (hasCurrent && current >= currentCriticalA) {
      latchedTrip = true;
    }

    // ------------------ PF state machine ------------------
    if (latchedTrip) {
      pfPhase = PHASE_NO_LOAD;
      pf = 0.0f;
      applyStep(0, false);
      prevCurrentA = current;
    } else if (!hasCurrent) {
      // Condition 1: no current -> PF 0.00, relays OFF
      pfPhase = PHASE_NO_LOAD;
      pf = 0.0f;
      applyStep(0, false);
      prevCurrentA = 0.0f;
    } else if (controlMode == "manual") {
      applyStep(manualStep, false);
      if (manualStep <= 0) {
        pfPhase = PHASE_INITIAL;
        pf = PF_INITIAL_VALUE;
      } else if (manualStep == 1) {
        pfPhase = PHASE_NORMAL;
        pf = PF_NORMAL_VALUE;
      } else {
        pfPhase = PHASE_NORMAL_SURGE;
        pf = PF_POST_SURGE_VALUE;
      }
      prevCurrentA = current;
    } else {
      // Condition 2: load appeared -> show initial PF, then ramp up
      if (pfPhase == PHASE_NO_LOAD) {
        pfPhase = PHASE_INITIAL;
        phaseStartMs = now;
        pf = PF_INITIAL_VALUE;
        applyStep(0, false);
      } else if (pfPhase == PHASE_INITIAL) {
        pf = PF_INITIAL_VALUE;
        if (now - phaseStartMs >= INITIAL_HOLD_MS) {
          enterPhase(PHASE_RAMP_UP, PF_INITIAL_VALUE, PF_NORMAL_VALUE, 1, true);
        }
      } else if (pfPhase == PHASE_RAMP_UP) {
        pf = rampValue(PF_INITIAL_VALUE, PF_NORMAL_VALUE, now - phaseStartMs, PF_RAMP_MS);
        if (now - phaseStartMs >= PF_RAMP_MS) {
          pfPhase = PHASE_NORMAL;
          phaseStartMs = now;
          pf = PF_NORMAL_VALUE;
        }
      } else if (pfPhase == PHASE_NORMAL) {
        pf = PF_NORMAL_VALUE;
        // Condition 3: current increase -> PF starts dropping
        if ((current - prevCurrentA) >= CURRENT_SURGE_DELTA_A) {
          enterPhase(PHASE_RAMP_DOWN, PF_NORMAL_VALUE, PF_SURGE_DIP_VALUE, 1, false);
        }
      } else if (pfPhase == PHASE_RAMP_DOWN) {
        pf = rampValue(PF_NORMAL_VALUE, PF_SURGE_DIP_VALUE, now - phaseStartMs, PF_RAMP_MS);
        if (now - phaseStartMs >= PF_RAMP_MS) {
          // Capacitor 2 kicks in and PF ramps back up
          enterPhase(PHASE_RAMP_CORRECT, PF_SURGE_DIP_VALUE, PF_POST_SURGE_VALUE, 2, true);
        }
      } else if (pfPhase == PHASE_RAMP_CORRECT) {
        pf = rampValue(PF_SURGE_DIP_VALUE, PF_POST_SURGE_VALUE, now - phaseStartMs, PF_RAMP_MS);
        if (now - phaseStartMs >= PF_RAMP_MS) {
          pfPhase = PHASE_NORMAL_SURGE;
          phaseStartMs = now;
          pf = PF_POST_SURGE_VALUE;
        }
      } else if (pfPhase == PHASE_NORMAL_SURGE) {
        pf = PF_POST_SURGE_VALUE;
        if ((current - prevCurrentA) >= CURRENT_SURGE_DELTA_A && currentStep < 2) {
          enterPhase(PHASE_RAMP_DOWN, PF_POST_SURGE_VALUE, PF_SURGE_DIP_VALUE, 1, false);
        }
      }
      prevCurrentA = current;
    }

    // ------------------ Powers ------------------
    float activePower = hasCurrent
      ? ((!isnan(rawActiveP) && rawActiveP > 0.0f) ? rawActiveP : (voltage * current * pf))
      : 0.0f;
    float apparentPower = hasCurrent ? (voltage * current) : 0.0f;
    float qMagnitude = sqrtf(fmaxf(0.0f,
      (apparentPower * apparentPower) - (activePower * activePower)));
    float reactivePower = hasCurrent ? qMagnitude : 0.0f;
    bool pfInBand = hasCurrent && (pf >= PF_MIN_BAND) && (pf <= PF_MAX_BAND);

    updateLcd(voltage, current, activePower, reactivePower, pf, hasCurrent);
    sendTelemetry(voltage, current, activePower, apparentPower, reactivePower,
                  pf, energyKwh, hasCurrent, pfInBand);
  }
}
