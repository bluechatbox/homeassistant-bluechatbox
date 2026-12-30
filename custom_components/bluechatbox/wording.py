"""Everyday words for things: "the TV", "the thermostat", "the lights".

Home Assistant matches sentences against the exact names of devices. People don't talk like that, so when nothing
matches, this offers the same sentence with the device's own name in it. It only changes words: what comes out is
matched and checked by policy.py like anything a person typed. English only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.core import HomeAssistant, State

from .policy import ASSISTANT

_THE = r"(?:\b(?:the|my|our)\s+)?"
_TV = re.compile(_THE + r"\b(?:tv|telly|television)\b", re.I)
_CLIMATE = re.compile(_THE + r"\b(?:thermostat|air con(?:ditioner|ditioning)?|a/?c|heating|heat)\b", re.I)
_VACUUM = re.compile(_THE + r"\b(?:robot vacuum|vacuum cleaner|vacuum|robot|roomba|hoover)\b", re.I)
_GARAGE = re.compile(_THE + r"\bgarage(?: door)?\b", re.I)
_LOCK = re.compile(_THE + r"\b(?:door lock|lock|door)\b", re.I)
_SET_TEMP = re.compile(r"^(?:set|change|put|turn|make)\s+(?:the\s+)?(?:temperature|temp)\s+(?:up\s+|down\s+)?to\s+(\d+(?:\.\d+)?)\s*(?:degrees?|°|f|c)*$", re.I)
_ASK_TEMP = re.compile(r"^(?:what(?:'s| is) the (?:temperature|temp)(?: in here| inside| at home)?|how (?:warm|cold|hot) is it(?: in here| inside| at home)?)$", re.I)
_PLAYER = re.compile(r"^(pause|resume|unpause|mute|unmute)(?: it| the music| music)?$", re.I)
_SKIP = {"group", "all"}
CONTROLLABLE = {
    "alarm_control_panel", "climate", "cover", "fan", "humidifier", "input_boolean", "light", "lock", "media_player", "scene",
    "script", "switch", "vacuum", "valve", "lawn_mower", "button", "input_button", "camera", "sensor", "binary_sensor",
}


@dataclass
class Reworded:
    """Other ways to say it, best first; or the devices it could have meant, when there are several."""

    tries: list[str] = field(default_factory=list)
    which: list[str] = field(default_factory=list)


def clean(text: str) -> str:
    """The sentence without the small things that keep it from matching."""
    t = re.sub(r"\s+", " ", text.replace("’", "'")).strip().rstrip("?!. ")
    t = re.sub(r"^(?:please|can you|could you|would you|hey|ok)[,]?\s+(?:please\s+)?", "", t, flags=re.I)
    t = re.sub(r"[,]?\s+(?:please|thanks|thank you|for me)$", "", t, flags=re.I)
    return re.sub(r"\bwhats\b", "what's", t, flags=re.I)


def shared(hass: HomeAssistant, domain: str | None = None) -> list[State]:
    """The devices exposed to Assist."""
    return [s for s in hass.states.async_all(domain) if async_should_expose(hass, ASSISTANT, s.entity_id)]


def _pick(found: list[State], text: str) -> list[State]:
    """Those the sentence also names ("the bedroom TV"), if any."""
    said = set(re.findall(r"\w+", text.casefold()))
    names = [(s, set(re.findall(r"\w+", s.name.casefold()))) for s in found]
    few = said - {"the", "tv", "door", "garage", "lock", "room", "in", "off", "on", "to"}
    return [s for s, n in names if n and n <= said] or [s for s, n in names if n & few] or found


def reword(hass: HomeAssistant, text: str) -> Reworded:
    """What the person may have meant."""
    out, t = Reworded(), clean(text)
    if not hass.config.language.startswith("en"):
        return out
    if t != text:
        out.tries.append(t)
    for pattern, to in (
        (r"^(?:turn|switch) (on|off) (?:all )?(?:the |my )?lights$", r"turn \1 all the lights"),
        (r"^(?:all )?(?:the )?lights (on|off)$", r"turn \1 all the lights"),
        (r"^(?:dim|brighten|set|turn) (?:the )?(.+?) (?:up |down )?to (\d+) ?(?:%|percent)$", r"set \1 brightness to \2%"),
    ):
        if re.match(pattern, t, re.I):
            out.tries.append(re.sub(pattern, to, t, flags=re.I))

    def use(found: list[State], say) -> None:
        found = _pick(found, t)
        if len(found) == 1:
            out.tries.append(say(found[0].name))
        elif found:
            out.which = [s.name for s in found]

    players = shared(hass, "media_player")
    if m := _SET_TEMP.match(t):
        use(shared(hass, "climate"), lambda n: f"set {n} to {m[1]}")
    elif _ASK_TEMP.match(t):
        use(shared(hass, "climate"), lambda n: f"what's the {n} temperature")
    elif m := _PLAYER.match(t):
        use([s for s in players if s.state in ("playing", "paused", "on", "idle")], lambda n: f"{m[1]} {n}")
    elif _TV.search(t):
        tvs = [s for s in players if s.attributes.get("device_class") == "tv" or re.search(r"\btv\b", s.name, re.I)]
        if not tvs and len(players) == 1 and players[0].attributes.get("device_class") not in ("speaker", "receiver"):
            tvs = players
        said = set(re.findall(r"\w+", t.casefold()))
        if named := [s for s in players if (n := set(re.findall(r"\w+", s.name.casefold())) - {"tv"}) and n <= said]:
            tvs = named
        # "the living room TV" can be a player called Living Room, whatever kind it says it is.
        use(tvs, lambda n: _swap(_TV, t, n))
    elif _CLIMATE.search(t):
        use(shared(hass, "climate"), lambda n: re.sub(r"\s*(?:degrees?|°\s*[fc]?)$", "", _swap(_CLIMATE, t, n), flags=re.I))
    elif _VACUUM.search(t):
        use(shared(hass, "vacuum"), lambda n: _swap(_VACUUM, t, n))
    elif _GARAGE.search(t) and re.search(r"\b(?:open|close|shut|closed)\b", t, re.I):
        use([s for s in shared(hass, "cover") if s.attributes.get("device_class") == "garage"], lambda n: _swap(_GARAGE, t, n))
    elif re.search(r"\b(?:un)?lock(?:ed)?\b", t, re.I) and _LOCK.search(re.sub(r"^(?:un)?lock\b", "", t, flags=re.I)):
        verb = re.match(r"^(?:un)?lock\b", t, re.I)
        head, tail = (t[:verb.end()], t[verb.end():]) if verb else ("", t)
        use(shared(hass, "lock"), lambda n: f"{head} {_swap(_LOCK, tail, n)}".strip())
    out.tries = [x for i, x in enumerate(out.tries) if x and x != text and x not in out.tries[:i]]
    return out


def _swap(what: re.Pattern[str], text: str, name: str) -> str:
    """The sentence with the device's name in place of the everyday word, and without words the name repeats."""
    m = what.search(text)
    if not m:
        return text
    before, after = text[:m.start()].rstrip(), text[m.end():]
    words = set(re.findall(r"\w+", name.casefold())) | {"the", "my", "our"}
    parts = before.split(" ")
    while len(parts) > 1 and re.sub(r"\W", "", parts[-1]).casefold() in words:
        parts.pop()
    return f"{' '.join(parts)} {name}{after}".strip()


def not_shared(hass: HomeAssistant, text: str) -> str | None:
    """The name of a device the sentence mentions that Home Assistant has but doesn't share with Assist."""
    said = f" {' '.join(re.findall(r'\w+', text.casefold()))} "
    best = None
    for s in hass.states.async_all(CONTROLLABLE):
        name = " ".join(re.findall(r"\w+", s.name.casefold()))
        if len(name) < 3 or name in _SKIP or f" {name} " not in said:
            continue
        if async_should_expose(hass, ASSISTANT, s.entity_id):
            return None
        if best is None or len(name) > len(best):
            best = s.name
    return best


def some_names(hass: HomeAssistant, most: int = 8) -> list[str]:
    """A few things to try, one kind after another so the list isn't all lights."""
    kinds: dict[str, list[str]] = {}
    for s in shared(hass):
        if s.domain in ("light", "climate", "media_player", "lock", "cover", "fan", "switch", "vacuum", "scene"):
            kinds.setdefault(s.domain, []).append(s.name)
    out: list[str] = []
    while any(kinds.values()) and len(out) < most:
        for names in kinds.values():
            if names and len(out) < most and (n := names.pop(0)) not in out:
                out.append(n)
    return out
