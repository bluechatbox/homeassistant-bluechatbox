"""A notify entity for the owner's chat and one for each group the home is in."""

from __future__ import annotations

from homeassistant.components.notify import NotifyEntity, NotifyEntityFeature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BlueChatBoxEntry
from .client import BcbError
from .const import DOMAIN, SIGNAL_GROUPS, SIGNAL_STATUS
from .hub import Hub


async def async_setup_entry(
    hass: HomeAssistant, entry: BlueChatBoxEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the entities, and more when the home joins a group."""
    hub = entry.runtime_data.hub
    known: set[str] = set()

    @callback
    def add() -> None:
        new = [c for c in (hub.owner_chat, *hub.groups) if c not in known]
        known.update(new)
        async_add_entities(BlueChatBoxNotify(entry, hub, c) for c in new)

    add()
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_GROUPS, add))


class BlueChatBoxNotify(NotifyEntity):
    """Sends to one chat."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_supported_features = NotifyEntityFeature.TITLE

    def __init__(self, entry: BlueChatBoxEntry, hub: Hub, chat_id: str) -> None:
        self._hub = hub
        self._chat_id = chat_id
        self._attr_unique_id = f"{entry.unique_id}_{chat_id}"
        self._attr_name = hub.owner_name if chat_id == hub.owner_chat else hub.groups.get(chat_id)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(entry.unique_id))}, name=f"BlueChatBox {hub.name}", manufacturer="BlueChatBox",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def available(self) -> bool:
        """Whether a message would get through."""
        return self._hub.connected and (self._chat_id == self._hub.owner_chat or self._chat_id in self._hub.groups)

    async def async_added_to_hass(self) -> None:
        """Follow the connection."""
        for signal in (SIGNAL_STATUS, SIGNAL_GROUPS):
            self.async_on_remove(async_dispatcher_connect(self.hass, signal, self.async_write_ha_state))

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        """Send a message."""
        try:
            await self._hub.async_send(self._chat_id, f"*{title}*\n{message}" if title else message)
        except (BcbError, RuntimeError) as e:
            raise HomeAssistantError(str(e)) from e
