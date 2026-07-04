# PSR100 ESP32-C3 Ring Collector

Experimental standalone collector for an ESP32-C3 Zero. It connects to the PSR100
ring over BLE, sends the app-like history query sequence, decodes known history
frames, and forwards data to Home Assistant via MQTT.

## Build

1. Install PlatformIO.
2. Copy `include/config.example.h` to `include/config.h`.
3. Fill Wi-Fi, MQTT, ring MAC and session token.
4. Build/flash:

```bash
cd esp32_c3_psr100
pio run -e esp32-c3-zero -t upload
pio device monitor -b 115200
```

## MQTT Topics

The firmware publishes Home Assistant MQTT discovery for current/latest sensors:

- heart rate
- SpO2
- HRV
- stress
- mood
- respiration rate
- fatigue
- steps
- kcal
- distance
- battery

It also listens to:

```text
psr100/owner_ring/cmd/sync
psr100/owner_ring/cmd/active/set
```

`cmd/sync` triggers one immediate history sync. `cmd/active/set` accepts `ON` or
`OFF`; active polling is intentionally aggressive and can reduce battery life.

It also publishes every decoded history record to:

```text
psr100/owner_ring/event
```

Example event:

```json
{"metric":"heart_rate","value":89,"unit":"bpm","sample_time":"2026-07-01T23:17:54","source":"history"}
```

Home Assistant's normal MQTT sensors record the publish time, not `sample_time`.
For truly backfilled continuous graphs, consume `psr100/owner_ring/event` with a
small HA-side importer or InfluxDB writer. The current/latest sensors are still
useful for dashboards and alerts.

## Notes

This is not an ESPHome Bluetooth proxy. It is a local collector intended to sit
near the bed so the ring can sync reliably overnight.
