"""Button entities for PSR100 smart ring commands."""

from __future__ import annotations

from typing import Any

from homeassistant.components import mqtt
from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN


async def async_setup_platform(
    hass: HomeAssistant,
    _config: dict[str, Any],
    async_add_entities: AddEntitiesCallback,
    _discovery_info: dict[str, Any] | None = None,
) -> None:
    """Set up PSR100 command buttons."""
    async_add_entities([PSR100ActiveMeasurementButton(hass)])


class PSR100ActiveMeasurementButton(ButtonEntity):
    """Request an immediate active measurement/history sync."""

    _attr_should_poll = False
    _attr_unique_id = "psr100_owner_active_measurement"
    _attr_name = "PSR100 Active Measurement"
    _attr_icon = "mdi:heart-flash"
    _attr_entity_id = "button.psr100_active_measurement"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def async_press(self) -> None:
        """Publish an immediate sync request to the C3 reader."""
        topic = self.hass.data[DOMAIN]["command_topic"]
        await mqtt.async_publish(self.hass, topic, "now", qos=0, retain=False)
