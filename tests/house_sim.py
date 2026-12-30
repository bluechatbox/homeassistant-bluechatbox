"""The rules, tested on a real Home Assistant with its demo house. Only BlueChatBox is faked.

Run inside Home Assistant's container:
  docker run --rm --entrypoint python3 -v "$PWD":/repo ghcr.io/home-assistant/home-assistant:stable /repo/tests/house_sim.py
"""
import asyncio, logging, os, shutil, sys, tempfile, time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CONF = Path(tempfile.mkdtemp())
(CONF / "custom_components").mkdir()
shutil.copytree(REPO / "custom_components/bluechatbox", CONF / "custom_components/bluechatbox")
(CONF / "configuration.yaml").write_text("""
homeassistant: {name: Home, unit_system: us_customary, time_zone: America/Los_Angeles, country: US}
demo:
conversation:
script:
  open_everything: {alias: Open everything, sequence: [{action: lock.unlock, target: {entity_id: lock.front_door}}]}
scene:
  - {name: Movie, entities: {light.bed_light: "on"}}
  - {name: Leaving, entities: {lock.front_door: unlocked}}
cover:
input_boolean:
  garage_opener: {name: Garage opener}
  garage_light: {name: Garage light}
  fountain: {name: Fountain}
  relay_4: {name: Junction box}
automation:
  - alias: Party
    triggers: [{trigger: conversation, command: "party time"}]
    actions: [{action: light.turn_on, target: {entity_id: light.kitchen_lights}}, {set_conversation_response: "Party on"}]
""")

n = 0
def ok(cond, label):
    global n
    if not cond:
        print("FAIL:", label); os._exit(1)
    n += 1; print("ok:", label)

async def main():
    from homeassistant import bootstrap, runner
    hass = await bootstrap.async_setup_hass(runner.RuntimeConfig(config_dir=str(CONF), skip_pip=True))
    await hass.async_start(); await hass.async_block_till_done()
    if CONF.as_posix() not in sys.path: sys.path.insert(0, CONF.as_posix())
    from custom_components.bluechatbox import commands, hub, policy
    from custom_components.bluechatbox.client import BcbError
    from custom_components.bluechatbox.policy import Level
    from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
    for e in ("lock.front_door", "cover.garage_door", "cover.kitchen_window", "script.open_everything", "light.bed_light",
              "light.kitchen_lights", "scene.movie", "scene.leaving", "climate.hvac", "climate.heatpump", "switch.ac",
              "media_player.living_room", "alarm_control_panel.security"):
        ok(hass.states.get(e) is not None, f"the demo house has {e}") if hass.states.get(e) else print("  (no", e, ")")
        async_expose_entity(hass, "conversation", e, True)
    await hass.async_block_till_done()
    st = lambda e: hass.states.get(e).state

    class FakeHub(hub.Hub):
        """Keeps the button and address logic; sends nowhere."""
        def __init__(self):
            super().__init__(hass, CONF / ".storage/bluechatbox")
            self._state = {"owner_user_id": "tony", "owner_name": "Tony", "owner_chat_id": "dm", "agent_name": "Home"}
            self._me = {"user_id": "home", "username": "g_home1", "name": "Home"}
            self.groups = {"fam": "Family"}; self.sent = []; self.cards = []; self.answer = "pending"
            fake = self
            class C:
                e2e = None
                async def call(self, name, args=None, timeout=0):
                    if name == "send_message":
                        fake.sent.append(args); return {"message": {"id": f"m{len(fake.sent)}"}}
                    if name == "send_file":
                        fake.sent.append(args); return {"message": {"id": f"m{len(fake.sent)}"}}
                    if name == "ask_owner":
                        fake.cards.append(args); return {"decision": fake.answer, "request_id": f"r{len(fake.cards)}"}
                    return {}
            self._client = C()
        async def _run(self, coro): return await coro
        def _to_hass(self, target, *a): self.queue.append((target, a))
        def _signal(self, s): pass
        queue = []
    H = FakeHub(); trusted, always = [], []
    C = commands.Commands(hass, H, lambda: trusted, lambda: always)

    seq = 0
    async def say(text, who="tony", chat="dm", agent=False, **kw):
        """A message as the server delivers it, through the real checks."""
        nonlocal seq
        seq += 1; H.sent.clear(); H.queue = []
        await H._w_message({"id": f"in{seq}", "chat_id": chat, "seq": seq, "content": text,
                            "chat_kind": "dm" if chat == "dm" else "group",
                            "sender": {"user_id": who, "name": who.title(), "username": f"g_{who}", "is_agent": agent}, **kw})
        for f, a in H.queue: await f(*a)
        await hass.async_block_till_done()
        return [(m["chat_id"], m.get("content") or m.get("caption") or "") for m in H.sent]
    def last_buttons(): return next(iter(reversed(list(H._buttons.values()))))
    async def tap(b, label, who="tony", chat=None):
        r = next(i["reply"] for i in b.items if i["label"] == label)
        return await say(r, who, chat or b.chat_id, answered_button=b.message_id)

    # the owner, private chat
    r = await say("turn on the bed light"); ok(st("light.bed_light") == "on" and len(r) == 1 and r[0][0] == "dm", f"the owner turns on a light: {r[0][1]!r}")
    r = await say("turn off the bed light"); ok(st("light.bed_light") == "off", "and off")
    r = await say("what is the temperature of the hvac"); print("   ", r)
    r = await say("is the front door locked?"); ok("m1" and st("lock.front_door") == "locked" and r and "Shall I" not in r[0][1], f"asking about the lock needs no yes: {r[0][1]!r}")
    r = await say("party time"); print("   ", r); ok(r[0][1] == "Party on" and st("light.kitchen_lights") == "on", "the owner's own sentence starts their automation")
    r = await say("make me a sandwich"); ok("didn't understand" in r[0][1] and "Some I know:" in r[0][1], f"something else: says so, and what it knows: {r[0][1]!r}")
    r = await say("help"); ok("I'm your home" in r[0][1], "help")

    # everyday words
    r = await say("lights off"); ok("Turned off" in r[0][1] and st("light.kitchen_lights") == "off", "lights off")
    r = await say("Can you turn off the living room TV please?"); ok(st("media_player.living_room") == "off", "the living room TV")
    await say("turn on living room"); ok(st("media_player.living_room") != "off", "(on again)")
    await say("turn off the tv"); ok(st("media_player.lounge_room") == "off" and st("media_player.living_room") != "off", "the TV: the one that is a TV"); await say("turn on the tv"); ok(st("media_player.lounge_room") != "off", "and on")
    r = await say("set the thermostat to 70"); ok("Which one" in r[0][1] and "Hvac" in r[0][1], f"three thermostats: asks which: {r[0][1]!r}")
    for e in ("heatpump", "ecobee"): async_expose_entity(hass, "conversation", f"climate.{e}", False)
    await hass.async_block_till_done()
    r = await say("set the thermostat to 71"); ok(hass.states.get("climate.hvac").attributes["temperature"] == 71, "one: sets it")
    async_expose_entity(hass, "conversation", "climate.ecobee", True); await hass.async_block_till_done()
    r = await say("set ecobee to 70"); ok("couldn't do that" in r[0][1], "a thermostat that only takes a range: says it couldn't")
    async_expose_entity(hass, "conversation", "climate.ecobee", False); await hass.async_block_till_done()
    r = await say("whats the temperature"); ok("Hvac" not in str(H._buttons) and r and "understand" not in r[0][1], f"and tells it: {r[0][1]!r}")
    r = await say("is the HeatPump on?"); ok("Expose" in r[0][1] and "HeatPump" in r[0][1], "a device that isn't shared: says how to")
    for e in ("heatpump", "ecobee"): async_expose_entity(hass, "conversation", f"climate.{e}", True)
    await hass.async_block_till_done()
    r = await say("unlock the door"); ok("Shall I" in r[0][1] and "Front Door" in r[0][1] and st("lock.front_door") == "locked", f"a reworded lock still needs a yes: {r[0][1]!r}")
    await tap(last_buttons(), "No")
    r = await say("open the garage"); ok("Shall I" in r[0][1], "so does the garage"); await tap(last_buttons(), "No")
    ok((await say("thanks!"))[0][1] == "You're welcome!", "thanks")
    r = await say("@g_home1 make me a sandwich", "bob", "fam"); ok("Some I know" not in r[0][1], "in a group, it doesn't list what's in the home")
    k = len(H.cards); r = await say("@g_home1 turn off the tv", "bob", "fam"); ok(len(H.cards) == k + 1 and st("media_player.lounge_room") != "off", "someone else's reworded request still goes to the owner")
    H._state["requests"] = {}

    # locks and the like
    r = await say("unlock the front door"); b = last_buttons()
    ok(st("lock.front_door") == "locked" and "Shall I" in r[0][1] and b.kind == "confirm", "the owner unlocking a door is asked first")
    r = await tap(b, "No"); ok(st("lock.front_door") == "locked" and "I won't" in r[0][1], "No: it stays locked")
    ok((await tap(b, "Yes, do it")) and st("lock.front_door") == "locked", "the same buttons can't be used again")
    await say("unlock the front door"); r = await tap(last_buttons(), "Yes, do it"); ok(st("lock.front_door") in ("unlocked", "unlocking"), f"Yes: it unlocks: {r[0][1]!r}")
    await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door"}, blocking=True); await asyncio.sleep(3)
    ok(st("lock.front_door") == "locked", "(locked again)")
    await say("unlock the front door"); b = last_buttons(); b.expires = time.time() - 1
    await tap(b, "Yes, do it"); ok(st("lock.front_door") == "locked", "a yes after five minutes doesn't count")
    for s, e in (("open the garage door", "cover.garage_door"), ("close the garage door", "cover.garage_door"), ("open the kitchen window", "cover.kitchen_window"),
                 ("run open everything", "script.open_everything"), ("turn on leaving", "scene.leaving"), ("activate leaving scene", "scene.leaving")):
        p = await C.async_plan(s, "dm"); print("   ", s, "->", p.level)
        ok(p.level in (Level.SENSITIVE, None), f"careful: {s!r}")
    ok((await C.async_plan("open the garage door", "dm")).level is Level.SENSITIVE, "the garage door is matched, and careful")
    p = await C.async_plan("activate movie scene", "dm"); ok(p.level in (Level.EVERYDAY, None), f"a scene with only lights is everyday ({p.level})")
    before = {s.entity_id: s.state for s in hass.states.async_all(("lock", "cover", "light", "climate"))}
    for s in ("turn off all the lights", "open the garage door", "set the temperature to 70"): await C.async_plan(s, "dm")
    await hass.async_block_till_done()
    ok(before == {s.entity_id: s.state for s in hass.states.async_all(("lock", "cover", "light", "climate"))}, "looking at what a sentence would do changes nothing")
    r = await C.async_run("unlock the front door", "dm", Level.EVERYDAY); await hass.async_block_till_done()
    ok(st("lock.front_door") == "locked", "and even when run, a lock is turned away without a yes")
    always.append("light.bed_light"); ok((await C.async_plan("turn on the bed light", "dm")).level is Level.SENSITIVE, "a device the owner listed is careful too")
    always.clear(); always.append("climate.hvac"); ok((await C.async_plan("set the temperature to 70", "dm")).level in (Level.SENSITIVE, None), "also when the sentence names nothing"); always.clear()

    # a garage opener set up as a plain switch
    for e in ("garage_opener", "garage_light", "fountain", "relay_4"): async_expose_entity(hass, "conversation", f"input_boolean.{e}", True)
    await hass.async_block_till_done()
    r = await say("turn on the garage opener"); ok("Shall I" in r[0][1] and st("input_boolean.garage_opener") == "off", "a garage opener that's only a switch needs a yes")
    r = await tap(last_buttons(), "Yes, do it"); ok(st("input_boolean.garage_opener") == "on", "...and works with one")
    r = await say("turn on the garage light"); ok(st("input_boolean.garage_light") == "on" and "Shall I" not in r[0][1], "the light in the garage doesn't")
    r = await say("turn on the fountain"); ok(st("input_boolean.fountain") == "on", "nor does another switch")
    from homeassistant.helpers import entity_registry as er
    er.async_get(hass).async_update_entity("input_boolean.relay_4", aliases={"front gate"}); await hass.async_block_till_done()
    ok((await C.async_plan("turn on the front gate", "dm")).level is Level.SENSITIVE, "another name of the device counts too")
    for nm, want in (("Front Door Lock", 1), ("Outdoor socket", 0), ("Garagentor", 1), ("Türöffner", 1), ("Garage lights", 0), ("Space heater", 1), ("Doorbell chime", 0),
                     ("Puerta del garaje", 1), ("Porte de garage", 1), ("Coffee machine", 0), ("Office fan", 0), ("Oven", 1), ("Tortoise tank", 0), ("Clock", 0)):
        ok(policy.name_is_risky([nm]) == bool(want), f"{nm}: {'asks' if want else 'everyday'}")

    # groups
    r = await say("I'm going home, turn on the bed light", "bob", "fam"); ok(not r and st("light.bed_light") == "off", "a group message that isn't for the home is ignored")
    r = await say("@g_home1 turn on the bed light", "tony", "fam"); ok(st("light.bed_light") == "on" and r[0][0] == "fam", "the owner in a group")
    r = await say("Home, turn off the bed light", "tony", "fam"); ok(st("light.bed_light") == "off", "called by its name at the start")
    r = await say("@g_home1 turn on the bed light", "bob", "fam")
    ok(st("light.bed_light") == "off" and H.cards[-1]["requester_id"] == "bob" and "I've asked Tony" in r[0][1], "someone else: the owner gets a card, nothing happens yet")
    ok(H.cards[-1]["tool"] == "control_home" and not H.cards[-1]["destructive"], "the card is for everyday control")
    H.queue = []; H.sent.clear(); await H._w_event({"type": "action.decided", "request_id": f"r{len(H.cards)}", "decision": "allowed"})
    for f, a in H.queue: await f(*a)
    await hass.async_block_till_done(); ok(st("light.bed_light") == "on" and H.sent[0]["chat_id"] == "fam", "allowed: it's done, and said in the group")
    H.queue = []; await H._w_event({"type": "action.decided", "request_id": f"r{len(H.cards)}", "decision": "allowed"}); ok(not H.queue, "an answer counts once")
    r = await say("@g_home1 turn off the bed light", "bob", "fam"); H.queue = []; H.sent.clear()
    await H._w_event({"type": "action.decided", "request_id": f"r{len(H.cards)}", "decision": "declined"})
    for f, a in H.queue: await f(*a)
    ok(st("light.bed_light") == "on" and "can't do that" in H.sent[0]["content"], "declined: nothing happens")
    r = await say("@g_home1 is the front door locked?", "bob", "fam"); ok(H.cards[-1]["tool"] == "ask_about_home" and "locked" not in r[0][1], "asking about the home needs the owner's OK as well")
    k = len(H.cards); r = await say("@g_home1 party time", "bob", "fam"); ok(len(H.cards) == k and "Party" not in str(r), "someone else can't start the owner's own sentences")
    ok(not await say("@g_home1 turn off the bed light", "robot", "fam", agent=True) and st("light.bed_light") == "on", "another AI in the group is ignored")

    # someone trusted
    k = len(H.cards); trusted.append("ana")
    r = await say("@g_home1 turn off the bed light", "ana", "fam"); ok(st("light.bed_light") == "off" and len(H.cards) == k, "a trusted person does everyday things without a card")
    r = await say("@g_home1 unlock the front door", "ana", "fam"); b = last_buttons()
    ok(st("lock.front_door") == "locked" and {c for c, _ in r} == {"dm", "fam"} and b.chat_id == "dm" and "Ana asked in Family" in r[0][1], "a lock goes to the owner's private chat")
    await say("Yes, do it", "ana", "fam", answered_button=b.message_id); ok(st("lock.front_door") == "locked", "a trusted person can't say yes themselves")
    await say("Yes, do it", "ana", "dm", answered_button=b.message_id); ok(st("lock.front_door") == "locked", "not even in the owner's chat")
    r = await tap(b, "Yes, do it"); ok(st("lock.front_door") in ("unlocked", "unlocking") and {c for c, _ in r} == {"dm", "fam"}, "the owner's yes does it, and the group hears")
    await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door"}, blocking=True); await asyncio.sleep(3)
    r = await say("@g_home1 unlock the front door", "bob", "fam"); ok(last_buttons().chat_id == "dm" and st("lock.front_door") == "locked", "anyone else asking for a lock: the owner's private chat too")
    H._buttons.clear(); trusted.clear()
    r = await say("@g_home1 turn on the bed light", "ana", "fam"); ok(st("light.bed_light") == "off" and "I've asked" in r[0][1], "no longer trusted: back to asking")

    # Home Assistant was off for a while
    old = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 3 * 3600)); new = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
    s0 = st("light.bed_light"); other = "on" if s0 == "off" else "off"
    r = await say(f"turn {other} the bed light", created_at=old); ok(st("light.bed_light") == s0 and "I was offline" in r[0][1], "a command from hours ago isn't carried out, and the owner hears why")
    r = await say("party time", created_at=old); ok("I was offline" in r[0][1], "nor the owner's own sentence")
    r = await say("unlock the front door", created_at=old); ok("I was offline" in r[0][1] and not H._buttons, "nor is a yes asked for a lock")
    r = await say("is the front door locked?", created_at=old); ok(r and "offline" not in r[0][1], "a question is still answered")
    ok(not await say("nice", "tony", "fam", created_at=old), "and group talk stays ignored")
    r = await say(f"turn {other} the bed light", created_at=new); ok(st("light.bed_light") == other, "one from a minute ago is carried out")
    await say("turn off the bed light")

    # who's who
    ok(not await say("turn on the bed light", "bob", "dm") and st("light.bed_light") == "off", "nobody else is heard in the owner's chat")
    ok(not await say("turn on the bed light", "", "dm"), "nor a message with no sender")

    # alerts with buttons
    taps = []; hass.bus.async_listen("bluechatbox_button", lambda e: taps.append(e.data))
    m1 = await H.async_send("dm", "Someone's at the door", buttons=[{"label": "Yes", "action": "porch"}, {"label": "Ignore", "action": "ignore"}])
    m2 = await H.async_send("dm", "Open the blinds?", buttons=[{"label": "Yes", "action": "blinds"}])
    ok(H._buttons[m2].items[0]["reply"] == "Yes (2)", "two live buttons never share their words")
    await say("Yes", answered_button=m2); ok([t["action"] for t in taps] == ["porch"], "the words decide which was tapped, not the server")
    await say("Yes (2)"); ok(taps[-1]["action"] == "blinds" and taps[-1]["is_owner"], "the other one")
    m = await H.async_send("fam", "Porch light?", buttons=[{"label": "On", "action": "on"}])
    k = len(taps); r = await say("On", "bob", "fam", answered_button=m); ok(len(taps) == k and "Only Tony" in r[0][1] and "Porch light?" in r[0][1], "someone else's tap: refused, and the buttons are posted again")
    r = await tap(last_buttons(), "On", "bob"); ok(r[0][1].count("Only Tony") == 1, "a second time doesn't pile up")
    await say("On", "tony", "fam"); ok(len(taps) == k, "typing the word in a group isn't a tap")
    await tap(last_buttons(), "On"); ok(len(taps) == k + 1, "the owner's tap counts")
    mid = await H.async_send("dm", "Q?", buttons=[{"label": "A", "action": "a"}])
    t = asyncio.create_task(C.async_wait_for(mid, 5)); await asyncio.sleep(0); await say("A"); ok((await t)["action"] == "a", "ask: waits for the answer")
    mid = await H.async_send("dm", "Q?", buttons=[{"label": "A", "action": "a"}]); ok(await C.async_wait_for(mid, 0.05) is None and mid not in H._buttons, "ask: gives up in time, and the buttons end")
    try: await H.async_send("elsewhere", "x"); ok(False, "")
    except BcbError: ok(True, "nothing is sent to a chat the home isn't in")
    # the sign-in: a hiccup isn't the end, a removal is
    from custom_components.bluechatbox.client import BcbAuthError, BcbRefusedError, BcbRemovedError
    hub._BACKOFF, hub._REMOVED_GAP, H.queue = (0.01,), 0.01, []
    real, told = asyncio.sleep, []
    class Srv:
        e2e = None; script = []; who = None
        async def call(self, name, args=None, timeout=0):
            if not self.script: H._stop = True; return {}
            x = self.script.pop(0)
            if x: raise x
            return {}
        async def call_raw(self, name, args=None, timeout=0):
            if self.who: raise self.who
            return {}
    async def polled(script, who=None):
        told.clear(); H._stop = False; H._client = Srv(); H._client.script = script; H._client.who = who
        H.on_auth_failed = lambda e: told.append("failed"); H.on_auth_ok = lambda: told.append("ok")
        await asyncio.wait_for(H._w_poll(), 5); await real(0); await real(0); return list(told)
    R = BcbRefusedError("no")
    ok(await polled([R] * 3) == [], "a sign-in refused a few times is tried again quietly")
    ok(await polled([R] * 8) == ["failed", "ok"], "refused for longer: the owner is told once, and the notice goes when it works again")
    H.folder.mkdir(parents=True, exist_ok=True); (H.folder / "state.json").write_text("{}")
    gone = BcbRemovedError("gone")
    ok(await polled([gone]) == [] and H.folder.exists(), "'removed' said once and then not again: nothing is given up")
    ok(await polled([gone], gone) == ["failed"] and not H.folder.exists(), "said twice: the sign-in and keys are deleted and the owner is told")
    H._save(); ok(not H.folder.exists(), "and nothing writes them back")
    print(f"\nAll {n} checks passed."); sys.stdout.flush(); os._exit(0)

logging.basicConfig(level=logging.ERROR)
asyncio.run(main())
