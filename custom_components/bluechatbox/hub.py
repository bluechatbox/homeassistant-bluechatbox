"""The connection to BlueChatBox.

It runs in a thread of its own with its own event loop, so reading files, encrypting and waiting for messages never
hold up Home Assistant. Methods named ``async_…`` are called from Home Assistant's loop; the ones starting with
``_w_`` run in the connection's own loop.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import shutil
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send

from . import e2e as e2e_mod
from .client import (
    BcbAuthError, BcbClient, BcbError, BcbRefusedError, BcbRemovedError, load_state, message_id, save_state,
)
from .const import BUTTON_SECONDS, LATE_SECONDS, MAX_FILE_BYTES, PLUGIN, REQUEST_SECONDS, SIGNAL_GROUPS, SIGNAL_STATUS, VERSION

_LOGGER = logging.getLogger(__name__)
_POLL_SECONDS = 25
_BACKOFF = (2, 5, 15, 30, 60)
_AUTH_TRIES = 6  # refused sign-ins in a row before the owner is told to connect again
_REMOVED_GAP = 2.0
_TOKENS = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)|\[file:([^\]|]*)\|(\d+)\|([^\]]*)\]\((https?://[^)\s]+)\)")


@dataclass
class Incoming:
    """A message for the home, already checked: who really sent it, and that it was readable."""

    chat_id: str
    message_id: str
    text: str
    user_id: str
    name: str
    username: str
    is_owner: bool
    is_group: bool
    addressed: bool = True  # in a group: @mentioned or called by name
    is_reply: bool = False  # in a group: a reply to one of the home's messages
    answered_button: str | None = None
    late: bool = False  # sent a while ago, while Home Assistant was off


@dataclass
class Buttons:
    """Buttons under a message the home sent."""

    message_id: str
    chat_id: str
    kind: str  # "alert" or "confirm"
    text: str
    items: list[dict[str, Any]] = field(default_factory=list)  # label, reply, action
    data: dict[str, Any] = field(default_factory=dict)
    expires: float = 0.0


def norm(text: str) -> str:
    """Text compared the way a person would: case and spaces don't matter."""
    return re.sub(r"\s+", " ", text or "").strip().casefold()


class Hub:
    """One home on BlueChatBox."""

    def __init__(self, hass: HomeAssistant, folder: Path) -> None:
        self.hass = hass
        self.folder = folder
        self.connected = False
        self.groups: dict[str, str] = {}
        self.people: dict[str, dict[str, str]] = {}
        self.on_message: Callable[[Incoming], Awaitable[None]] | None = None
        self.on_decision: Callable[[dict[str, Any], str], Awaitable[None]] | None = None
        self.on_auth_failed: Callable[[str], None] | None = None
        self.on_auth_ok: Callable[[], None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop = False
        self._forgotten = False
        self._poll: asyncio.Task | None = None
        self._client: BcbClient | None = None
        self._e2e: Any = None
        self._state: dict[str, Any] = {}
        self._me: dict[str, str] = {}
        self._cursor: dict[str, int] = {}
        self._seen: dict[str, float] = {}
        self._sent: dict[str, list[str]] = {}
        self._buttons: dict[str, Buttons] = {}
        self._plain_skips = 0.0
        self._resynced: set[str] = set()
        self._resyncing = False
        self._tasks: set[asyncio.Task] = set()

    # -- called from Home Assistant -------------------------------------------------------------------------------

    @property
    def owner_id(self) -> str:
        return str(self._state.get("owner_user_id") or "")

    @property
    def owner_name(self) -> str:
        return str(self._state.get("owner_name") or "the owner")

    @property
    def owner_chat(self) -> str:
        return str(self._state.get("owner_chat_id") or "")

    @property
    def name(self) -> str:
        return str(self._state.get("agent_name") or "Home")

    async def async_start(self) -> None:
        """Connect. Raises BcbAuthError when the home has to be connected again, BcbError when it can't be reached."""
        ready = threading.Event()

        def run() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._loop.call_soon(ready.set)
            try:
                self._loop.run_forever()
            finally:
                self._loop.close()

        self._thread = threading.Thread(target=run, name="bluechatbox", daemon=True)
        self._thread.start()
        await self.hass.async_add_executor_job(ready.wait)
        try:
            await self._run(self._w_connect())
        except BaseException:
            await self.async_stop()
            raise

    async def async_stop(self) -> None:
        """Disconnect and end the thread."""
        self._stop = True
        if self._loop is None or self._thread is None:
            return
        try:
            await self._run(self._w_close())
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            await self.hass.async_add_executor_job(self._thread.join, 10)
            self._loop = None

    async def async_send(
        self, chat_id: str, text: str, *, reply_to: str | None = None, image: tuple[bytes, str] | None = None,
        buttons: list[dict[str, Any]] | None = None, kind: str = "alert", data: dict[str, Any] | None = None,
        expires: float = BUTTON_SECONDS,
    ) -> str | None:
        """Send a message, with a photo and buttons if given. Returns its id."""
        return await self._run(self._w_send(chat_id, text, reply_to, image, buttons, kind, data or {}, expires))

    async def async_typing(self, chat_id: str, on: bool) -> None:
        """Show or hide "typing…"."""
        await self._run(self._w_typing(chat_id, on))

    async def async_ask_owner(self, chat_id: str, user_id: str, tool: str, summary: str, details: str, *,
                              read_only: bool, destructive: bool, request: dict[str, Any]) -> str:
        """Put someone's request in a group to the owner: "allowed", "declined" or "pending"."""
        return await self._run(self._w_ask(chat_id, user_id, tool, summary, details, read_only, destructive, request))

    def find_buttons(self, m: Incoming) -> tuple[Buttons, dict[str, Any]] | None:
        """The button a message answers, if any. The words count, not the server's say-so about which was tapped."""
        now, said = time.time(), norm(m.text)
        for b in reversed(list(self._buttons.values())):
            if b.chat_id != m.chat_id or b.expires < now:
                continue
            if m.is_group and m.answered_button != b.message_id:
                continue  # in a group, a "yes" someone types isn't a tap
            for item in b.items:
                if norm(item["reply"]) == said:
                    return b, item
        return None

    async def async_drop_buttons(self, mid: str) -> None:
        """These buttons were answered."""
        await self._run(self._w_drop_buttons(mid))

    async def async_accept_encryption_off(self) -> None:
        """The person running Home Assistant accepts that encryption is off."""
        await self.hass.async_add_executor_job(e2e_mod.accept_off_locally, self.folder / "e2e")

    # -- between the two loops -------------------------------------------------------------------------------------

    async def _run(self, coro: Coroutine[Any, Any, Any]) -> Any:
        if self._loop is None or not self._loop.is_running():
            coro.close()
            raise BcbError("Not connected to BlueChatBox")
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, self._loop))

    def _to_hass(self, target: Callable[..., Awaitable[None]] | None, *args: Any) -> None:
        if target is None:
            return

        @callback
        def go() -> None:
            self.hass.async_create_task(target(*args), "bluechatbox message")  # type: ignore[arg-type]

        self.hass.loop.call_soon_threadsafe(go)

    def _signal(self, signal: str) -> None:
        self.hass.loop.call_soon_threadsafe(async_dispatcher_send, self.hass, signal)

    def _set_connected(self, on: bool) -> None:
        if on != self.connected:
            self.connected = on
            self._signal(SIGNAL_STATUS)

    # -- the connection's own loop ---------------------------------------------------------------------------------

    def _save(self, state: dict[str, Any] | None = None) -> None:
        if self._forgotten:
            return
        try:
            save_state(self.folder, state or self._state)
        except OSError as e:
            _LOGGER.warning("Couldn't save BlueChatBox's state: %s", e)

    async def _w_connect(self) -> None:
        state = load_state(self.folder)
        if not state or not state.get("refresh_token") or not state.get("owner_chat_id"):
            raise BcbAuthError("Not connected to BlueChatBox")
        self._state = state
        try:  # Home Assistant runs one copy of this, so a lock left behind by a crash is stale
            (self.folder / "e2e" / "lock").unlink()
        except OSError:
            pass
        self._client = BcbClient(state, self._save)
        try:
            who = await self._client.call("whoami") or {}
        except BcbRemovedError:
            await self._w_if_removed()
            raise BcbRefusedError("BlueChatBox refused this home's sign-in") from None
        except BcbError:
            raise
        except Exception as e:
            raise BcbError(f"Couldn't reach BlueChatBox: {e}") from e
        # The person approved during setup is the only one who can ever be the owner here.
        if str((who.get("owner") or {}).get("user_id") or "") != self.owner_id:
            raise BcbAuthError("This home is no longer linked to the person who set it up")
        self._me = {k: str(who.get(k) or "") for k in ("user_id", "username", "name")}
        self._cursor = {k: int(v) for k, v in (state.get("cursor") or {}).items()}
        self.groups = dict(state.get("groups") or {})
        self.people = dict(state.get("people") or {})
        self._sent = {k: list(v) for k, v in (state.get("sent") or {}).items()}
        self._buttons = {b["message_id"]: Buttons(**b) for b in state.get("buttons") or [] if b["expires"] > time.time()}
        await self._w_start_e2e()
        try:
            await self._client.call("set_capabilities", {
                "groups": True, "e2e_signed_off": True, "plugin": PLUGIN, "plugin_version": VERSION,
            }, timeout=20)
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("set_capabilities: %s", e)
        await self._w_refresh_groups()
        if not self._cursor:
            await self._w_skip_old()
        self._poll = asyncio.ensure_future(self._w_poll())
        self._set_connected(True)

    async def _w_close(self) -> None:
        for t in [self._poll, *self._tasks]:
            if t:
                t.cancel()
        if self._client and self._client.e2e:
            self._client.e2e.release()
        if self._client:
            await self._client.aclose()
        self._set_connected(False)

    def _w_task(self, coro: Coroutine[Any, Any, Any]) -> None:
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _w_if_removed(self) -> None:
        """BlueChatBox said the home was removed. Its sign-in is given up only when it says so twice."""
        await asyncio.sleep(_REMOVED_GAP)
        try:
            await self._client.call_raw("whoami")
        except BcbRemovedError:
            self._forgotten = True
            if self._client.e2e:
                self._client.e2e.release()
            shutil.rmtree(self.folder, ignore_errors=True)
            raise
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("asking again: %s", e)

    # Encryption

    async def _w_start_e2e(self) -> None:
        assert self._client
        e = e2e_mod.E2e(self._client, self._state, self.folder / "e2e", self._save)
        e.is_pair_chat = lambda c: c == self.owner_chat

        def ready() -> None:
            self._e2e = e
            self._w_task(self._w_resync(None))

        e.on_ready = ready
        self._client.e2e = e  # guards sends from the start, whether or not encryption starts
        try:
            if await e.start():
                ready()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("BlueChatBox encryption: %s", err)

    async def _w_resync(self, items: list[dict[str, Any]] | None) -> None:
        """The owner switched encryption: join the new group and say so."""
        e = self._e2e
        if self._client and self._client.e2e:
            self._client.e2e.forget()
        if not e or self._resyncing:
            return
        self._resyncing = True
        try:
            for it in items or await e.resync_pending():
                key = f"{it.get('chat_id')}|{it.get('since') or ''}"
                if key in self._resynced or not await e.prepare_resync():
                    continue
                await e.resync_done(str(it.get("chat_id")), str(it["since"]) if it.get("since") else None)
                self._resynced.add(key)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("encryption resync: %s", err)
        finally:
            self._resyncing = False

    # Receiving

    async def _w_skip_old(self) -> None:
        """Start from now: nothing sent before the home was connected is acted on."""
        try:
            r = await self._client.call("wait_for_messages", {"timeout_seconds": 1}, timeout=30) or {}
            for m in r.get("messages") or []:
                self._cursor[str(m["chat_id"])] = max(self._cursor.get(str(m["chat_id"]), 0), int(m.get("seq") or 0))
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("first read: %s", e)
        self._state["cursor"] = dict(self._cursor)
        self._save()

    async def _w_poll(self) -> None:
        tries = refused = 0
        while not self._stop:
            try:
                args: dict[str, Any] = {
                    "after_seq_by_chat": self._cursor, "timeout_seconds": _POLL_SECONDS, "include_chat_events": True,
                }
                if isinstance(self._state.get("events_after"), int):
                    args["chat_events_after"] = self._state["events_after"]
                r = await self._client.call("wait_for_messages", args, timeout=_POLL_SECONDS + 35) or {}
                if refused >= _AUTH_TRIES and self.on_auth_ok:
                    self.hass.loop.call_soon_threadsafe(self.on_auth_ok)
                tries = refused = 0
                self._set_connected(True)
                for m in r.get("messages") or []:
                    try:
                        await self._w_message(m)
                    except Exception:
                        _LOGGER.exception("Couldn't handle a BlueChatBox message")
                if r.get("messages"):
                    self._state["cursor"] = dict(self._cursor)
                    self._save()
                if r.get("e2e_resync"):
                    self._w_task(self._w_resync(r["e2e_resync"]))
                for ev in r.get("chat_events") or []:
                    try:
                        await self._w_event(ev)
                    except Exception:
                        _LOGGER.exception("Couldn't handle a BlueChatBox event")
                after = r.get("chat_events_after")
                if isinstance(after, int) and after != self._state.get("events_after"):
                    self._state["events_after"] = after
                    self._save()
            except asyncio.CancelledError:
                return
            except Exception as e:  # noqa: BLE001
                if isinstance(e, BcbRemovedError):
                    try:
                        await self._w_if_removed()
                    except BcbRemovedError:
                        self._w_auth_failed(e)
                        return
                if isinstance(e, BcbAuthError):
                    refused += 1
                    if refused == _AUTH_TRIES:
                        self._w_auth_failed(e)
                delay = _BACKOFF[min(tries, len(_BACKOFF) - 1)]
                tries += 1
                if tries == 3:
                    self._set_connected(False)
                    _LOGGER.warning("Lost the connection to BlueChatBox, still trying: %s", e)
                await asyncio.sleep(delay)

    def _w_auth_failed(self, e: Exception) -> None:
        self._set_connected(False)
        _LOGGER.error("BlueChatBox: %s", e)
        if self.on_auth_failed:
            self.hass.loop.call_soon_threadsafe(self.on_auth_failed, str(e))

    async def _w_message(self, m: dict[str, Any]) -> None:
        cid, mid = str(m.get("chat_id") or ""), str(m.get("id") or "")
        self._cursor[cid] = max(self._cursor.get(cid, 0), int(m.get("seq") or 0))
        if not cid or not mid or mid in self._seen:
            return
        self._seen[mid] = time.time()
        if len(self._seen) > 2000:
            self._seen = dict(list(self._seen.items())[-1000:])
        sender = m.get("sender") or {}
        uid = str(sender.get("user_id") or "")
        if not uid or uid == self._me["user_id"] or sender.get("is_agent"):
            return
        owner = uid == self.owner_id
        group = cid != self.owner_chat  # a chat known here as the owner's is never a group, whatever the server says
        if group and m.get("chat_kind") != "group":
            return
        if not group:
            if not owner:
                return
            e = self._client.e2e
            if e and not await e.inbound_ok(m):  # in an encrypted chat a plain message isn't the owner's word
                if time.time() - self._plain_skips > 3600:
                    self._plain_skips = time.time()
                    await self._w_send(cid, "A message here arrived without encryption, so I didn't act on it. If it was "
                                            "yours, please send it again.", None, None, None, "alert", {}, 0)
                return
        name = str(sender.get("name") or (self.owner_name if owner else "") or "Someone")
        username = str(sender.get("username") or "").lstrip("@")
        if group:
            await self._w_note_group(cid, uid, name, username)
        text = _TOKENS.sub("", str(m.get("content") or "")).strip()
        if not text:
            return
        addressed, text = self._address(text) if group else (True, text)
        reply = str(m.get("reply_to") or "")
        ab = m.get("answered_button")
        self._to_hass(self.on_message, Incoming(
            chat_id=cid, message_id=mid, text=text, user_id=uid, name=name, username=username, is_owner=owner,
            is_group=group, addressed=addressed, is_reply=bool(reply) and reply in self._sent.get(cid, []),
            answered_button=str(ab) if ab else None, late=_age(m.get("created_at")) > LATE_SECONDS,
        ))

    def _address(self, text: str) -> tuple[bool, str]:
        """Whether a group message is for the home, and the message without its name. The name counts only at the
        start: people say "home" all the time."""
        user, name = re.escape(self._me["username"]), re.escape(self._me["name"] or self.name)
        if user and re.search(rf"@{user}\b", text, re.I):
            return True, re.sub(rf"\s*@{user}\b[,:]?\s*", " ", text, flags=re.I).strip()
        m = re.match(rf"^(?:hey |ok |hi )?@?{name}\s*[,:]\s*(.+)$", text, re.I | re.S)
        return (True, m.group(1).strip()) if m else (False, text)

    async def _w_note_group(self, cid: str, uid: str, name: str, username: str) -> None:
        changed = False
        if cid not in self.groups:
            await self._w_refresh_groups()
            self.groups.setdefault(cid, "BlueChatBox group")
            changed = True
            self._signal(SIGNAL_GROUPS)
        if uid != self.owner_id and self.people.get(uid) != {"name": name, "username": username}:
            self.people = {**self.people, uid: {"name": name, "username": username}}
            changed = True
        if changed:
            self._state["groups"], self._state["people"] = self.groups, self.people
            self._save()

    async def _w_refresh_groups(self) -> None:
        try:
            r = await self._client.call("list_chats", {}, timeout=30) or {}
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("list_chats: %s", e)
            return
        found = {
            str(c["id"]): str(c.get("name") or "BlueChatBox group")
            for c in r.get("chats") or [] if not c.get("is_direct_message") and c.get("id") != self.owner_chat
        }
        if found != self.groups:
            self.groups = found
            self._state["groups"] = found
            self._save()
            self._signal(SIGNAL_GROUPS)

    async def _w_event(self, ev: dict[str, Any]) -> None:
        kind = str(ev.get("type") or "")
        if kind == "e2e.resync":
            await self._w_resync(None)
        elif kind in ("action.decided", "action.expired"):
            waiting = self._state.get("requests") or {}
            req = waiting.pop(str(ev.get("request_id") or ""), None)
            self._save()
            if req and time.time() - req["at"] < REQUEST_SECONDS:
                decision = "expired" if kind == "action.expired" else str(ev.get("decision") or "")
                self._to_hass(self.on_decision, req, decision)

    # Sending

    async def _w_send(
        self, chat_id: str, text: str, reply_to: str | None, image: tuple[bytes, str] | None,
        buttons: list[dict[str, Any]] | None, kind: str, data: dict[str, Any], expires: float,
    ) -> str | None:
        assert self._client
        if chat_id != self.owner_chat and chat_id not in self.groups:
            raise BcbError("That isn't one of this home's chats")
        text = text.strip()
        mid: str | None = None
        if image:
            blob, mime = image
            if len(blob) > MAX_FILE_BYTES:
                raise BcbError("The picture is over 10 MB")
            args: dict[str, Any] = {
                "chat_id": chat_id, "data_base64": base64.b64encode(blob).decode(), "mime_type": mime,
                "filename": f"picture.{mime.split('/')[-1].replace('jpeg', 'jpg')}",
            }
            if text and not buttons and len(text) <= 3900:
                args["caption"], text = text, ""
            mid = message_id(await self._client.call("send_file", args, timeout=120))
            self._note_sent(chat_id, mid)
        items: list[dict[str, Any]] = []
        if buttons:
            now = time.time()
            taken = {norm(i["reply"]) for b in self._buttons.values() if b.chat_id == chat_id and b.expires > now for i in b.items}
            for b in buttons[:6]:
                label = str(b["label"]).strip()[:40]
                # Which button was tapped is read from the words, so no two live buttons in a chat share them.
                reply, n = label, 2
                while norm(reply) in taken:
                    reply, n = f"{label} ({n})", n + 1
                taken.add(norm(reply))
                items.append({"label": label, "reply": reply, "action": b.get("action")})
        parts = _split(text) if text else []
        for i, part in enumerate(parts):
            args = {"chat_id": chat_id, "content": part}
            if reply_to and i == 0:
                args["reply_to"] = reply_to
            if items and i == len(parts) - 1:
                args["buttons"] = [{"label": x["label"], "reply": x["reply"]} for x in items]
            try:
                r = await self._client.call("send_message", args)
            except BcbError as e:
                if "reply_to" not in args or not re.search(r"reply|isn't in this chat", str(e), re.I):
                    raise
                args.pop("reply_to")
                r = await self._client.call("send_message", args)
            mid = message_id(r)
            self._note_sent(chat_id, mid)
        if items and mid:
            self._buttons[mid] = Buttons(mid, chat_id, kind, text, items, data, time.time() + expires)
            self._save_buttons()
        return mid

    def _note_sent(self, chat_id: str, mid: str | None) -> None:
        if mid and chat_id != self.owner_chat:
            self._sent.setdefault(chat_id, []).append(mid)
            del self._sent[chat_id][:-100]
            self._state["sent"] = self._sent
            self._save()

    def _save_buttons(self) -> None:
        now = time.time()
        live = {k: b for k, b in self._buttons.items() if b.expires > now}
        self._buttons = dict(list(live.items())[-200:])
        self._state["buttons"] = [vars(b) for b in self._buttons.values()]
        self._save()

    async def _w_drop_buttons(self, mid: str) -> None:
        if self._buttons.pop(mid, None):
            self._save_buttons()

    async def _w_typing(self, chat_id: str, on: bool) -> None:
        try:
            await self._client.call("set_typing", {"chat_id": chat_id, "typing": on}, timeout=10)
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("typing: %s", e)

    async def _w_ask(self, chat_id: str, user_id: str, tool: str, summary: str, details: str, read_only: bool,
                     destructive: bool, request: dict[str, Any]) -> str:
        r = await self._client.call("ask_owner", {
            "chat_id": chat_id, "requester_id": user_id, "tool": tool, "summary": summary[:300], "details": details[:4000],
            "read_only": read_only, "destructive": destructive, "open_world": False,
        }) or {}
        decision = str(r.get("decision") or "declined")
        if decision == "pending" and r.get("request_id"):
            now = time.time()
            waiting = {k: v for k, v in (self._state.get("requests") or {}).items() if now - v["at"] < REQUEST_SECONDS}
            waiting[str(r["request_id"])] = {**request, "at": now}
            self._state["requests"] = waiting
            self._save()
        return decision


def _age(created_at: Any) -> float:
    """How many seconds ago a message was sent; 0 when that isn't known."""
    try:
        return time.time() - datetime.fromisoformat(str(created_at)).timestamp()
    except ValueError:
        return 0.0


def _split(text: str, limit: int = 3900) -> list[str]:
    out, rest = [], text.strip()
    while len(rest) > limit:
        cut = max(rest.rfind("\n", 0, limit), rest.rfind(" ", 0, limit))
        cut = cut if cut > limit // 2 else limit
        out.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    return [*out, rest] if rest else out
