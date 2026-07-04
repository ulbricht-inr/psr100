# PSR100 Ring BLE Sync auf Raspberry Pi

Experimentelles Python-Skript:

```text
tools/psr100_ring_sync.py
```

## Installation

Auf Raspberry Pi OS:

```bash
sudo apt update
sudo apt install -y python3-venv bluetooth bluez
python3 -m venv .venv
. .venv/bin/activate
pip install bleak
```

Pruefen, ob Bluetooth aktiv ist:

```bash
bluetoothctl show
rfkill list bluetooth
```

Falls Bluetooth blockiert ist:

```bash
sudo rfkill unblock bluetooth
```

## Erster Test: GATT Discovery

Ring in Reichweite bringen und moeglichst die iPad-App schliessen, damit der Ring frei ist.

```bash
. .venv/bin/activate
python tools/psr100_ring_sync.py --discover --address AA:BB:CC:DD:EE:FF --verbose
```

Wichtig sind diese Handles:

```text
0x0020  Write Characteristic
0x0022  Notify Characteristic
0x0023  CCCD fuer Notify
```

Wenn die Handles anders sind, die Ausgabe sichern. Dann kann das Skript mit
`--write-handle` und `--notify-handle` angepasst werden.

## Sicherer Test ohne Schreibbefehle

Nur verbinden und Notifications abonnieren:

```bash
python tools/psr100_ring_sync.py --sync --address AA:BB:CC:DD:EE:FF --write-script none --duration 30
```

## Sync-Test mit Capture-Sequenz

Kurze Sequenz:

```bash
python tools/psr100_ring_sync.py --sync --address AA:BB:CC:DD:EE:FF --duration 30 --write-script captured_minimal
```

Breitere Sequenz:

```bash
python tools/psr100_ring_sync.py --sync --address AA:BB:CC:DD:EE:FF --duration 45 --write-script captured_full --session-token CHANGE_ME
```

Ausgaben landen in:

```text
ring_logs/*.jsonl
ring_logs/*.csv
```

Die JSONL-Datei enthaelt alle Raw-Notifications. Die CSV-Datei enthaelt nur
erste Kandidaten fuer erkannte Werte.

## Bekannte Feldhypothesen

Aus den bisherigen Captures:

```text
Handle 0x0020: Write Commands an Ring
Handle 0x0022: Notifications vom Ring
ba31 ... 03 7f              -> 895 Schritte
ba31 ... 39 00 00 00        -> 57 kcal
ba31 ... ca 02 00 00        -> ca. 714 m / 0.71 km
... 02 64 00                -> wahrscheinlich Akku 100 %
```

Das Parsing ist bewusst vorsichtig. Bei unklaren Daten zuerst die JSONL sichern
und mit den App-Werten vergleichen.

Vor dem Teilen von Logs bitte MAC-Adressen, Session-Token und Gesundheitsdaten
entfernen.
