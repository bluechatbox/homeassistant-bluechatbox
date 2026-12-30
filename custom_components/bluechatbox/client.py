"""BlueChatBox client: the home's account, its sign-in and calls to BlueChatBox.

Talks only to https://bluechatbox.com. The home's own sign-in (never the owner's) is kept in Home Assistant's
.storage/bluechatbox folder, readable only by the user Home Assistant runs as.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from .const import VERSION

DEFAULT_BASE = "https://bluechatbox.com"
USER_AGENT = f"homeassistant-bluechatbox/{VERSION}"


class BcbError(Exception):
    """A BlueChatBox call failed."""


class BcbAuthError(BcbError):
    """The home has to be connected again."""


class BcbRefusedError(BcbAuthError):
    """BlueChatBox refused the sign-in. Once can be a hiccup there."""


class BcbRemovedError(BcbAuthError):
    """BlueChatBox says the home's account is gone: its owner removed it."""


def load_state(folder: Path) -> dict[str, Any] | None:
    """Read the saved sign-in, or None."""
    try:
        return json.loads((folder / "state.json").read_text())
    except (OSError, ValueError):
        return None


def save_state(folder: Path, state: dict[str, Any]) -> None:
    """Write the sign-in in one step, readable only by this user."""
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    tmp = folder / "state.json.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, folder / "state.json")


def _headers(token: str | None = None) -> dict[str, str]:
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": USER_AGENT,
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _parse_rpc(text: str) -> dict[str, Any]:
    """MCP answers either as JSON or as a one-event stream (``data: {...}``)."""
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(text)


async def sign_up(http: httpx.AsyncClient, name: str, owner: str | None = None) -> dict[str, Any]:
    """Create the home's account. With ``owner`` that person gets a request to approve it."""
    body: dict[str, Any] = {"type": "anonymous", "kind": "assistant", "name": name}
    if owner:
        body["owner"] = owner
    r = await http.post(f"{DEFAULT_BASE}/agent/identity", json=body, headers=_headers(), timeout=30.0)
    if r.status_code == 429:
        raise BcbError("too_many")
    if r.status_code >= 400:
        raise BcbError(f"Sign-up failed ({r.status_code}): {r.text[:200]}")
    d = r.json()
    creds, claim = d.get("credentials") or {}, d.get("claim") or {}
    return {
        "agent_id": d.get("agent_id"),
        "agent_name": d.get("name") or name,
        "access_token": creds.get("access_token"),
        "refresh_token": creds.get("refresh_token"),
        "access_expires_at": time.time() + int(creds.get("expires_in") or 3600),
        "claim_code": claim.get("code"),
        "claim_uri": claim.get("claim_uri"),
    }


class BcbClient:
    """Calls BlueChatBox tools as the home, renewing its sign-in when needed."""

    def __init__(
        self,
        state: dict[str, Any],
        persist: Callable[[dict[str, Any]], None],
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self.state = state
        self._persist = persist
        self._own_http = http is None
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=False)
        self._refresh_lock = asyncio.Lock()
        self._rpc_id = 0
        self.e2e: Any = None  # e2e.E2e, set by the hub

    async def aclose(self) -> None:
        if self._own_http:
            await self._http.aclose()

    def _fresh(self) -> bool:
        s = self.state
        return bool(s.get("access_token")) and float(s.get("access_expires_at") or 0) > time.time() + 60

    async def _access_token(self, stale: str | None = None) -> str:
        """The current sign-in; ``stale`` is one BlueChatBox just refused."""
        s = self.state
        if self._fresh() and s["access_token"] != stale:
            return s["access_token"]
        async with self._refresh_lock:
            if self._fresh() and s["access_token"] != stale:  # another call renewed it while we waited
                return s["access_token"]
            if not s.get("refresh_token"):
                raise BcbAuthError("Not connected to BlueChatBox")
            r = await self._http.post(
                f"{DEFAULT_BASE}/agent/token",
                # with its id, a removed home is told so
                json={"refresh_token": s["refresh_token"], **({"user_id": s["agent_id"]} if s.get("agent_id") else {})},
                headers=_headers(), timeout=30.0,
            )
            if r.status_code in (400, 401):
                if '"agent_removed"' in r.text:
                    raise BcbRemovedError("This home was removed in BlueChatBox")
                raise BcbRefusedError("BlueChatBox refused this home's sign-in")
            if r.status_code >= 400:
                raise BcbError(f"BlueChatBox sign-in renewal failed ({r.status_code})")
            t = r.json()
            # Each renewal also gives a new renewal key: save both at once.
            s["access_token"] = t["access_token"]
            s["refresh_token"] = t.get("refresh_token") or s["refresh_token"]
            s["access_expires_at"] = time.time() + int(t.get("expires_in") or 3600)
            self._persist(s)
            return s["access_token"]

    async def call(self, name: str, args: dict[str, Any] | None = None, timeout: float = 60.0) -> Any:
        """Call one tool. In an encrypted chat, e2e.E2e encrypts and decrypts here."""
        if self.e2e is not None:
            return await self.e2e.call(name, args or {}, timeout)
        return await self.call_raw(name, args, timeout)

    async def call_raw(self, name: str, args: dict[str, Any] | None = None, timeout: float = 60.0) -> Any:
        """Call one tool as is."""
        token: str | None = None
        for attempt in (0, 1):
            token = await self._access_token(stale=token)
            self._rpc_id += 1
            body = {
                "jsonrpc": "2.0",
                "id": self._rpc_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": args or {}},
            }
            r = await self._http.post(f"{DEFAULT_BASE}/mcp", json=body, headers=_headers(token), timeout=timeout)
            if r.status_code == 401 and attempt == 0:
                continue
            if r.status_code >= 400:
                raise BcbError(f"BlueChatBox {name} failed ({r.status_code}): {r.text[:200]}")
            msg = _parse_rpc(r.text)
            if msg.get("error"):
                raise BcbError(f"BlueChatBox {name}: {msg['error'].get('message', 'error')}")
            result = msg.get("result") or {}
            texts = [c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text"]
            if result.get("isError"):
                if texts and texts[0].startswith("agent_removed:"):
                    raise BcbRemovedError("This home was removed in BlueChatBox")
                raise BcbError(" ".join(texts) or f"BlueChatBox {name} failed")
            if "structuredContent" in result:
                return result["structuredContent"]
            try:
                return json.loads("\n".join(texts))
            except ValueError:
                return {"text": "\n".join(texts)}
        raise BcbRefusedError("BlueChatBox refused this home's sign-in")


def message_id(result: Any) -> str | None:
    """The id of a message that was just sent."""
    if isinstance(result, dict):
        msg = result.get("message")
        if isinstance(msg, dict) and msg.get("id"):
            return str(msg["id"])
        if result.get("id"):
            return str(result["id"])
    return None
