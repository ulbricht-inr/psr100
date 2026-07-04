#pragma once

// Copy this file to include/config.h and fill in local credentials.

#define WIFI_SSID "your-wifi"
#define WIFI_PASSWORD "your-wifi-password"

#define MQTT_HOST "mqtt.local"
#define MQTT_PORT 1883
#define MQTT_USER ""
#define MQTT_PASSWORD ""

#define PSR100_RING_MAC "AA:BB:CC:DD:EE:FF"
#define PSR100_SESSION_TOKEN "CHANGE_ME"

#define LOCAL_TZ "CET-1CEST,M3.5.0,M10.5.0/3"
#define HA_DISCOVERY_PREFIX "homeassistant"
#define MQTT_BASE_TOPIC "psr100/owner_ring"

#define SYNC_INTERVAL_MS (60UL * 60UL * 1000UL)
#define NIGHT_SYNC_INTERVAL_MS (10UL * 60UL * 1000UL)
#define ERROR_SYNC_INTERVAL_MS (10UL * 60UL * 1000UL)
#define ACTIVE_SYNC_INTERVAL_MS (1UL * 1000UL)
#define NIGHT_START_HOUR 22
#define NIGHT_END_HOUR 8
#define BLE_SCAN_SECONDS 20
#define BLE_WRITE_DELAY_MS 35
#define BLE_POST_WRITE_LISTEN_MS 35000

// Waveshare ESP32-C3-Zero onboard WS2812 RGB LED.
#define STATUS_LED_PIN 10
#define STATUS_LED_COUNT 1
