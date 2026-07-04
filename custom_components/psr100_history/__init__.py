"""Import PSR100 smart ring MQTT events into Home Assistant history."""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import voluptuous as vol

from homeassistant.components import mqtt
from homeassistant.components.recorder import DOMAIN as RECORDER_DOMAIN
from homeassistant.components.recorder.statistics import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
    async_import_statistics,
)
from homeassistant.const import CONF_NAME, CONF_TIME_ZONE, PERCENTAGE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import discovery
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send

DOMAIN = "psr100_history"

CONF_TOPIC = "topic"
CONF_COMMAND_TOPIC = "command_topic"
CONF_ACTIVE_COMMAND_TOPIC = "active_command_topic"
CONF_ACTIVE_STATE_TOPIC = "active_state_topic"
CONF_STORE = "store"
CONF_ENTITY_PREFIX = "entity_prefix"

DEFAULT_TOPIC = "psr100/owner_ring/event"
DEFAULT_COMMAND_TOPIC = "psr100/owner_ring/cmd/sync"
DEFAULT_ACTIVE_COMMAND_TOPIC = "psr100/owner_ring/cmd/active/set"
DEFAULT_ACTIVE_STATE_TOPIC = "psr100/owner_ring/active/state"
DEFAULT_STORE = ".storage/psr100_history_aggregates.json"
DEFAULT_ENTITY_PREFIX = "sensor.psr100"
SIGNAL_UPDATE = f"{DOMAIN}_update"

_LOGGER = logging.getLogger(__name__)


METRICS: dict[str, dict[str, str | None]] = {
    "heart_rate": {"name": "PSR100 Heart Rate", "unit": "bpm", "icon": "mdi:heart-pulse"},
    "spo2": {"name": "PSR100 SpO2", "unit": PERCENTAGE, "icon": "mdi:water-percent"},
    "hrv": {"name": "PSR100 HRV", "unit": "ms", "icon": "mdi:heart-cog"},
    "stress": {"name": "PSR100 Stress", "unit": None, "icon": "mdi:brain"},
    "mood": {"name": "PSR100 Mood", "unit": None, "icon": "mdi:emoticon-outline"},
    "respiration_rate": {"name": "PSR100 Respiration Rate", "unit": "bpm", "icon": "mdi:lungs"},
    "fatigue": {"name": "PSR100 Fatigue", "unit": None, "icon": "mdi:sleep"},
    "steps": {"name": "PSR100 Steps", "unit": "steps", "icon": "mdi:shoe-print"},
    "kcal": {"name": "PSR100 Calories", "unit": "kcal", "icon": "mdi:fire"},
    "distance": {"name": "PSR100 Distance", "unit": "km", "icon": "mdi:map-marker-distance"},
    "battery": {"name": "PSR100 Battery", "unit": PERCENTAGE, "icon": "mdi:battery"},
}

PLAUSIBLE_RANGES: dict[str, tuple[float, float]] = {
    "heart_rate": (35, 210),
    "spo2": (70, 100),
    "hrv": (0, 250),
    "stress": (0, 100),
    "mood": (0, 100),
    "respiration_rate": (4, 40),
    "fatigue": (0, 100),
    "steps": (0, 200000),
    "kcal": (0, 20000),
    "distance": (0, 200),
    "battery": (0, 100),
}

FAST_DELTA_LIMITS: dict[str, tuple[float, int]] = {
    "heart_rate": (60, 10 * 60),
    "spo2": (6, 10 * 60),
    "stress": (55, 10 * 60),
    "mood": (55, 10 * 60),
    "respiration_rate": (14, 10 * 60),
    "fatigue": (55, 10 * 60),
    "battery": (10, 10 * 60),
}

COUNTER_DELTA_PER_HOUR: dict[str, float] = {
    "steps": 12000,
    "kcal": 1200,
    "distance": 12,
}


CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Optional(CONF_TOPIC, default=DEFAULT_TOPIC): cv.string,
                vol.Optional(CONF_COMMAND_TOPIC, default=DEFAULT_COMMAND_TOPIC): cv.string,
                vol.Optional(CONF_ACTIVE_COMMAND_TOPIC, default=DEFAULT_ACTIVE_COMMAND_TOPIC): cv.string,
                vol.Optional(CONF_ACTIVE_STATE_TOPIC, default=DEFAULT_ACTIVE_STATE_TOPIC): cv.string,
                vol.Optional(CONF_STORE, default=DEFAULT_STORE): cv.string,
                vol.Optional(CONF_ENTITY_PREFIX, default=DEFAULT_ENTITY_PREFIX): cv.string,
                vol.Optional(CONF_TIME_ZONE): cv.string,
                vol.Optional(CONF_NAME, default="PSR100"): cv.string,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


def _load_store(path: Path) -> dict[str, dict[str, float | int | str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        _LOGGER.exception("Failed to read PSR100 aggregate store %s", path)
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def _save_store(path: Path, aggregates: dict[str, dict[str, float | int | str]]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(aggregates, sort_keys=True), encoding="utf-8")
    except Exception:
        _LOGGER.exception("Failed to write PSR100 aggregate store %s", path)


async def _async_save_store(
    hass: HomeAssistant,
    path: Path,
    aggregates: dict[str, dict[str, float | int | str]],
) -> None:
    snapshot = json.loads(json.dumps(aggregates))
    await hass.async_add_executor_job(_save_store, path, snapshot)


def _parse_sample_time(value: Any, timezone_name: str) -> dt.datetime | None:
    if not isinstance(value, str) or value == "undated":
        return None
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        try:
            tzinfo = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            _LOGGER.warning("Unknown timezone %s; falling back to UTC", timezone_name)
            tzinfo = dt.timezone.utc
        parsed = parsed.replace(tzinfo=tzinfo)
    return parsed


def _entity_id(prefix: str, metric: str) -> str:
    return f"{prefix}_{metric}".lower()


def _hour_start(sample_time: dt.datetime) -> dt.datetime:
    local_hour = sample_time.replace(minute=0, second=0, microsecond=0)
    return local_hour.astimezone(dt.timezone.utc)


def _same_local_day(left: dt.datetime, right: dt.datetime, timezone_name: str) -> bool:
    try:
        tzinfo = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        tzinfo = dt.timezone.utc
    return left.astimezone(tzinfo).date() == right.astimezone(tzinfo).date()


def _outlier_reason(
    filter_state: dict[str, dict[str, float | str]],
    metric: str,
    value: float,
    sample_time: dt.datetime,
    timezone_name: str,
    event: dict[str, Any],
) -> str | None:
    value_range = PLAUSIBLE_RANGES.get(metric)
    if value_range is not None:
        low, high = value_range
        if value < low or value > high:
            return f"outside plausible range {low:g}-{high:g}"

    previous = filter_state.get(metric)
    if previous is None:
        return None

    previous_value = float(previous["value"])
    previous_time = dt.datetime.fromisoformat(str(previous["sample_time"]))
    elapsed = abs((sample_time - previous_time).total_seconds())

    if metric in COUNTER_DELTA_PER_HOUR and event.get("source") != "daily_reset":
        if _same_local_day(previous_time, sample_time, timezone_name) and value < previous_value:
            return "counter moved backwards without daily reset"
        if elapsed > 0:
            max_delta = max(COUNTER_DELTA_PER_HOUR[metric] * elapsed / 3600, COUNTER_DELTA_PER_HOUR[metric] / 6)
            if value - previous_value > max_delta:
                return f"counter jump {value - previous_value:g} exceeds {max_delta:g}"

    limit = FAST_DELTA_LIMITS.get(metric)
    if limit is not None:
        max_delta, max_seconds = limit
        if elapsed <= max_seconds and abs(value - previous_value) > max_delta:
            return f"fast jump {abs(value - previous_value):g} exceeds {max_delta:g}"

    return None


def _update_aggregate(
    aggregates: dict[str, dict[str, float | int | str]],
    metric: str,
    hour: dt.datetime,
    value: float,
) -> dict[str, float | int | str]:
    key = f"{metric}|{hour.isoformat()}"
    aggregate = aggregates.get(key)
    if aggregate is None:
        aggregate = {
            "metric": metric,
            "hour": hour.isoformat(),
            "count": 0,
            "sum": 0.0,
            "min": value,
            "max": value,
        }
        aggregates[key] = aggregate
    aggregate["count"] = int(aggregate["count"]) + 1
    aggregate["sum"] = float(aggregate["sum"]) + value
    aggregate["min"] = min(float(aggregate["min"]), value)
    aggregate["max"] = max(float(aggregate["max"]), value)
    return aggregate


def _statistic_from_aggregate(aggregate: dict[str, float | int | str]) -> StatisticData:
    count = max(int(aggregate["count"]), 1)
    mean = float(aggregate["sum"]) / count
    return StatisticData(
        start=dt.datetime.fromisoformat(str(aggregate["hour"])),
        mean=mean,
        min=float(aggregate["min"]),
        max=float(aggregate["max"]),
    )


def _metadata(entity_id: str, metric: str) -> StatisticMetaData:
    meta = METRICS[metric]
    return StatisticMetaData(
        mean_type=StatisticMeanType.ARITHMETIC,
        has_sum=False,
        name=str(meta["name"]),
        source=RECORDER_DOMAIN,
        statistic_id=entity_id,
        unit_class=None,
        unit_of_measurement=meta["unit"],
    )


def _state_attributes(metric: str, sample_time: dt.datetime, event: dict[str, Any]) -> dict[str, Any]:
    meta = METRICS[metric]
    attrs: dict[str, Any] = {
        "friendly_name": meta["name"],
        "state_class": "measurement",
        "sample_time": sample_time.isoformat(),
        "source": event.get("source"),
        "ring_source": "psr100_history",
    }
    if meta["unit"]:
        attrs["unit_of_measurement"] = meta["unit"]
    if meta["icon"]:
        attrs["icon"] = meta["icon"]
    return attrs


def _empty_state_attributes(metric: str) -> dict[str, Any]:
    meta = METRICS[metric]
    attrs: dict[str, Any] = {
        "friendly_name": meta["name"],
        "state_class": "measurement",
        "source": "psr100_history",
        "ring_source": "psr100_history",
    }
    if meta["unit"]:
        attrs["unit_of_measurement"] = meta["unit"]
    if meta["icon"]:
        attrs["icon"] = meta["icon"]
    return attrs


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    conf = config[DOMAIN]
    topic = conf[CONF_TOPIC]
    entity_prefix = conf[CONF_ENTITY_PREFIX].rstrip("_")
    timezone_name = conf.get(CONF_TIME_ZONE) or str(hass.config.time_zone)
    store_path = Path(hass.config.path(conf[CONF_STORE]))
    aggregates = await hass.async_add_executor_job(_load_store, store_path)
    hass.data[DOMAIN] = {
        "values": {},
        "attrs": {metric: _empty_state_attributes(metric) for metric in METRICS},
        "entity_prefix": entity_prefix,
        "command_topic": conf[CONF_COMMAND_TOPIC],
        "active_command_topic": conf[CONF_ACTIVE_COMMAND_TOPIC],
        "active_state_topic": conf[CONF_ACTIVE_STATE_TOPIC],
        "active_polling": False,
        "filter_state": {},
        "filtered": {},
    }
    await discovery.async_load_platform(hass, "sensor", DOMAIN, {}, config)
    await discovery.async_load_platform(hass, "button", DOMAIN, {}, config)
    await discovery.async_load_platform(hass, "switch", DOMAIN, {}, config)

    @callback
    def _handle_event(msg: mqtt.ReceiveMessage) -> None:
        try:
            event = json.loads(msg.payload)
        except (TypeError, ValueError):
            _LOGGER.warning("Ignoring non-JSON PSR100 MQTT payload on %s", msg.topic)
            return
        if not isinstance(event, dict):
            return

        metric = str(event.get("metric", ""))
        if metric not in METRICS:
            _LOGGER.debug("Ignoring unsupported PSR100 metric %s", metric)
            return

        try:
            value = float(event.get("value"))
        except (TypeError, ValueError):
            _LOGGER.debug("Ignoring non-numeric PSR100 value for %s: %s", metric, event.get("value"))
            return

        sample_time = _parse_sample_time(event.get("sample_time"), timezone_name) or dt.datetime.now(dt.timezone.utc)
        filter_state = hass.data[DOMAIN]["filter_state"]
        outlier_reason = _outlier_reason(filter_state, metric, value, sample_time, timezone_name, event)
        if outlier_reason is not None:
            filtered = hass.data[DOMAIN]["filtered"]
            filtered[metric] = int(filtered.get(metric, 0)) + 1
            _LOGGER.info(
                "Filtered PSR100 %s=%s at %s: %s",
                metric,
                value,
                sample_time.isoformat(),
                outlier_reason,
            )
            return
        filter_state[metric] = {
            "value": value,
            "sample_time": sample_time.isoformat(),
        }

        hour = _hour_start(sample_time)
        entity_id = _entity_id(entity_prefix, metric)

        hass.data[DOMAIN]["values"][metric] = value
        hass.data[DOMAIN]["attrs"][metric] = _state_attributes(metric, sample_time, event)
        async_dispatcher_send(hass, f"{SIGNAL_UPDATE}_{metric}")

        aggregate = _update_aggregate(aggregates, metric, hour, value)
        hass.async_create_task(_async_save_store(hass, store_path, aggregates))

        try:
            async_import_statistics(
                hass,
                _metadata(entity_id, metric),
                [_statistic_from_aggregate(aggregate)],
            )
        except Exception:
            _LOGGER.exception("Failed to import PSR100 statistic for %s", metric)
            return

        _LOGGER.info(
            "Imported PSR100 %s=%s for %s into %s",
            metric,
            value,
            hour.isoformat(),
            entity_id,
        )

    unsubscribe = await mqtt.async_subscribe(hass, topic, _handle_event, qos=0)
    hass.data.setdefault(DOMAIN, {})["unsubscribe"] = unsubscribe
    _LOGGER.info("PSR100 history importer subscribed to %s", topic)
    return True
