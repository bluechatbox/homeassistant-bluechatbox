"""BlueChatBox: chat with your home, get alerts with photos and buttons, and bring your home into a group."""

from __future__ import annotations

import mimetypes
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .client import BcbAuthError, BcbError, BcbRefusedError
from .commands import Commands
from .const import CONF_ALWAYS_ASK, CONF_TRUSTED, DOMAIN
from .hub import Hub, norm

PLATFORMS = [Platform.NOTIFY]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class Runtime:
    """What a connected home needs."""

    hub: Hub
    commands: Commands


type BlueChatBoxEntry = ConfigEntry[Runtime]


def state_folder(hass: HomeAssistant) -> Path:
    """Where the home's sign-in and encryption keys are kept."""
    return Path(hass.config.path(".storage", DOMAIN))


def _button(value: Any) -> dict[str, str]:
    if isinstance(value, str):
        value = {"label": value}
    d = vol.Schema({vol.Required("label"): vol.All(cv.string, vol.Length(1, 40)), vol.Optional("action"): cv.string})(value)
    return {"label": d["label"], "action": d.get("action") or d["label"]}


_MESSAGE = {
    vol.Required("message"): vol.All(cv.string, vol.Length(min=1)),
    vol.Optional("chat"): cv.string,
    vol.Optional("camera"): cv.entity_id,
    vol.Optional("image"): cv.string,
}
_BUTTONS = vol.All(cv.ensure_list, [_button], vol.Length(1, 6))
SEND = vol.Schema({**_MESSAGE, vol.Optional("buttons"): _BUTTONS})
ASK = vol.Schema({
    **_MESSAGE, vol.Required("buttons"): _BUTTONS,
    vol.Optional("timeout", default={"minutes": 5}): vol.All(cv.time_period, cv.positive_timedelta),
})


def _runtime(hass: HomeAssistant) -> Runtime:
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        return entry.runtime_data
    raise ServiceValidationError("BlueChatBox isn't connected")


def _chat(hub: Hub, name: str | None) -> str:
    """The chat an action names: a group by its name or id, else the owner's."""
    if not name or name == hub.owner_chat:
        return hub.owner_chat
    found = [cid for cid, n in hub.groups.items() if cid == name or norm(n) == norm(name)]
    if len(found) != 1:
        raise ServiceValidationError(
            f"There's no BlueChatBox group called “{name}” with this home in it" if not found
            else f"There's more than one BlueChatBox group called “{name}”")
    return found[0]


async def _picture(hass: HomeAssistant, data: dict[str, Any]) -> tuple[bytes, str] | None:
    if camera := data.get("camera"):
        from homeassistant.components.camera import async_get_image  # noqa: PLC0415

        shot = await async_get_image(hass, camera)
        return shot.content, shot.content_type
    if path := data.get("image"):
        if not await hass.async_add_executor_job(hass.config.is_allowed_path, path):
            raise ServiceValidationError(f"Home Assistant isn't allowed to read {path} (see allowlist_external_dirs)")
        mime = mimetypes.guess_type(path)[0] or ""
        if not mime.startswith("image/"):
            raise ServiceValidationError(f"{path} isn't a picture")
        try:
            return await hass.async_add_executor_job(Path(path).read_bytes), mime
        except OSError as e:
            raise ServiceValidationError(f"Couldn't read {path}") from e
    return None


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions."""

    async def send(data: dict[str, Any], hub: Hub, expires: float | None = None) -> str | None:
        extra = {} if expires is None else {"expires": expires}
        try:
            return await hub.async_send(
                _chat(hub, data.get("chat")), data["message"], image=await _picture(hass, data),
                buttons=data.get("buttons"), **extra,
            )
        except (BcbError, RuntimeError) as e:  # RuntimeError: e2e refused to send unencrypted
            raise HomeAssistantError(str(e)) from e

    async def send_message(call: ServiceCall) -> ServiceResponse:
        mid = await send(dict(call.data), _runtime(hass).hub)
        return {"message_id": mid} if call.return_response else None

    async def ask(call: ServiceCall) -> ServiceResponse:
        run, seconds = _runtime(hass), call.data["timeout"].total_seconds()
        mid = await send(dict(call.data), run.hub, seconds)
        answer = await run.commands.async_wait_for(mid, seconds) if mid else None
        if answer is None:
            return {"answered": False, "action": None, "label": None, "person": None}
        return {"answered": True, **{k: answer[k] for k in ("action", "label", "person", "user_id", "is_owner")}}

    async def accept_encryption_off(call: ServiceCall) -> None:
        await _runtime(hass).hub.async_accept_encryption_off()

    hass.services.async_register(DOMAIN, "send_message", send_message, SEND, SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "ask", ask, ASK, SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "accept_encryption_off", accept_encryption_off, vol.Schema({}))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BlueChatBoxEntry) -> bool:
    """Connect the home."""
    hub = Hub(hass, state_folder(hass))
    commands = Commands(
        hass, hub, lambda: entry.options.get(CONF_TRUSTED, []), lambda: entry.options.get(CONF_ALWAYS_ASK, [])
    )

    def auth_failed(_reason: str) -> None:
        ir.async_create_issue(
            hass, DOMAIN, "disconnected", is_fixable=False, severity=ir.IssueSeverity.ERROR, translation_key="disconnected"
        )

    hub.on_auth_failed = auth_failed
    hub.on_auth_ok = lambda: ir.async_delete_issue(hass, DOMAIN, "disconnected")
    try:
        await hub.async_start()
    except BcbRefusedError as e:  # may be a hiccup at BlueChatBox: Home Assistant tries again by itself
        raise ConfigEntryNotReady(str(e)) from e
    except BcbAuthError as e:
        auth_failed(str(e))
        raise ConfigEntryError(str(e)) from e
    except BcbError as e:
        raise ConfigEntryNotReady(str(e)) from e
    ir.async_delete_issue(hass, DOMAIN, "disconnected")
    entry.runtime_data = Runtime(hub, commands)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BlueChatBoxEntry) -> bool:
    """Disconnect the home."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.hub.async_stop()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: BlueChatBoxEntry) -> None:
    """Forget the home's sign-in and keys."""
    ir.async_delete_issue(hass, DOMAIN, "disconnected")
    await hass.async_add_executor_job(lambda: shutil.rmtree(state_folder(hass), ignore_errors=True))
