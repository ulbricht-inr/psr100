# PSR100 Protocol Notes

These notes summarize observed behavior reverse engineered from local BLE
captures with assistance from OpenAI Codex. They are not a vendor specification.

## Observed BLE Handles

In the tested setup the app-like service used:

```text
0x0020 write
0x0022 notify
0x0023 notify CCCD
```

The firmware and Python helper resolve characteristics by handle because the
standard GATT service list exposed by the ring does not clearly describe the app
protocol.

## Useful Frames

The ring sends `BA`-prefixed notification frames. Some decoded blocks contain:

- daily activity aggregate: steps, kcal, distance
- heart rate history
- SpO2 history
- HRV, mood, respiration history
- fatigue-like history
- battery via standard Battery Service

The parser is intentionally conservative and should keep raw frames available
when extending decoding.
