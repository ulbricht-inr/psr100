#include <Arduino.h>
#include <WiFi.h>
#include <PubSubClient.h>
#include <NimBLEDevice.h>
#include <Adafruit_NeoPixel.h>
#include <map>
#include <vector>
#include <time.h>
#include <math.h>
#include <strings.h>
#include "nimble/nimble/host/include/host/ble_gatt.h"

#if __has_include("config.h")
#include "config.h"
#else
#include "config.example.h"
#endif

#ifndef STATUS_LED_PIN
#define STATUS_LED_PIN 10
#endif

#ifndef STATUS_LED_COUNT
#define STATUS_LED_COUNT 1
#endif

#ifndef NIGHT_SYNC_INTERVAL_MS
#define NIGHT_SYNC_INTERVAL_MS (10UL * 60UL * 1000UL)
#endif

#ifndef NIGHT_START_HOUR
#define NIGHT_START_HOUR 22
#endif

#ifndef NIGHT_END_HOUR
#define NIGHT_END_HOUR 8
#endif

#ifndef ERROR_SYNC_INTERVAL_MS
#define ERROR_SYNC_INTERVAL_MS (10UL * 60UL * 1000UL)
#endif

#ifndef ACTIVE_SYNC_INTERVAL_MS
#define ACTIVE_SYNC_INTERVAL_MS (1UL * 1000UL)
#endif

namespace {

constexpr char APP_SERVICE_UUID[] = "1ae60a97-a048-b38d-c9c3-ea4ca0b8da4c";
constexpr char APP_WRITE_UUID[] = "1ae60a97-a048-b38d-c9c3-ea4ca1b8da4c";
constexpr char APP_NOTIFY_UUID[] = "1ae60a97-a048-b38d-c9c3-ea4ca2b8da4c";

constexpr char FE59_SERVICE_UUID[] = "0000fe59-0000-1000-8000-00805f9b34fb";
constexpr char FE59_WRITE_UUID[] = "8ec90002-f315-4f60-9fb8-838830daea50";
constexpr char FE59_NOTIFY_UUID[] = "00000003-0000-1000-8000-00805f9b34fb";
constexpr char BATTERY_SERVICE_UUID[] = "0000180f-0000-1000-8000-00805f9b34fb";
constexpr char BATTERY_LEVEL_UUID[] = "00002a19-0000-1000-8000-00805f9b34fb";
constexpr uint16_t APP_WRITE_HANDLE = 0x0020;
constexpr uint16_t APP_NOTIFY_HANDLE = 0x0022;
constexpr uint16_t APP_NOTIFY_CCCD_HANDLE = 0x0023;

WiFiClient wifi_client;
PubSubClient mqtt(wifi_client);
Adafruit_NeoPixel status_led(STATUS_LED_COUNT, STATUS_LED_PIN, NEO_GRB + NEO_KHZ800);

NimBLEAdvertisedDevice *target_device = nullptr;
NimBLEClient *ble_client = nullptr;
NimBLERemoteCharacteristic *write_char = nullptr;
NimBLERemoteCharacteristic *notify_char = nullptr;

unsigned long next_sync_at = 15000;
bool sync_requested = false;
bool active_poll_enabled = false;
int last_reset_yday = -1;
uint32_t notify_count = 0;
uint32_t ba_frame_count = 0;
uint32_t ba31_count = 0;
uint32_t ba71_count = 0;
uint32_t decoded_metric_count = 0;
uint32_t write_ok_count = 0;
uint32_t write_fail_count = 0;
String last_ba_frame = "";
String channel_profile = "";
uint16_t active_write_handle = 0;
uint16_t active_notify_handle = 0;
int cccd_write_rc = 9999;

struct FragmentKey {
  uint16_t seq;
  uint8_t cmd;
  uint8_t sub;

  bool operator<(const FragmentKey &other) const {
    if (seq != other.seq) return seq < other.seq;
    if (cmd != other.cmd) return cmd < other.cmd;
    return sub < other.sub;
  }
};

std::map<FragmentKey, std::vector<uint8_t>> pending_fragments;

void led(uint8_t r, uint8_t g, uint8_t b) {
  status_led.setPixelColor(0, status_led.Color(r, g, b));
  status_led.show();
}

void led_off() {
  led(0, 0, 0);
}

void blink(uint8_t r, uint8_t g, uint8_t b, int count = 1, int ms = 80) {
  for (int i = 0; i < count; i++) {
    led(r, g, b);
    delay(ms);
    led_off();
    delay(ms);
  }
}

bool is_night_now() {
  time_t now = time(nullptr);
  if (now < 1700000000) return false;
  struct tm tm {};
  localtime_r(&now, &tm);
  int hour = tm.tm_hour;
  if (NIGHT_START_HOUR == NIGHT_END_HOUR) return true;
  if (NIGHT_START_HOUR < NIGHT_END_HOUR) {
    return hour >= NIGHT_START_HOUR && hour < NIGHT_END_HOUR;
  }
  return hour >= NIGHT_START_HOUR || hour < NIGHT_END_HOUR;
}

unsigned long current_sync_interval_ms() {
  if (active_poll_enabled) return ACTIVE_SYNC_INTERVAL_MS;
  return is_night_now() ? NIGHT_SYNC_INTERVAL_MS : SYNC_INTERVAL_MS;
}

String current_iso_time() {
  time_t now = time(nullptr);
  if (now < 1700000000) return "undated";
  struct tm tm {};
  localtime_r(&now, &tm);
  char buf[24];
  snprintf(buf, sizeof(buf), "%04u-%02u-%02uT%02u:%02u:%02u",
           unsigned(tm.tm_year + 1900),
           unsigned(tm.tm_mon + 1),
           unsigned(tm.tm_mday),
           unsigned(tm.tm_hour),
           unsigned(tm.tm_min),
           unsigned(tm.tm_sec));
  return String(buf);
}

uint16_t be16(const uint8_t *p) {
  return (uint16_t(p[0]) << 8) | uint16_t(p[1]);
}

uint16_t crc16_ccitt_false(const std::vector<uint8_t> &data) {
  uint16_t crc = 0xFFFF;
  for (uint8_t b : data) {
    crc ^= uint16_t(b) << 8;
    for (int i = 0; i < 8; i++) {
      crc = (crc & 0x8000) ? uint16_t((crc << 1) ^ 0x1021) : uint16_t(crc << 1);
    }
  }
  return crc;
}

std::vector<uint8_t> hex_to_bytes(const char *hex) {
  std::vector<uint8_t> out;
  while (*hex) {
    while (*hex == ' ' || *hex == ':' || *hex == '\n' || *hex == '\t') hex++;
    if (!*hex) break;
    char buf[3] = {hex[0], hex[1], 0};
    out.push_back(uint8_t(strtoul(buf, nullptr, 16)));
    hex += 2;
  }
  return out;
}

std::vector<uint8_t> make_ba_frame(uint8_t kind, uint16_t seq, const std::vector<uint8_t> &payload) {
  std::vector<uint8_t> out;
  uint16_t crc = crc16_ccitt_false(payload);
  out.reserve(8 + payload.size());
  out.push_back(0xBA);
  out.push_back(kind);
  out.push_back((payload.size() >> 8) & 0xFF);
  out.push_back(payload.size() & 0xFF);
  out.push_back((crc >> 8) & 0xFF);
  out.push_back(crc & 0xFF);
  out.push_back((seq >> 8) & 0xFF);
  out.push_back(seq & 0xFF);
  out.insert(out.end(), payload.begin(), payload.end());
  return out;
}

std::vector<uint8_t> make_ba21(uint16_t seq, const std::vector<uint8_t> &payload) {
  return make_ba_frame(0x21, seq, payload);
}

void append_hex(std::vector<uint8_t> &dst, const char *hex) {
  auto part = hex_to_bytes(hex);
  dst.insert(dst.end(), part.begin(), part.end());
}

std::vector<uint8_t> ring_time(time_t t) {
  struct tm tm {};
  localtime_r(&t, &tm);
  return {
      uint8_t((tm.tm_year + 1900) % 100),
      uint8_t(tm.tm_mon + 1),
      uint8_t(tm.tm_mday),
      uint8_t(tm.tm_hour),
      uint8_t(tm.tm_min),
      uint8_t(tm.tm_sec),
  };
}

std::vector<std::vector<uint8_t>> build_history_script() {
  time_t now = time(nullptr);
  if (now < 1700000000) now = 1782940000;  // Fallback if SNTP is not ready.
  now -= 3 * 60;
  time_t yesterday = now - 24 * 60 * 60;
  auto today = ring_time(now);
  auto prev = ring_time(yesterday);

  std::vector<std::vector<uint8_t>> writes;

  // Exact CF token-open frame that worked during the RPi/app-state-machine work.
  writes.push_back(hex_to_bytes("ba20001200a40003830001000d41304435384637303242374501"));

  auto token = std::string(PSR100_SESSION_TOKEN);
  std::vector<uint8_t> token_close = hex_to_bytes("04004400");
  token_close.push_back(uint8_t(token.size() + 1));
  token_close.insert(token_close.end(), token.begin(), token.end());
  token_close.push_back(0x00);
  writes.push_back(make_ba21(0x0004, token_close));

  writes.push_back(hex_to_bytes("ba210005482200050200400000"));
  writes.push_back(hex_to_bytes("ba21000524fe00060100140000"));
  writes.push_back(hex_to_bytes("ba210005965e00070100120000"));

  std::vector<uint8_t> set_time = hex_to_bytes("0200200008");
  set_time.insert(set_time.end(), today.begin(), today.end());
  append_hex(set_time, "0014");
  writes.push_back(make_ba21(0x0008, set_time));

  writes.push_back(hex_to_bytes("ba2100059118000902002d0000"));
  writes.push_back(hex_to_bytes("ba210009f98e000a02002700040400ff01"));
  writes.push_back(hex_to_bytes("ba210007551c000b02000100020000"));
  writes.push_back(hex_to_bytes("ba2100067c90000c020004000100"));
  writes.push_back(make_ba21(0x000D, hex_to_bytes("02002300080126be6e581b0000")));
  writes.push_back(make_ba21(0x000E, hex_to_bytes("02003400024f7c")));
  writes.push_back(hex_to_bytes("ba210015f74a000f0200220010581b00005e01000088130000e0010000"));
  writes.push_back(hex_to_bytes("ba210005c848001002002e0000"));
  writes.push_back(hex_to_bytes("ba210005036100110400600000"));
  writes.push_back(hex_to_bytes("ba21000585a700120400400000"));

  struct Selector {
    uint16_t seq;
    uint8_t selector;
    bool previous_day;
  };
  const Selector selectors[] = {
      {0x0013, 0x01, true}, {0x0015, 0x0D, false}, {0x0016, 0x0E, false},
      {0x0017, 0x03, false}, {0x0018, 0x02, false}, {0x0019, 0x07, false},
      {0x001A, 0x08, false}, {0x001B, 0x0A, true}, {0x001C, 0x0F, false},
      {0x001D, 0x0B, false}, {0x001E, 0x0C, false}, {0x001F, 0x04, false},
  };

  writes.push_back(make_ba21(0x0014, hex_to_bytes("0a00a6000103")));
  for (const auto &sel : selectors) {
    std::vector<uint8_t> p = hex_to_bytes("0a00a0000800");
    p[5] = sel.selector;
    auto stamp = sel.previous_day ? prev : today;
    p.insert(p.end(), stamp.begin(), stamp.end());
    p.push_back(0x01);
    writes.push_back(make_ba21(sel.seq, p));
  }
  writes.push_back(make_ba21(0x0020, hex_to_bytes("0100120000")));
  return writes;
}

String iso_sample(uint8_t yy, uint8_t mo, uint8_t dd, uint8_t hh, uint8_t mi, uint8_t ss) {
  char buf[24];
  snprintf(buf, sizeof(buf), "20%02u-%02u-%02uT%02u:%02u:%02u", yy, mo, dd, hh, mi, ss);
  return String(buf);
}

bool valid_time_record(const uint8_t *r) {
  return r[0] >= 20 && r[0] <= 40 && r[1] >= 1 && r[1] <= 12 && r[2] >= 1 && r[2] <= 31 &&
         r[3] <= 23 && r[4] <= 59 && r[5] <= 59;
}

void mqtt_publish(const String &topic, const String &payload, bool retain = false) {
  if (!mqtt.connected()) return;
  mqtt.publish(topic.c_str(), payload.c_str(), retain);
}

String state_topic(const char *metric) {
  return String(MQTT_BASE_TOPIC) + "/" + metric + "/state";
}

String attr_topic(const char *metric) {
  return String(MQTT_BASE_TOPIC) + "/" + metric + "/attr";
}

void publish_metric(const char *metric, float value, const char *unit, const String &sample_time, const char *source) {
  decoded_metric_count++;
  char value_buf[24];
  if (fabs(value - roundf(value)) < 0.001f) {
    snprintf(value_buf, sizeof(value_buf), "%.0f", value);
  } else {
    snprintf(value_buf, sizeof(value_buf), "%.3f", value);
  }
  mqtt_publish(state_topic(metric), value_buf, true);

  String attr = "{\"sample_time\":\"" + sample_time + "\",\"source\":\"" + source + "\"}";
  mqtt_publish(attr_topic(metric), attr, true);

  String event = "{\"metric\":\"" + String(metric) + "\",\"value\":" + value_buf +
                 ",\"unit\":\"" + String(unit) + "\",\"sample_time\":\"" + sample_time +
                 "\",\"source\":\"" + source + "\"}";
  mqtt_publish(String(MQTT_BASE_TOPIC) + "/event", event, false);
}

void reset_daily_counters_if_needed() {
  time_t now = time(nullptr);
  if (now < 1700000000) return;
  struct tm tm {};
  localtime_r(&now, &tm);
  if (last_reset_yday < 0) {
    last_reset_yday = tm.tm_yday;
    return;
  }
  if (tm.tm_yday == last_reset_yday) return;
  last_reset_yday = tm.tm_yday;
  String ts = current_iso_time();
  publish_metric("steps", 0, "steps", ts, "daily_reset");
  publish_metric("kcal", 0, "kcal", ts, "daily_reset");
  publish_metric("distance", 0, "km", ts, "daily_reset");
}

void publish_battery_level() {
  if (!ble_client || !ble_client->isConnected()) return;
  auto *service = ble_client->getService(BATTERY_SERVICE_UUID);
  if (!service) return;
  auto *battery_char = service->getCharacteristic(BATTERY_LEVEL_UUID);
  if (!battery_char || !battery_char->canRead()) return;
  uint8_t battery = battery_char->readValue<uint8_t>();
  if (battery <= 100) {
    publish_metric("battery", battery, "%", "undated", "battery_service");
  }
}

float f32be(const std::vector<uint8_t> &p, size_t off) {
  uint32_t raw = (uint32_t(p[off]) << 24) | (uint32_t(p[off + 1]) << 16) | (uint32_t(p[off + 2]) << 8) | p[off + 3];
  float v;
  memcpy(&v, &raw, sizeof(v));
  // ESP32 is little-endian; raw currently has BE byte order in integer form.
  uint8_t bytes[4] = {p[off + 3], p[off + 2], p[off + 1], p[off]};
  memcpy(&v, bytes, sizeof(v));
  return v;
}

void decode_timed_records(const char *metric, const char *unit, const std::vector<uint8_t> &payload, int record_size, int value_index) {
  int best_start = -1;
  int best_count = 0;
  for (int start = 0; start < record_size && start + record_size <= int(payload.size()); start++) {
    int count = 0;
    for (int off = start; off + record_size <= int(payload.size()); off += record_size) {
      if (valid_time_record(&payload[off])) count++;
    }
    if (count > best_count) {
      best_count = count;
      best_start = start;
    }
  }
  if (best_start < 0) return;
  for (int off = best_start; off + record_size <= int(payload.size()); off += record_size) {
    const uint8_t *r = &payload[off];
    if (!valid_time_record(r)) continue;
    publish_metric(metric, r[value_index], unit, iso_sample(r[0], r[1], r[2], r[3], r[4], r[5]), "history");
  }
}

void decode_mood_respiration(const std::vector<uint8_t> &payload) {
  int record_size = 8;
  for (int start = 0; start < record_size && start + record_size <= int(payload.size()); start++) {
    if (!valid_time_record(&payload[start])) continue;
    for (int off = start; off + record_size <= int(payload.size()); off += record_size) {
      const uint8_t *r = &payload[off];
      if (!valid_time_record(r)) continue;
      String ts = iso_sample(r[0], r[1], r[2], r[3], r[4], r[5]);
      publish_metric("mood", r[6], "", ts, "history");
      publish_metric("respiration_rate", r[7], "bpm", ts, "history");
    }
    return;
  }
}

void decode_inner(uint8_t cmd, uint8_t sub, const std::vector<uint8_t> &payload) {
  if (cmd != 0x0A) return;

  if (sub == 0xAC && payload.size() >= 12) {
    uint16_t steps = be16(payload.data() + 2);
    float kcal = f32be(payload, 4);
    float distance_km = f32be(payload, 8);
    String now = "undated";
    publish_metric("steps", steps, "steps", now, "compact");
    publish_metric("kcal", kcal, "kcal", now, "compact");
    publish_metric("distance", distance_km, "km", now, "compact");
    return;
  }

  switch (sub) {
    case 0xA4: decode_timed_records("heart_rate", "bpm", payload, 7, 6); break;
    case 0xAF: decode_timed_records("spo2", "%", payload, 7, 6); break;
    case 0xBD: decode_timed_records("stress", "", payload, 7, 6); break;
    case 0xC5: decode_mood_respiration(payload); break;
    case 0xC6: decode_timed_records("fatigue", "", payload, 7, 6); break;
    case 0xC9: decode_timed_records("hrv", "ms", payload, 7, 6); break;
    default: break;
  }
}

void handle_ba_frame(const uint8_t *data, size_t len) {
  if (len < 13 || data[0] != 0xBA) return;
  uint8_t kind = data[1];
  ba_frame_count++;
  if (kind == 0x31) ba31_count++;
  if (kind == 0x71) ba71_count++;
  uint16_t seq = be16(data + 6);
  uint8_t cmd = data[8];
  uint8_t sub = data[10];
  uint16_t plen = be16(data + 11);
  if (13 + plen > len) plen = len - 13;
  char frame_buf[96];
  snprintf(frame_buf, sizeof(frame_buf), "kind=0x%02x seq=0x%04x cmd=0x%02x sub=0x%02x plen=%u len=%u",
           kind, seq, cmd, sub, plen, unsigned(len));
  last_ba_frame = frame_buf;
  Serial.println(last_ba_frame);

  FragmentKey key{seq, cmd, sub};
  if (kind == 0x71) {
    auto &buf = pending_fragments[key];
    buf.insert(buf.end(), data + 13, data + 13 + plen);
    return;
  }

  std::vector<uint8_t> payload;
  auto it = pending_fragments.find(key);
  if (it != pending_fragments.end()) {
    payload.swap(it->second);
    pending_fragments.erase(it);
  }
  payload.insert(payload.end(), data + 13, data + 13 + plen);
  decode_inner(cmd, sub, payload);
}

void notify_callback(NimBLERemoteCharacteristic *, uint8_t *data, size_t length, bool) {
  notify_count++;
  handle_ba_frame(data, length);
}

void publish_discovery_sensor(const char *metric, const char *name, const char *unit, const char *icon, const char *state_class) {
  String topic = String(HA_DISCOVERY_PREFIX) + "/sensor/psr100_owner_" + metric + "/config";
  String payload = "{";
  payload += "\"name\":\"" + String(name) + "\",";
  payload += "\"unique_id\":\"psr100_owner_" + String(metric) + "\",";
  payload += "\"state_topic\":\"" + state_topic(metric) + "\",";
  payload += "\"json_attributes_topic\":\"" + attr_topic(metric) + "\",";
  if (strlen(unit)) payload += "\"unit_of_measurement\":\"" + String(unit) + "\",";
  if (strlen(icon)) payload += "\"icon\":\"" + String(icon) + "\",";
  if (strlen(state_class)) payload += "\"state_class\":\"" + String(state_class) + "\",";
  payload += "\"device\":{\"identifiers\":[\"psr100_owner_ring\"],\"name\":\"PSR100 Ring\",\"manufacturer\":\"PSR100/FunDo\"}";
  payload += "}";
  mqtt_publish(topic, payload, true);
}

void publish_discovery_button(const char *object_id, const char *name, const char *icon, const char *command_topic, const char *payload_press) {
  String topic = String(HA_DISCOVERY_PREFIX) + "/button/psr100_owner_" + object_id + "/config";
  String payload = "{";
  payload += "\"name\":\"" + String(name) + "\",";
  payload += "\"unique_id\":\"psr100_owner_" + String(object_id) + "\",";
  payload += "\"command_topic\":\"" + String(command_topic) + "\",";
  payload += "\"payload_press\":\"" + String(payload_press) + "\",";
  if (strlen(icon)) payload += "\"icon\":\"" + String(icon) + "\",";
  payload += "\"device\":{\"identifiers\":[\"psr100_owner_ring\"],\"name\":\"PSR100 Ring\",\"manufacturer\":\"PSR100/FunDo\"}";
  payload += "}";
  mqtt_publish(topic, payload, true);
}

void publish_discovery() {
  publish_discovery_sensor("heart_rate", "PSR100 Heart Rate", "bpm", "mdi:heart-pulse", "measurement");
  publish_discovery_sensor("spo2", "PSR100 SpO2", "%", "mdi:water-percent", "measurement");
  publish_discovery_sensor("hrv", "PSR100 HRV", "ms", "mdi:heart-cog", "measurement");
  publish_discovery_sensor("stress", "PSR100 Stress", "", "mdi:brain", "measurement");
  publish_discovery_sensor("mood", "PSR100 Mood", "", "mdi:emoticon-outline", "measurement");
  publish_discovery_sensor("respiration_rate", "PSR100 Respiration", "bpm", "mdi:lungs", "measurement");
  publish_discovery_sensor("fatigue", "PSR100 Fatigue", "", "mdi:sleep", "measurement");
  publish_discovery_sensor("steps", "PSR100 Steps", "steps", "mdi:shoe-print", "measurement");
  publish_discovery_sensor("kcal", "PSR100 Calories", "kcal", "mdi:fire", "measurement");
  publish_discovery_sensor("distance", "PSR100 Distance", "km", "mdi:map-marker-distance", "measurement");
  publish_discovery_sensor("battery", "PSR100 Battery", "%", "mdi:battery", "measurement");
  publish_discovery_button("active_measurement", "PSR100 Active Measurement", "mdi:heart-flash", (String(MQTT_BASE_TOPIC) + "/cmd/sync").c_str(), "now");
}

void mqtt_callback(char *topic, uint8_t *payload, unsigned int length) {
  String t(topic);
  String body;
  for (unsigned int i = 0; i < length; i++) body += char(payload[i]);
  if (t == String(MQTT_BASE_TOPIC) + "/cmd/sync") {
    sync_requested = true;
  } else if (t == String(MQTT_BASE_TOPIC) + "/cmd/active/set") {
    body.trim();
    body.toUpperCase();
    active_poll_enabled = body == "ON" || body == "1" || body == "TRUE";
    mqtt_publish(String(MQTT_BASE_TOPIC) + "/active/state", active_poll_enabled ? "ON" : "OFF", true);
    mqtt_publish(String(MQTT_BASE_TOPIC) + "/status", active_poll_enabled ? "active_poll_on" : "active_poll_off", true);
    if (active_poll_enabled) {
      sync_requested = true;
    } else {
      next_sync_at = millis() + current_sync_interval_ms();
    }
  }
}

void ensure_wifi() {
  if (WiFi.status() == WL_CONNECTED) return;
  Serial.printf("WiFi connecting to %s\n", WIFI_SSID);
  led(64, 42, 0);
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.printf("\nWiFi connected ip=%s rssi=%d\n", WiFi.localIP().toString().c_str(), WiFi.RSSI());
  blink(0, 64, 0, 2);
}

void ensure_mqtt() {
  if (mqtt.connected()) return;
  Serial.printf("MQTT connecting to %s:%d user=%s\n", MQTT_HOST, MQTT_PORT, strlen(MQTT_USER) ? MQTT_USER : "(anonymous)");
  led(0, 0, 64);
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setCallback(mqtt_callback);
  while (!mqtt.connected()) {
    String client_id = "psr100-c3-" + String((uint32_t)ESP.getEfuseMac(), HEX);
    bool ok = strlen(MQTT_USER)
                  ? mqtt.connect(client_id.c_str(), MQTT_USER, MQTT_PASSWORD)
                  : mqtt.connect(client_id.c_str());
    if (!ok) {
      Serial.printf("MQTT failed state=%d\n", mqtt.state());
      blink(64, 0, 0, 2);
      led(0, 0, 64);
      delay(2000);
      continue;
    }
  }
  Serial.println("MQTT connected");
  mqtt.subscribe((String(MQTT_BASE_TOPIC) + "/cmd/sync").c_str());
  mqtt.subscribe((String(MQTT_BASE_TOPIC) + "/cmd/active/set").c_str());
  publish_discovery();
  mqtt_publish(String(MQTT_BASE_TOPIC) + "/active/state", active_poll_enabled ? "ON" : "OFF", true);
  mqtt_publish(String(MQTT_BASE_TOPIC) + "/status", "online", true);
  blink(0, 0, 64, 2);
}

class ScanCallbacks : public NimBLEAdvertisedDeviceCallbacks {
  void onResult(NimBLEAdvertisedDevice *advertised) override {
    if (strcasecmp(advertised->getAddress().toString().c_str(), PSR100_RING_MAC) == 0) {
      target_device = new NimBLEAdvertisedDevice(*advertised);
      NimBLEDevice::getScan()->stop();
    }
  }
};

bool find_ring() {
  if (target_device) {
    delete target_device;
    target_device = nullptr;
  }
  NimBLEScan *scan = NimBLEDevice::getScan();
  scan->setAdvertisedDeviceCallbacks(new ScanCallbacks(), true);
  scan->setActiveScan(true);
  Serial.println("BLE scan for ring");
  led(42, 0, 64);
  scan->start(BLE_SCAN_SECONDS, false);
  Serial.printf("BLE scan result=%s\n", target_device ? "found" : "not_found");
  return target_device != nullptr;
}

bool resolve_service(const char *service_uuid, const char *write_uuid, const char *notify_uuid) {
  auto *service = ble_client->getService(service_uuid);
  if (!service) return false;
  write_char = service->getCharacteristic(write_uuid);
  notify_char = service->getCharacteristic(notify_uuid);
  return write_char && notify_char;
}

bool resolve_app_handles() {
  ble_client->discoverAttributes();
  write_char = ble_client->getCharacteristic(APP_WRITE_HANDLE);
  notify_char = ble_client->getCharacteristic(APP_NOTIFY_HANDLE);
  if (write_char && notify_char) {
    channel_profile = "app_handles_0020_0022";
    active_write_handle = write_char->getHandle();
    active_notify_handle = notify_char->getHandle();
    return true;
  }
  return false;
}

bool connect_ring() {
  if (!find_ring()) {
    mqtt_publish(String(MQTT_BASE_TOPIC) + "/status", "ring_not_found", true);
    blink(64, 0, 0, 2);
    return false;
  }
  ble_client = NimBLEDevice::createClient();
  ble_client->setConnectTimeout(30);
  Serial.println("BLE connecting to ring");
  if (!ble_client->connect(target_device)) {
    Serial.println("BLE connect failed");
    mqtt_publish(String(MQTT_BASE_TOPIC) + "/status", "ble_connect_failed", true);
    NimBLEDevice::deleteClient(ble_client);
    ble_client = nullptr;
    blink(64, 0, 0, 3);
    return false;
  }
  ble_client->updateConnParams(24, 48, 0, 400);

  if (resolve_app_handles()) {
    Serial.println("Using app ATT handles 0x0020/0x0022");
  } else if (resolve_service(APP_SERVICE_UUID, APP_WRITE_UUID, APP_NOTIFY_UUID)) {
    channel_profile = "app_uuid";
    active_write_handle = write_char->getHandle();
    active_notify_handle = notify_char->getHandle();
    Serial.println("Using app UUID service");
  } else {
    Serial.println("App service unavailable, trying FE59");
    if (!resolve_service(FE59_SERVICE_UUID, FE59_WRITE_UUID, FE59_NOTIFY_UUID)) {
      Serial.println("No usable BLE service");
      mqtt_publish(String(MQTT_BASE_TOPIC) + "/status", "no_usable_ble_service", true);
      ble_client->disconnect();
      NimBLEDevice::deleteClient(ble_client);
      ble_client = nullptr;
      blink(64, 0, 0, 4);
      return false;
    }
    channel_profile = "fe59";
    active_write_handle = write_char->getHandle();
    active_notify_handle = notify_char->getHandle();
  }

  if (!notify_char->canNotify() || !notify_char->subscribe(true, notify_callback)) {
    Serial.println("Notify subscribe failed");
    mqtt_publish(String(MQTT_BASE_TOPIC) + "/status", "notify_subscribe_failed", true);
    ble_client->disconnect();
    NimBLEDevice::deleteClient(ble_client);
    ble_client = nullptr;
    blink(64, 0, 0, 5);
    return false;
  }
  if (channel_profile == "app_handles_0020_0022") {
    uint8_t cccd_enable[2] = {0x01, 0x00};
    cccd_write_rc = ble_gattc_write_flat(
        ble_client->getConnId(),
        APP_NOTIFY_CCCD_HANDLE,
        cccd_enable,
        sizeof(cccd_enable),
        nullptr,
        nullptr);
    Serial.printf("Explicit CCCD write handle=0x%04x rc=%d\n", APP_NOTIFY_CCCD_HANDLE, cccd_write_rc);
  }
  Serial.println("BLE connected and notifications enabled");
  mqtt_publish(String(MQTT_BASE_TOPIC) + "/status", "ring_connected", true);
  publish_battery_level();
  led(0, 64, 0);
  return true;
}

void disconnect_ring() {
  if (!ble_client) return;
  if (ble_client->isConnected()) ble_client->disconnect();
  NimBLEDevice::deleteClient(ble_client);
  ble_client = nullptr;
  write_char = nullptr;
  notify_char = nullptr;
  if (target_device) {
    delete target_device;
    target_device = nullptr;
  }
}

void run_sync() {
  Serial.println("Starting PSR100 sync");
  mqtt_publish(String(MQTT_BASE_TOPIC) + "/status", "sync_start", true);
  led(64, 0, 64);
  pending_fragments.clear();
  notify_count = 0;
  ba_frame_count = 0;
  ba31_count = 0;
  ba71_count = 0;
  decoded_metric_count = 0;
  write_ok_count = 0;
  write_fail_count = 0;
  last_ba_frame = "";
  channel_profile = "";
  active_write_handle = 0;
  active_notify_handle = 0;
  cccd_write_rc = 9999;
  if (!connect_ring()) {
    next_sync_at = millis() + ERROR_SYNC_INTERVAL_MS;
    mqtt_publish(String(MQTT_BASE_TOPIC) + "/next_sync_ms", String(ERROR_SYNC_INTERVAL_MS), true);
    return;
  }

  auto writes = build_history_script();
  for (auto &frame : writes) {
    if (!ble_client || !ble_client->isConnected()) break;
    bool ok = write_char->writeValue(frame.data(), frame.size(), false);
    if (ok) {
      write_ok_count++;
    } else {
      write_fail_count++;
    }
    Serial.printf("BLE write len=%u ok=%d\n", unsigned(frame.size()), ok ? 1 : 0);
    delay(BLE_WRITE_DELAY_MS);
  }
  unsigned long until = millis() + BLE_POST_WRITE_LISTEN_MS;
  while (millis() < until) {
    mqtt.loop();
    delay(20);
  }
  disconnect_ring();
  unsigned long interval = current_sync_interval_ms();
  next_sync_at = millis() + interval;
  String debug = "{\"n\":" + String(notify_count) +
                 ",\"ba\":" + String(ba_frame_count) +
                 ",\"b31\":" + String(ba31_count) +
                 ",\"b71\":" + String(ba71_count) +
                 ",\"dec\":" + String(decoded_metric_count) +
                 ",\"wok\":" + String(write_ok_count) +
                 ",\"wfail\":" + String(write_fail_count) +
                 ",\"cccd\":" + String(cccd_write_rc) +
                 ",\"ch\":\"" + channel_profile + "\"" +
                 ",\"wh\":\"0x" + String(active_write_handle, HEX) + "\"" +
                 ",\"nh\":\"0x" + String(active_notify_handle, HEX) + "\"}";
  mqtt_publish(String(MQTT_BASE_TOPIC) + "/debug/last_sync", debug, true);
  mqtt_publish(String(MQTT_BASE_TOPIC) + "/status", "sync_finished", true);
  mqtt_publish(String(MQTT_BASE_TOPIC) + "/next_sync_ms", String(interval), true);
  Serial.println("PSR100 sync finished");
  blink(0, 64, 0, 3);
}

}  // namespace

void setup() {
  Serial.begin(115200);
  delay(500);
  status_led.begin();
  status_led.setBrightness(32);
  blink(32, 32, 32, 2);
  Serial.println("PSR100 C3 collector boot");
  setenv("TZ", LOCAL_TZ, 1);
  tzset();
  ensure_wifi();
  configTime(0, 0, "pool.ntp.org", "time.nist.gov");
  ensure_mqtt();
  NimBLEDevice::init("psr100-c3");
  NimBLEDevice::setMTU(247);
  NimBLEDevice::setPower(ESP_PWR_LVL_P9);
}

void loop() {
  ensure_wifi();
  ensure_mqtt();
  mqtt.loop();
  reset_daily_counters_if_needed();

  if (sync_requested || long(millis() - next_sync_at) >= 0) {
    sync_requested = false;
    run_sync();
  }
  delay(50);
}
