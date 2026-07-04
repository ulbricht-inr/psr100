"""Switch entities for PSR100 smart ring command modes."""

from __future__ import annotations

from typing import Any

from homeassistant.components import mqtt
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN


async def async_setup_platform(
    hass: HomeAssistant,
    _config: dict[str, Any],
    async_add_entities: AddEntitiesCallback,
    _discovery_info: dict[str, Any] | None = None,
) -> None:
    """Set up PSR100 mode switches."""
    entity = PSR100ActivePollingSwitch(hass)
    async_add_entities([entity])

    @callback
    def _handle_state(msg: mqtt.ReceiveMessage) -> None:
        payload = str(msg.payload).strip().upper()
        hass.data[DOMAIN]["active_polling"] = payload == "ON"
        entity.async_write_ha_state()

    unsubscribe = await mqtt.async_subscribe(
        hass,
        hass.data[DOMAIN]["active_state_topic"],
        _handle_state,
        qos=0,
    )
    entity.async_on_remove(unsubscribe)


class PSR100ActivePollingSwitch(SwitchEntity):
    """Enable aggressive active polling on the C3 reader."""

    _attr_should_poll = False
    _attr_unique_id = "psr100_owner_active_polling"
    _attr_name = "PSR100 Active Polling"
    _attr_icon = "mdi:heart-flash"
    _attr_entity_id = "switch.psr100_active_polling"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @property
    def is_on(self) -> bool:
        return bool(self.hass.data[DOMAIN]["active_polling"])

    async def async_turn_on(self, **_: Any) -> None:
        await self._publish("ON")

    async def async_turn_off(self, **_: Any) -> None:
        await self._publish("OFF")

    async def _publish(self, payload: str) -> None:
        self.hass.data[DOMAIN]["active_polling"] = payload == "ON"
        self.async_write_ha_state()
        await mqtt.async_publish(
            self.hass,
            self.hass.data[DOMAIN]["active_command_topic"],
            payload,
            qos=0,
            retain=False,
        )
