"""Sensor entities for PSR100 smart ring history importer."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN, METRICS, SIGNAL_UPDATE, _entity_id


async def async_setup_platform(
    hass: HomeAssistant,
    _config: dict[str, Any],
    async_add_entities: AddEntitiesCallback,
    _discovery_info: dict[str, Any] | None = None,
) -> None:
    """Set up PSR100 sensor entities."""
    data = hass.data[DOMAIN]
    prefix = data["entity_prefix"]
    async_add_entities([PSR100Sensor(hass, metric, prefix) for metric in METRICS])


class PSR100Sensor(SensorEntity):
    """A PSR100 metric sensor backed by MQTT history events."""

    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, metric: str, prefix: str) -> None:
        self.hass = hass
        self.metric = metric
        meta = METRICS[metric]
        self.entity_id = _entity_id(prefix, metric)
        self._attr_unique_id = f"psr100_owner_{metric}"
        self._attr_name = str(meta["name"])
        self._attr_native_unit_of_measurement = meta["unit"]
        self._attr_icon = meta["icon"]
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        return self.hass.data[DOMAIN]["values"].get(self.metric)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self.hass.data[DOMAIN]["attrs"].get(self.metric, {}))

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_UPDATE}_{self.metric}",
                self._handle_update,
            )
        )

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()
