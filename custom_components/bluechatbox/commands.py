"""Messages to the home: who may ask for what, and doing it.

- The owner can ask for anything exposed to Assist. Locks, garage doors, alarms and the like need a yes first.
- People the owner trusts can do everyday things; locks and the like go to the owner.
- Anyone else in a group: every request goes to the owner first.

A yes for a lock or a garage door is always given in the owner's private chat with the home, so it's covered by
end-to-end encryption when that's on, whoever asked and wherever.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from homeassistant.components import conversation
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import chat_session, intent

from .client import BcbError
from .const import CONFIRM_SECONDS, EVENT_BUTTON
from .hub import Buttons, Hub, Incoming, norm
from .policy import Level, level_of
from .wording import clean, not_shared, reword, some_names

_LOGGER = logging.getLogger(__name__)

YES, NO = "Yes, do it", "No"
HELP = (
    "I'm your home. Tell me what to do in plain words, for example:\n"
    "• Turn off the living room lights\n"
    "• Set the thermostat to 70\n"
    "• Is the front door locked?\n"
    "I can reach the things you've exposed to Assist in Home Assistant. Locks and garage doors always need a yes first."
)
NOT_UNDERSTOOD = (
    "I couldn't match that to anything in your home. Use the names from Home Assistant, and check that the device is "
    "exposed to Assist."
)
_SMALL_TALK = {
    "thanks": "You're welcome!", "thank you": "You're welcome!", "good night": "Good night!", "goodnight": "Good night!",
    "good morning": "Good morning!",
}
_HELP_WORDS = {"help", "hi", "hello", "hey", "what can you do", "what can you do?"}


@dataclass
class Plan:
    """What a sentence would do."""

    level: Level | None  # None: it doesn't match anything
    text: str = ""  # the sentence that matched, maybe reworded
    which: list[str] | None = None  # several devices it could have meant


class Commands:
    """Handles what people send to the home."""

    def __init__(
        self, hass: HomeAssistant, hub: Hub, trusted: Callable[[], Iterable[str]], always_ask: Callable[[], Iterable[str]]
    ) -> None:
        self.hass = hass
        self.hub = hub
        self._trusted = trusted
        self._always_ask = always_ask
        self._locks: dict[str, asyncio.Lock] = {}
        self._waiting: dict[str, asyncio.Future[dict[str, Any]]] = {}  # bluechatbox.ask, by message id
        hub.on_message = self.async_message
        hub.on_decision = self.async_decision

    def is_trusted(self, user_id: str) -> bool:
        """Whether the owner chose this person. By account, not by name: names can change hands."""
        return bool(user_id) and user_id in set(self._trusted())

    # -- messages ----------------------------------------------------------------------------------------------------

    async def async_message(self, m: Incoming) -> None:
        """One message, checked by the hub. Messages in a chat are handled one at a time, in order."""
        async with self._locks.setdefault(m.chat_id, asyncio.Lock()):
            try:
                if found := self.hub.find_buttons(m):
                    await self._tapped(m, *found)
                elif not m.is_group or m.addressed or m.is_reply:
                    await self._command(m)
            except BcbError as e:
                _LOGGER.warning("Couldn't answer in BlueChatBox: %s", e)

    async def _say(self, m: Incoming, text: str) -> None:
        await self.hub.async_send(m.chat_id, text, reply_to=m.message_id if m.is_group else None)

    async def _command(self, m: Incoming) -> None:
        text = m.text.strip()
        if norm(text).rstrip("!.") in _HELP_WORDS:
            await self._say(m, HELP)
            return
        if m.late:  # Home Assistant was off: heating or unlocking hours after someone asked would be a surprise
            level = (await self.async_understand(text, m.chat_id)).level
            if level is not Level.READ:
                if level is not None or m.addressed:
                    await self._say(m, f"I was offline when you wrote “{text[:200]}”, so I didn't act on it. Send it again if you still want it.")
                return
        # Sentences the owner wrote into their own automations. Only the owner can start them.
        if m.is_owner and (said := await self._own_sentence(text, m.chat_id)) is not None:
            await self._say(m, said or "Done")
            return
        plan = await self.async_understand(text, m.chat_id)
        if plan.level is None:
            if m.addressed:  # a plain reply to one of the home's messages may just be chat
                await self._say(m, self._why_not(m, text, plan))
            return
        text = plan.text
        if plan.level is Level.SENSITIVE:
            await self._confirm(m, text)
        elif m.is_owner or self.is_trusted(m.user_id):
            await self._say(m, await self.async_run(text, m.chat_id, plan.level))
        else:
            await self._ask_card(m, text, plan.level)

    def _why_not(self, m: Incoming, text: str, plan: Plan) -> str:
        """What to say when nothing matched. Names of devices are for the owner's own chat, not for a group."""
        if said := _SMALL_TALK.get(norm(clean(text))):
            return said
        if m.is_group or not m.is_owner:
            return NOT_UNDERSTOOD
        if plan.which:
            names = plan.which[:8]
            return f"Which one do you mean? I know {', '.join(names[:-1])} and {names[-1]}. Say it again with the name."
        if name := not_shared(self.hass, text):
            return (f"I can't reach “{name}” yet. In Home Assistant, go to Settings → Voice assistants → Expose, and "
                    "add it there.")
        names = some_names(self.hass)
        if not names:
            return ("I can't reach anything in your home yet. In Home Assistant, go to Settings → Voice assistants → "
                    "Expose, and add what I may control.")
        return f"I didn't understand that. Use the names from Home Assistant. Some I know: {', '.join(names)}."

    async def _confirm(self, m: Incoming, text: str) -> None:
        """A yes from the owner, in their private chat with the home."""
        hub = self.hub
        where = hub.groups.get(m.chat_id, "a group")
        if not m.is_group:
            ask = f"“{text}”\nShall I do this?"
        elif m.is_owner:
            ask = f"You asked in {where}: “{text}”\nShall I do this?"
        else:
            ask = f"{m.name} asked in {where}: “{text}”\nShall I do this?"
        await hub.async_send(
            hub.owner_chat, ask, buttons=[{"label": YES}, {"label": NO}], kind="confirm", expires=CONFIRM_SECONDS,
            data={"text": text, "chat_id": m.chat_id, "reply_to": m.message_id if m.is_group else None, "name": m.name,
                  "owner": m.is_owner},
        )
        if m.is_group:
            await self._say(m, "I've sent you a question in our private chat." if m.is_owner
                            else f"I've asked {hub.owner_name}. I'll do it if they say yes.")

    async def _ask_card(self, m: Incoming, text: str, level: Level) -> None:
        """Someone the owner hasn't chosen: BlueChatBox's own card asks the owner."""
        looking = level is Level.READ
        request = {"text": text, "chat_id": m.chat_id, "reply_to": m.message_id, "name": m.name, "level": int(level)}
        decision = await self.hub.async_ask_owner(
            m.chat_id, m.user_id, "ask_about_home" if looking else "control_home", text, text,
            read_only=looking, destructive=False, request=request,
        )
        if decision == "pending":
            await self._say(m, f"I've asked {self.hub.owner_name}. I'll answer once they say yes.")
        else:
            await self.async_decision(request, decision)

    async def async_decision(self, request: dict[str, Any], decision: str) -> None:
        """The owner answered a card."""
        if decision == "allowed":
            said = await self.async_run(request["text"], request["chat_id"], Level(request["level"]))
        elif decision == "expired":
            said = f"Sorry {request['name']}, {self.hub.owner_name} didn't answer in time."
        else:
            said = f"Sorry {request['name']}, I can't do that for you."
        try:
            await self.hub.async_send(request["chat_id"], said, reply_to=request["reply_to"])
        except BcbError as e:
            _LOGGER.warning("Couldn't answer in BlueChatBox: %s", e)

    # -- buttons -----------------------------------------------------------------------------------------------------

    async def _tapped(self, m: Incoming, b: Buttons, item: dict[str, Any]) -> None:
        if b.kind == "confirm":
            if not m.is_owner or m.is_group:
                return  # a yes counts only from the owner, in the private chat it was asked in
            await self.hub.async_drop_buttons(b.message_id)
            await self._confirmed(b.data, item["label"] == YES)
            return
        if not m.is_owner and not self.is_trusted(m.user_id):
            await self.hub.async_drop_buttons(b.message_id)
            # A tap uses the buttons up, so they're posted again for the people who may use them.
            first = b.data.get("first") or b.text
            again = await self.hub.async_send(
                b.chat_id, f"Only {self.hub.owner_name} and people they trust can use these buttons.\n\n{first}",
                buttons=[{"label": i["label"], "action": i["action"]} for i in b.items], data={**b.data, "first": first},
                expires=max(b.expires - time.time(), 1),
            )
            if again and (waiting := self._waiting.pop(b.message_id, None)):
                self._waiting[again] = waiting
            return
        await self.hub.async_drop_buttons(b.message_id)
        answer = {
            "action": item["action"], "label": item["label"], "message_id": b.message_id, "chat_id": b.chat_id,
            "chat": self.hub.groups.get(b.chat_id, ""), "person": m.name, "user_id": m.user_id, "is_owner": m.is_owner,
        }
        self.hass.bus.async_fire(EVENT_BUTTON, answer)
        if (waiting := self._waiting.pop(b.message_id, None)) and not waiting.done():
            waiting.set_result(answer)

    async def _confirmed(self, data: dict[str, Any], yes: bool) -> None:
        hub, chat = self.hub, data["chat_id"]
        said = await self.async_run(data["text"], chat, Level.SENSITIVE) if yes else "OK, I won't."
        await hub.async_send(hub.owner_chat, said)
        if chat != hub.owner_chat:
            if not yes:
                said = "OK, I won't." if data["owner"] else f"Sorry {data['name']}, {hub.owner_name} said no."
            await hub.async_send(chat, said, reply_to=data["reply_to"])

    async def async_wait_for(self, message_id: str, timeout: float) -> dict[str, Any] | None:
        """Wait for a tap under a message; None when nobody answered in time."""
        future: asyncio.Future[dict[str, Any]] = self.hass.loop.create_future()
        self._waiting[message_id] = future
        try:
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            return None
        finally:
            for k in [k for k, f in self._waiting.items() if f is future]:
                self._waiting.pop(k)
                await self.hub.async_drop_buttons(k)

    # -- Home Assistant ----------------------------------------------------------------------------------------------

    async def async_plan(self, text: str, chat_id: str) -> Plan:
        """What the sentence would do. Every match is turned away, so nothing runs."""
        levels: list[Level] = []

        def look(result: Any) -> bool:
            levels.append(level_of(self.hass, result, self._always_ask()))
            return True

        await self._intents(text, chat_id, look)
        return Plan(max(levels) if levels else None)

    async def async_understand(self, text: str, chat_id: str) -> Plan:
        """Like async_plan, and when nothing matches, once more with everyday words replaced by device names."""
        plan = await self.async_plan(text, chat_id)
        plan.text = text
        if plan.level is not None:
            return plan
        other = reword(self.hass, text)
        for again in other.tries:
            if (p := await self.async_plan(again, chat_id)).level is not None:
                p.text = again
                return p
        plan.which = other.which
        return plan

    async def async_run(self, text: str, chat_id: str, allowed: Level) -> str:
        """Do it, and return what Home Assistant says. Anything above ``allowed`` is turned away here too."""

        def check(result: Any) -> bool:
            return level_of(self.hass, result, self._always_ask()) > allowed

        try:
            response = await self._intents(text, chat_id, check)
        except Exception:
            _LOGGER.exception("A command from BlueChatBox failed")
            return "Something went wrong in Home Assistant."
        if response is None:  # it matched a moment ago, so the device is what's in the way
            return "Home Assistant couldn't do that. The device may be offline, or not able to do it in the mode it's in."
        return str((response.speech.get("plain") or {}).get("speech") or "Done")

    def _input(self, text: str, conversation_id: str, context: Context) -> conversation.ConversationInput:
        return conversation.ConversationInput(
            text=text, context=context, conversation_id=conversation_id, device_id=None, satellite_id=None,
            language=self.hass.config.language, agent_id=conversation.HOME_ASSISTANT_AGENT,
        )

    async def _intents(
        self, text: str, chat_id: str, turn_away: Callable[[Any], bool]
    ) -> intent.IntentResponse | None:
        context = Context()
        with chat_session.async_get_chat_session(self.hass, f"bluechatbox_{chat_id}", context=context) as session:
            said = self._input(text, session.conversation_id, context)
            with conversation.async_get_chat_log(self.hass, session, said) as log:
                return await conversation.async_handle_intents(self.hass, said, log, intent_filter=turn_away)

    async def _own_sentence(self, text: str, chat_id: str) -> str | None:
        context = Context()
        with chat_session.async_get_chat_session(self.hass, f"bluechatbox_{chat_id}", context=context) as session:
            said = self._input(text, session.conversation_id, context)
            with conversation.async_get_chat_log(self.hass, session, said) as log:
                return await conversation.async_handle_sentence_triggers(self.hass, said, log)
