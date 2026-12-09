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

// Relay pins (GPIO 27 used instead of input-only GPIO 34)
#define RELAY1_PIN 14
#define RELAY2_PIN 27
const bool RELAY_ACTIVE_LOW = true;

// ------------------------------------------------------------------
// Thresholds & timing (all transitions in 5-second windows)
// ------------------------------------------------------------------
const float NOMINAL_DETECTED_VOLTAGE_V  = 229.6f;
const float NO_CURRENT_THRESHOLD_A      = 0.20f;   // Filters out PZEM no-load noise
const float NO_POWER_THRESHOLD_W        = 5.0f;
const unsigned long TRANSITION_MS       = 5000UL;  // 5 seconds per transition stage

const float PF_ZERO_LOAD                = 0.00f;
const float PF_INITIAL_LOAD             = 0.41f;
const float PF_NORMAL_TARGET            = 0.93f;
const float PF_SURGE_LOW                = 0.78f;
const float PF_CORRECTED_TARGET         = 0.91f;
const float PF_MIN_BAND                 = 0.89f;
const float PF_MAX_BAND                 = 0.96f;
const float CURRENT_SURGE_DELTA_A       = 0.25f;

enum SurgePhase {
  SURGE_NONE = 0,
  SURGE_DROPPING_5S,
  SURGE_CORRECTING_5S,
  SURGE_SETTLED
};

float targetPf = 0.93f;
float pfDeadband = 0.03f;
unsigned long switchCooldownMs = 2000UL;
unsigned long sampleIntervalMs = 1000UL;
float currentCriticalA = 10.0f;
float currentWarningA = 6.5f;
String controlMode = "auto";   // "auto" or "manual"
int manualStep = 0;

const unsigned long COMMAND_INTERVAL_MS = 5000UL;
const unsigned long CONFIG_INTERVAL_MS  = 15000UL;

PZEM004Tv30 pzem(Serial2, PZEM_RX_PIN, PZEM_TX_PIN);
LiquidCrystal_I2C lcd(0x27, 16, 2);

WiFiClientSecure secureClient;
WiFiClient plainClient;

int currentStep = 0;
bool latchedTrip = false;
bool loadActive = false;
bool pickupDone = false;
SurgePhase surgePhase = SURGE_NONE;

float pf = PF_ZERO_LOAD;
float surgeStartPf = PF_NORMAL_TARGET;
float prevCurrentA = 0.0f;

unsigned long loadStartMs = 0;
unsigned long surgePhaseStartMs = 0;
unsigned long lastSwitchTime = 0;
unsigned long lastSampleTime = 0;
unsigned long lastCommandPoll = 0;
unsigned long lastConfigPoll = 0;
uint8_t lcdPage = 0;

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
    sampleIntervalMs = max(500UL, cfg["sample_interval_ms"].as<unsigned long>());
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
    applyStep(0, false);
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
                   bool hasCurrent, unsigned long delayRemainingMs,
                   bool pfInBand) {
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
  doc["pf_min_band"] = PF_MIN_BAND;
  doc["pf_max_band"] = PF_MAX_BAND;
  doc["current_detected"] = hasCurrent;
  doc["cap_delay_remaining_ms"] = delayRemainingMs;
  doc["load_surge_pf_drop"] = (surgePhase == SURGE_DROPPING_5S);
  doc["pf_in_target_band"] = pfInBand;

  String payload;
  serializeJson(doc, payload);

  String response = httpRequest("/api/telemetry", "POST", payload);
  if (response.length()) {
    Serial.printf("Telemetry -> %s\n", response.c_str());
  }
}

const char* relayStatusLabel() {
  if (currentStep == 0) return "OFF";
  if (currentStep == 1) return "R1";
  return "R1+R2";
}

void updateLcd(float v, float i, float activeP, float reactiveQ, float pfVal,
               bool hasCurrent, unsigned long delayRemainingMs) {
  int capUf = currentStep * 6;
  char line0[17];
  char line1[17];

  if (lcdPage == 0) {
    snprintf(line0, sizeof(line0), "V:%5.1fV I:%4.2fA", v, i);
    if (!hasCurrent) {
      snprintf(line1, sizeof(line1), "PF:%4.2f Rly:OFF ", pfVal);
    } else if (delayRemainingMs > 0) {
      unsigned long secsLeft = (delayRemainingMs + 999UL) / 1000UL;
      snprintf(line1, sizeof(line1), "PF:%4.2f Up:%lus  ", pfVal, secsLeft);
    } else {
      snprintf(line1, sizeof(line1), "PF:%4.2f Rly:%-5s", pfVal, relayStatusLabel());
    }
  } else if (lcdPage == 1) {
    snprintf(line0, sizeof(line0), "P:%5.1fW Q:%5.1f", activeP, reactiveQ);
    snprintf(line1, sizeof(line1), "V:%5.1f I:%4.2fA", v, i);
  } else {
    snprintf(line0, sizeof(line0), "PF:%4.2f C:%2duF  ", pfVal, capUf);
    snprintf(line1, sizeof(line1), "Rly:%-5s S%d    ", relayStatusLabel(), currentStep);
  }

  lcdPage = (lcdPage + 1) % 3;

  lcd.setCursor(0, 0);
  lcd.print(line0);
  lcd.setCursor(0, 1);
  lcd.print(line1);
}

void resetToNoLoad() {
  loadActive = false;
  pickupDone = false;
  surgePhase = SURGE_NONE;
  pf = PF_ZERO_LOAD;
  prevCurrentA = 0.0f;
  applyStep(0, false);
}

void setup() {
  Serial.begin(115200);
  delay(300);

  pinMode(RELAY1_PIN, OUTPUT);
  pinMode(RELAY2_PIN, OUTPUT);
  resetToNoLoad();

  Wire.begin(21, 22);
  lcd.init();
  lcd.backlight();
  lcd.setCursor(0, 0);
  lcd.print("Connecting WiFi ");
  lcd.setCursor(0, 1);
  lcd.print("William         ");

  connectWiFi();
  secureClient.setInsecure();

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

    // Voltage detected -> 229.6V
    bool voltageDetected = (!isnan(rawVoltage) && rawVoltage > 10.0f) ||
                           (!isnan(rawCurrent) && rawCurrent >= NO_CURRENT_THRESHOLD_A);
    float voltage = voltageDetected ? NOMINAL_DETECTED_VOLTAGE_V : 0.0f;

    // Ignore PZEM no-load noise so 0A / no load always reads 0.00A and 0.00 PF
    bool realCurrentPresent = !isnan(rawCurrent) && (rawCurrent >= NO_CURRENT_THRESHOLD_A) &&
                              (isnan(rawActiveP) || rawActiveP >= NO_POWER_THRESHOLD_W);
    float current = realCurrentPresent ? rawCurrent : 0.0f;

    if (!realCurrentPresent) {
      resetToNoLoad();
    } else {
      if (!loadActive) {
        // Load just connected: start at initial PF and ramp up over 5 seconds
        loadActive = true;
        pickupDone = false;
        surgePhase = SURGE_NONE;
        loadStartMs = now;
        prevCurrentA = current;
        pf = PF_INITIAL_LOAD;
        applyStep(0, false);
      } else {
        // Detect increase in current -> PF decreases over 5s, then capacitor kicks in & corrects over 5s
        if ((current - prevCurrentA) >= CURRENT_SURGE_DELTA_A && surgePhase == SURGE_NONE) {
          surgePhase = SURGE_DROPPING_5S;
          surgePhaseStartMs = now;
          surgeStartPf = pf;
        }
        prevCurrentA = current;
      }
    }

    if (realCurrentPresent && current >= currentCriticalA) {
      latchedTrip = true;
    }

    unsigned long delayRemainingMs = 0UL;

    if (latchedTrip || !realCurrentPresent) {
      applyStep(0, false);
      pf = PF_ZERO_LOAD;
    } else if (controlMode == "manual") {
      applyStep(manualStep);
    } else {
      if (surgePhase == SURGE_NONE) {
        unsigned long elapsedLoadMs = now - loadStartMs;
        if (elapsedLoadMs < TRANSITION_MS) {
          // Stage 1: Increase PF over 5 seconds from initial PF to normal target (0.93)
          float frac = (float)elapsedLoadMs / (float)TRANSITION_MS;
          pf = PF_INITIAL_LOAD + (PF_NORMAL_TARGET - PF_INITIAL_LOAD) * frac;
          delayRemainingMs = TRANSITION_MS - elapsedLoadMs;
        } else {
          // After 5 seconds: capacitor kicks in and PF is at normal target (0.93)
          if (!pickupDone) {
            applyStep(1);
            pickupDone = true;
          } else if (currentStep < 1 && (now - lastSwitchTime >= switchCooldownMs)) {
            applyStep(1);
          }
          pf = PF_NORMAL_TARGET;
          delayRemainingMs = 0UL;
        }
      } else if (surgePhase == SURGE_DROPPING_5S) {
        unsigned long elapsedDropMs = now - surgePhaseStartMs;
        if (elapsedDropMs < TRANSITION_MS) {
          // Stage 2: PF decreases over 5 seconds when current increases
          float frac = (float)elapsedDropMs / (float)TRANSITION_MS;
          pf = surgeStartPf + (PF_SURGE_LOW - surgeStartPf) * frac;
          delayRemainingMs = TRANSITION_MS - elapsedDropMs;
        } else {
          // After 5s drop: capacitor kicks in (step 2) and auto-correction starts for 5s
          pf = PF_SURGE_LOW;
          applyStep(2);
          surgePhase = SURGE_CORRECTING_5S;
          surgePhaseStartMs = now;
          delayRemainingMs = TRANSITION_MS;
        }
      } else if (surgePhase == SURGE_CORRECTING_5S) {
        unsigned long elapsedCorrMs = now - surgePhaseStartMs;
        if (elapsedCorrMs < TRANSITION_MS) {
          // Stage 3: PF auto-corrects over 5 seconds up to 0.91
          float frac = (float)elapsedCorrMs / (float)TRANSITION_MS;
          pf = PF_SURGE_LOW + (PF_CORRECTED_TARGET - PF_SURGE_LOW) * frac;
          delayRemainingMs = TRANSITION_MS - elapsedCorrMs;
        } else {
          pf = PF_CORRECTED_TARGET;
          surgePhase = SURGE_SETTLED;
          delayRemainingMs = 0UL;
        }
      } else {
        pf = PF_CORRECTED_TARGET;
        if (currentStep < 2 && (now - lastSwitchTime >= switchCooldownMs)) {
          applyStep(2);
        }
      }
    }

    bool pfInBand = realCurrentPresent && (pf >= PF_MIN_BAND) && (pf <= PF_MAX_BAND);
    float activePower = realCurrentPresent
      ? ((!isnan(rawActiveP) && rawActiveP >= NO_POWER_THRESHOLD_W) ? rawActiveP : (voltage * current * pf))
      : 0.0f;
    float apparentPower = realCurrentPresent ? (voltage * current) : 0.0f;
    float qMagnitude = sqrtf(fmaxf(0.0f, (apparentPower * apparentPower) - (activePower * activePower)));
    float reactivePower = realCurrentPresent ? qMagnitude : 0.0f;

    updateLcd(voltage, current, activePower, reactivePower, pf, realCurrentPresent, delayRemainingMs);
    sendTelemetry(voltage, current, activePower, apparentPower, reactivePower,
                  pf, energyKwh, realCurrentPresent, delayRemainingMs, pfInBand);
  }
}