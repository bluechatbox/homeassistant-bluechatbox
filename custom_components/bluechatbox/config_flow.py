"""Setting up: give the home a BlueChatBox account and let its owner approve it."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.httpx_client import get_async_client

from . import state_folder
from .client import BcbClient, BcbError, save_state, sign_up
from .const import CONF_ALWAYS_ASK, CONF_OWNER, CONF_TRUSTED, DOMAIN

_LOGGER = logging.getLogger(__name__)
WAIT_SECONDS = 15 * 60


class BlueChatBoxConfigFlow(ConfigFlow, domain=DOMAIN):
    """Connect a home."""

    VERSION = 1

    def __init__(self) -> None:
        self._state: dict[str, Any] = {}
        self._who: dict[str, Any] = {}
        self._task: asyncio.Task[None] | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The home's name, and who should approve it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                self._state = await sign_up(
                    get_async_client(self.hass), user_input["name"].strip() or "Home",
                    (user_input.get(CONF_OWNER) or "").strip() or None,
                )
                return await self.async_step_approve()
            except BcbError as e:
                _LOGGER.warning("BlueChatBox: %s", e)
                errors["base"] = "too_many" if str(e) == "too_many" else "cannot_connect"
            except (httpx.HTTPError, ValueError):
                errors["base"] = "cannot_connect"
        schema = vol.Schema({
            vol.Required("name", default=self.hass.config.location_name or "Home"): str, vol.Optional(CONF_OWNER): str,
        })
        return self.async_show_form(
            step_id="user", data_schema=self.add_suggested_values_to_schema(schema, user_input), errors=errors
        )

    async def _wait(self) -> None:
        client = BcbClient(self._state, lambda s: None, get_async_client(self.hass))
        end = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < end:
            try:
                who = await client.call("whoami") or {}
                if who.get("claimed") and (who.get("owner") or {}).get("user_id"):
                    self._who = who
                    try:  # from now on BlueChatBox knows the home is listening, so it doesn't tell the owner otherwise
                        await client.call("wait_for_messages", {"timeout_seconds": 1}, timeout=15)
                    except (BcbError, httpx.HTTPError) as e:
                        _LOGGER.debug("first look: %s", e)
                    return
            except (BcbError, httpx.HTTPError) as e:
                _LOGGER.debug("waiting for approval: %s", e)
            await asyncio.sleep(3)

    async def async_step_approve(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Wait for the owner to approve the home in BlueChatBox."""
        if self._task is None:
            self._task = self.hass.async_create_task(self._wait())
        if not self._task.done():
            return self.async_show_progress(
                step_id="approve", progress_action="approve", progress_task=self._task,
                description_placeholders={"link": self._state["claim_uri"], "code": self._state["claim_code"]},
            )
        return self.async_show_progress_done(next_step_id="confirm" if self._who else "late")

    async def async_step_late(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Nobody approved in time."""
        return self.async_abort(reason="not_approved")

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Check that the right person approved: from now on they control the home."""
        owner = self._who["owner"]
        name = str(owner.get("name") or "someone")
        # Anyone can call themselves anything, so the username is shown too.
        user = str(owner.get("username") or "").lstrip("@")
        shown = f"{name} (@{user})" if user else name
        if user_input is None:
            return self.async_show_form(step_id="confirm", description_placeholders={"owner": shown})
        client = BcbClient(self._state, lambda s: None, get_async_client(self.hass))
        try:
            dm = await client.call("open_owner_dm") or {}
            for k in ("claim_code", "claim_uri"):
                self._state.pop(k, None)
            self._state |= {"owner_user_id": owner["user_id"], "owner_name": name, "owner_chat_id": dm["chat_id"]}
            # A new chat, read from its beginning: what the owner writes before the first start is answered, not skipped.
            self._state["cursor"] = {dm["chat_id"]: 0}
            await self.hass.async_add_executor_job(save_state, state_folder(self.hass), self._state)
            await client.call("send_message", {
                "chat_id": dm["chat_id"],
                "content": "Hi! I'm your home, now connected to BlueChatBox. Try “turn off the living room lights”, "
                           "or say “help” to see what I can do.",
            })
        except (BcbError, httpx.HTTPError, KeyError) as e:
            _LOGGER.warning("BlueChatBox: %s", e)
            return self.async_show_form(
                step_id="confirm", description_placeholders={"owner": shown}, errors={"base": "cannot_connect"}
            )
        await self.async_set_unique_id(str(self._state["agent_id"]))
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=self._state["agent_name"], data={"owner_name": name})

    @callback
    def async_remove(self) -> None:
        """The window was closed."""
        if self._task and not self._task.done():
            self._task.cancel()

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Who is trusted, and what always needs a yes."""
        return BlueChatBoxOptionsFlow()


class BlueChatBoxOptionsFlow(OptionsFlow):
    """Who is trusted, and what always needs a yes."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """One form."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        run = getattr(self.config_entry, "runtime_data", None)
        people = dict(run.hub.people) if run else {}
        for uid in self.config_entry.options.get(CONF_TRUSTED, []):
            people.setdefault(uid, {"name": "Someone you chose earlier", "username": ""})
        schema = vol.Schema({
            vol.Optional(CONF_TRUSTED, default=[]): selector.SelectSelector(selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(value=u, label=f"{p['name']} (@{p['username']})" if p["username"] else p["name"])
                    for u, p in sorted(people.items(), key=lambda x: x[1]["name"].casefold())
                ], multiple=True,
            )),
            vol.Optional(CONF_ALWAYS_ASK, default=[]): selector.EntitySelector(selector.EntitySelectorConfig(multiple=True)),
        })
        return self.async_show_form(
            step_id="init", data_schema=self.add_suggested_values_to_schema(schema, self.config_entry.options)
        )
