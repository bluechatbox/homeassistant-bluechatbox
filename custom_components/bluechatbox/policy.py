"""What a command would do, decided before it runs.

Home Assistant matches a sentence to an intent (turn on, set temperature, ...). This looks at that intent and at
everything it would reach, and puts it in one of three levels:

- READ: only answers a question.
- EVERYDAY: lights, climate, TV, fans, blinds and the like.
- SENSITIVE: locks, garage doors, gates, doors, windows, alarms, valves, sirens, scripts and automations, whatever
  the owner added in the options, and anything this doesn't recognise.

It never runs anything, and when in doubt it says SENSITIVE.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import IntEnum
from typing import Any

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import intent

ASSISTANT = "conversation"


class Level(IntEnum):
    """How careful to be with a command."""

    READ = 0
    EVERYDAY = 1
    SENSITIVE = 2


READ_INTENTS = frozenset({
    "HassGetState", "HassClimateGetTemperature", "HassGetWeather", "HassGetCurrentTime", "HassGetCurrentDate",
    "HassTimerStatus", "HassNevermind", "HassRespond", "HassShoppingListLastItems",
})
# These can reach any kind of device, so what they'd reach decides.
MOVING_INTENTS = frozenset({
    "HassTurnOn", "HassTurnOff", "HassToggle", "HassSetPosition", "HassStopMoving", "HassOpenCover", "HassCloseCover",
})
# These only ever reach one harmless kind of device.
EVERYDAY_INTENTS = frozenset({
    "HassLightSet", "HassClimateSetTemperature", "HassClimateSetFanMode", "HassFanSetSpeed", "HassHumidifierSetpoint",
    "HassHumidifierMode", "HassMediaNext", "HassMediaPause", "HassMediaPrevious", "HassMediaSearchAndPlay",
    "HassMediaUnpause", "HassMediaPlayerMute", "HassMediaPlayerUnmute", "HassSetVolume", "HassSetVolumeRelative",
    "HassVacuumStart", "HassVacuumReturnToBase", "HassVacuumCleanArea", "HassListAddItem", "HassListCompleteItem",
    "HassListRemoveItem", "HassShoppingListAddItem", "HassShoppingListCompleteItem", "HassBroadcast",
    "HassStartTimer", "HassCancelTimer", "HassCancelAllTimers", "HassIncreaseTimer", "HassDecreaseTimer",
    "HassPauseTimer", "HassUnpauseTimer",
})

SENSITIVE_DOMAINS = frozenset({"lock", "alarm_control_panel", "valve", "siren", "script", "automation", "lawn_mower"})
_KIND = {
    "HassLight": "light", "HassClimate": "climate", "HassFan": "fan", "HassHumidifier": "humidifier",
    "HassMedia": "media_player", "HassSetVolume": "media_player", "HassVacuum": "vacuum",
}
HARMLESS_COVERS = frozenset({"awning", "blind", "curtain", "damper", "shade", "shutter"})


def state_is_sensitive(
    hass: HomeAssistant, state: State | None, always_ask: Iterable[str] = (), _seen: set[str] | None = None
) -> bool:
    """Whether moving this device needs a yes first. Looks inside groups and scenes."""
    if state is None:
        return False
    seen = _seen if _seen is not None else set()
    if state.entity_id in seen:
        return False
    seen.add(state.entity_id)
    if state.entity_id in set(always_ask) or state.domain in SENSITIVE_DOMAINS:
        return True
    # A cover that doesn't say what it is could be a garage door.
    if state.domain == "cover" and state.attributes.get("device_class") not in HARMLESS_COVERS:
        return True
    members = state.attributes.get("entity_id")
    if isinstance(members, (list, tuple, set)):
        for m in members:
            if str(m).split(".")[0] in SENSITIVE_DOMAINS:
                return True
            if state_is_sensitive(hass, hass.states.get(str(m)), always_ask, seen):
                return True
    return False


def targets(hass: HomeAssistant, result: Any) -> list[State] | None:
    """Every device the intent could reach (more, never fewer, than the intent itself picks)."""
    slots = {e.name: e.value for e in result.entities_list}

    def many(name: str) -> set[str] | None:
        v = slots.get(name)
        if not v:
            return None
        return {str(x) for x in v} if isinstance(v, (list, tuple, set)) else {str(v)}

    name = slots.get("name")
    constraints = intent.MatchTargetsConstraints(
        name=None if name == "all" else name,
        area_name=slots.get("area"),
        floor_name=slots.get("floor"),
        domains=many("domain"),
        device_classes=many("device_class"),
        assistant=ASSISTANT,
        allow_duplicate_names=True,
    )
    if not constraints.has_constraints:
        return None
    return list(intent.async_match_targets(hass, constraints).states)


def level_of(hass: HomeAssistant, result: Any, always_ask: Iterable[str] = ()) -> Level:
    """How careful to be with one matched intent."""
    name = result.intent.name
    if name in READ_INTENTS:
        return Level.READ
    if name not in MOVING_INTENTS and name not in EVERYDAY_INTENTS:
        return Level.SENSITIVE  # an intent someone added: we can't know what it does
    found = targets(hass, result)
    if name in EVERYDAY_INTENTS:
        # Only the owner's own "always ask" list can make these careful.
        asks = set(always_ask)
        if found:
            return Level.SENSITIVE if any(s.entity_id in asks for s in found) else Level.EVERYDAY
        # "Set it to 70" names nothing: careful if a listed device of that kind could be the one.
        kind = next((d for p, d in _KIND.items() if name.startswith(p)), None)
        return Level.SENSITIVE if kind and any(a.startswith(f"{kind}.") for a in asks) else Level.EVERYDAY
    if not found:
        return Level.SENSITIVE  # it would do something and we can't tell to what
    return Level.SENSITIVE if any(state_is_sensitive(hass, s, always_ask) for s in found) else Level.EVERYDAY
