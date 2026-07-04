# PSR100 Smart Ring Tools

Experimental tools for reading PSR100 smart ring data without the original app.

This repository contains:

- a Home Assistant custom integration for importing ring MQTT history events,
- ESP32-C3 firmware for a bedside BLE-to-MQTT collector,
- a Raspberry Pi Python BLE helper for discovery, sniffing experiments, and raw sync tests.

The protocol was reverse engineered from local BLE captures with assistance from
OpenAI Codex. It is not vendor documentation. Expect rough edges.

## Home Assistant via HACS

Add this repository as a custom HACS repository:

```text
https://github.com/ulbricht-inr/psr100
```

Category: `Integration`

Then install **PSR100 Ring History** and add YAML configuration:

```yaml
psr100_history:
  topic: psr100/owner_ring/event
  command_topic: psr100/owner_ring/cmd/sync
  active_command_topic: psr100/owner_ring/cmd/active/set
  active_state_topic: psr100/owner_ring/active/state
  entity_prefix: sensor.psr100
  time_zone: Europe/Berlin
```

Restart Home Assistant.

The integration creates sensors for:

- heart rate
- SpO2
- HRV
- stress
- mood
- respiration rate
- fatigue
- steps
- calories
- distance
- battery

It also creates:

- `button.psr100_active_measurement`
- `switch.psr100_active_polling`

Incoming MQTT events are imported into Home Assistant recorder statistics using
the sample timestamp from the ring, so backfilled history can appear at the
correct time in graphs. Basic plausibility filtering is applied before values
enter Home Assistant history.

## MQTT Event Format

The HA importer consumes events like:

```json
{"metric":"heart_rate","value":72,"unit":"bpm","sample_time":"2026-07-04T09:45:00","source":"history"}
```

Default topic:

```text
psr100/owner_ring/event
```

## ESP32-C3 Collector

See [esp32_c3_psr100/README.md](esp32_c3_psr100/README.md).

Copy the example config before building:

```bash
cp esp32_c3_psr100/include/config.example.h esp32_c3_psr100/include/config.h
```

Do not commit `config.h`; it contains Wi-Fi, MQTT, ring MAC, and session token.

## Raspberry Pi BLE Tool

See [docs/rpi_ble_sync.md](docs/rpi_ble_sync.md).

## Known Limits

- Tested against one PSR100/FunDo-style ring family only.
- BLE handles and command timing may vary by firmware.
- The session token is currently user-supplied. How the official app derives it
  is not fully documented here.
- Active polling can reduce ring battery life.
- The BLE write sequences are experimental and may behave differently on other
  hardware or firmware revisions.

## No Warranty / Brick Risk

Use this project at your own risk. It sends reverse-engineered BLE commands to a
consumer wearable. The authors and contributors accept no liability if your ring,
phone pairing, data, Home Assistant setup, ESP32, Raspberry Pi, or any other
device is damaged, reset, soft-bricked, hard-bricked, loses data, drains battery,
or behaves unexpectedly.

If you are not prepared to lose the ring or its stored data, do not run the BLE
write/sync tools.

## License

GPL-3.0-only. See [LICENSE](LICENSE).

## Attribution

The initial reverse engineering, Home Assistant integration, ESP32-C3 collector,
and Raspberry Pi helper were developed collaboratively by the project owner and
OpenAI Codex from local BLE captures and observed app behavior.
