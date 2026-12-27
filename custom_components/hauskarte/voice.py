"""Scenes, voice commands, advice and the voice log: the parts that need no Home Assistant.

Scenes and commands are ordinary Home Assistant scenes and scripts. Neither needs a fixed sentence: the
assistant knows them by name (a script also by its description) and works out what was meant.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from .kinds import entity_kind
from .rules import normalize
from .speech import _area_of, _sounds_alike, _title

# Covers that never go into a scene by themselves: rain and wind, or somebody standing in the way.
NOT_SHADING = {"awning", "window", "door", "garage", "gate", "damper"}
COLOR_KEYS = {
    "color_temp": "color_temp_kelvin",
    "hs": "hs_color",
    "xy": "xy_color",
    "rgb": "rgb_color",
    "rgbw": "rgbw_color",
    "rgbww": "rgbww_color",
}


def plain(value: Any) -> Any:
    """Only plain dicts, lists and scalars (YAML loaders and states bring their own subclasses)."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [plain(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    for kind in (int, float, str):
        if isinstance(value, kind):
            return kind(value)
    return str(value)


def spoken_title(title: str) -> str:
    """ "Kitchen Kitchen" (device and function named alike) is just "Kitchen"."""
    words = title.split()
    half = len(words) // 2
    if (
        len(words) % 2 == 0
        and half
        and normalize(" ".join(words[:half])) == normalize(" ".join(words[half:]))
    ):
        return " ".join(words[:half])
    return title


# --- scenes -----------------------------------------------------------------------


def wholes(inv: dict, effects: set[str]) -> set[str]:
    """Lights that stand for other lights: groups, and the controller of a device next to its single lights.

    `effects`: the lights that offer effects (moods). A scene stores the single lights only – switching the
    controller as well would undo them.
    """
    found = set()
    for dev in inv["devices"].values():
        lights = [e for e in dev["entity_ids"] if e.startswith("light.")]
        single = [e for e in lights if e not in effects]
        if single:
            found.update(e for e in lights if e in effects)
    found.update(e["entity_id"] for e in inv["entities"].values() if e.get("is_group"))
    return found


def _own_light(inv: dict, ent: dict) -> bool:
    """The light of a loudspeaker (its ring, a status light) is not a light of the room."""
    dev = inv["devices"].get(ent.get("device_id") or "")
    return bool(dev) and any(
        e.split(".")[0] in ("assist_satellite", "media_player") for e in dev["entity_ids"]
    )


def scene_places(
    inv: dict, groups: list[dict], effects: set[str], locked: Callable[[str], bool]
) -> list[dict]:
    """Where a scene can be made: room groups, then rooms, with their lights and shading.

    lights: what the assistant uses (ticked at first), more: other lights, covers: shading on request.
    """
    skip = wholes(inv, effects)
    rooms: dict[str, dict[str, list[dict]]] = {}
    for ent in inv["entities"].values():
        eid = ent["entity_id"]
        area_id = _area_of(inv, ent)
        if (
            not area_id
            or eid in skip
            or ent.get("entity_category")
            or ent.get("hidden")
            or ent.get("restored")
            or locked(eid)
        ):
            continue
        dev = inv["devices"].get(ent.get("device_id") or "")
        kind = entity_kind(ent, dev["name"] if dev else None)
        if ent["domain"] in ("light", "switch") and kind == "light":
            slot = "lights" if ent.get("exposed") and not _own_light(inv, ent) else "more"
        elif ent["domain"] == "cover" and kind == "shading" and ent.get("device_class") not in NOT_SHADING:
            # "Markise" without a device class is an awning all the same
            if "markise" in normalize(_title(ent)) or "awning" in normalize(_title(ent)):
                continue
            slot = "covers"
        else:
            continue
        room = rooms.setdefault(area_id, {"lights": [], "more": [], "covers": []})
        room[slot].append({"entity_id": eid, "name": spoken_title(_title(ent)), "area_id": area_id})
    for room in rooms.values():
        for items in room.values():
            items.sort(key=lambda i: i["name"].lower())

    def place(key: str, name: str, area_ids: list[str]) -> dict:
        return {
            "key": key,
            "name": name,
            "area_ids": area_ids,
            **{
                slot: [i for a in area_ids for i in rooms.get(a, {}).get(slot, [])]
                for slot in ("lights", "more", "covers")
            },
        }

    result = [
        place(f"group:{g['label_id']}", g["name"], [a for a in g["area_ids"] if a in inv["areas"]])
        for g in sorted(groups or [], key=lambda g: g["name"].lower())
    ]
    result += [
        place(f"area:{a['area_id']}", a["name"], [a["area_id"]])
        for a in sorted(inv["areas"].values(), key=lambda a: a["name"].lower())
    ]
    return [p for p in result if p["lights"] or p["more"] or p["covers"]]


def capture(entity_id: str, state: str, attributes: dict) -> dict | None:
    """What a scene stores for one thing as it is now; None when it does not report."""
    if state in ("unavailable", "unknown", ""):
        return None
    domain = entity_id.split(".")[0]
    if domain == "light":
        if state != "on":
            return {"state": "off"}
        result: dict[str, Any] = {"state": "on"}
        if isinstance(attributes.get("brightness"), (int, float)):
            result["brightness"] = max(1, min(255, round(attributes["brightness"])))
        key = COLOR_KEYS.get(str(attributes.get("color_mode")))
        if key and attributes.get(key) is not None:
            result["color_mode"] = str(attributes["color_mode"])
            result[key] = plain(attributes[key])
        effect = attributes.get("effect")
        if isinstance(effect, str) and effect.lower() not in ("none", "off", ""):
            result["effect"] = effect
        return result
    if domain == "cover":
        position = attributes.get("current_position")
        result = {"state": "closed" if state == "closed" else "open"}
        if isinstance(position, (int, float)):
            result = {
                "state": "closed" if round(position) == 0 else "open",
                "current_position": round(position),
            }
        tilt = attributes.get("current_tilt_position")
        if isinstance(tilt, (int, float)):
            result["current_tilt_position"] = round(tilt)
        return result
    return {"state": state}


# --- voice commands ----------------------------------------------------------------

SWITCHABLE = {"light", "switch", "fan", "input_boolean", "media_player", "climate", "humidifier"}
# what a step may do, and with which domains
ACTIONS: dict[str, set[str]] = {
    "on": SWITCHABLE,
    "off": SWITCHABLE,
    "brightness": {"light"},
    "open": {"cover"},
    "close": {"cover"},
    "position": {"cover"},
    "temperature": {"climate"},
    "scene": {"scene"},
    "press": {"button", "input_button"},
}
OFFERED = set().union(*ACTIONS.values())
RANGES = {"brightness": (1, 100), "position": (0, 100), "temperature": (5, 35), "wait": (1, 3600)}
MAX_STEPS = 20

COMMAND_PROMPT = """You turn a request into a voice command for a smart home: a name, when it is meant, and the steps.
Answer in the language "{language}". Use ONLY the things from the list, by their id.

Steps, in order:
- {{"do": "on" | "off", "ids": [...]}}  switch things on or off
- {{"do": "brightness", "ids": [...], "value": 1-100}}  dim lights (percent)
- {{"do": "open" | "close", "ids": [...]}}  shading fully up (open) or down (close)
- {{"do": "position", "ids": [...], "value": 0-100}}  shading: 0 = closed, 100 = open
- {{"do": "temperature", "ids": [...], "value": degrees}}
- {{"do": "scene", "ids": [...]}}  switch on a scene
- {{"do": "press", "ids": [...]}}  press a button
- {{"do": "wait", "value": seconds}}

Rules:
- Do exactly what is asked, nothing more. "All" of a floor, a room or a room group means every such thing in it.
- The name of a room group always means all of its rooms, even when a single thing has a similar name.
- Never choose something merely similar. What is asked for but not on the list goes into "missing", in a few words.
  A room that simply has no such thing is not missing.
- name: short, what a person would say to start it.
- when: one sentence that says when somebody means this command, whatever words they use. No example sentences.

Room groups:
{groups}

Things (id | name | kind | room | floor):
{things}

Answer with JSON only, no other text:
{{"name": "...", "when": "...", "steps": [{{"do": "off", "ids": ["1"]}}], "missing": []}}"""


def _covered(inv: dict, effects: set[str]) -> set[str]:
    """Controllers and groups whose single lights the assistant sees anyway: one name less to mix up."""

    def seen(entity_ids: list[str]) -> bool:
        return any((inv["entities"].get(e) or {}).get("exposed") for e in entity_ids)

    skip = wholes(inv, effects)
    found = set()
    for entity_id in skip:
        ent = inv["entities"].get(entity_id) or {}
        dev = inv["devices"].get(ent.get("device_id") or "") or {"entity_ids": []}
        parts = [e for e in dev["entity_ids"] if e.startswith("light.") and e not in skip]
        if seen([*parts, *(ent.get("members") or [])]):
            found.add(entity_id)
    return found


def command_things(inv: dict, effects: set[str], locked: Callable[[str], bool]) -> list[dict]:
    """What a command may use: what the assistant sees and controls anyway, without what is locked."""
    things = []
    covered = _covered(inv, effects)
    for ent in inv["entities"].values():
        if (
            ent["domain"] not in OFFERED
            or not ent.get("exposed")
            or ent.get("hidden")
            or ent.get("restored")
            or ent.get("entity_category")
            or ent["entity_id"] in covered
            or locked(ent["entity_id"])
        ):
            continue
        area = inv["areas"].get(_area_of(inv, ent) or "")
        floor = inv["floors"].get(area.get("floor_id") or "") if area else None
        dev = inv["devices"].get(ent.get("device_id") or "")
        things.append(
            {
                "entity_id": ent["entity_id"],
                "name": spoken_title(_title(ent)),
                "kind": entity_kind(ent, dev["name"] if dev else None),
                "room": area["name"] if area else "",
                "floor": floor["name"] if floor else "",
            }
        )
    things.sort(key=lambda t: (t["floor"], t["room"], t["name"].lower(), t["entity_id"]))
    return [{**t, "id": str(i)} for i, t in enumerate(things, 1)]


def command_prompt(things: list[dict], groups: list[dict], areas: dict, language: str) -> str:
    rows = "\n".join(f"{t['id']} | {t['name']} | {t['kind']} | {t['room']} | {t['floor']}" for t in things)
    names = "\n".join(
        f"{g['name']} = {', '.join(areas[a]['name'] for a in g['area_ids'] if a in areas)}" for g in groups
    )
    return COMMAND_PROMPT.format(language=language, groups=names or "(none)", things=rows or "(none)")


def _number(value: Any, low: int, high: int) -> int | None:
    if isinstance(value, str):
        match = re.search(r"\d+", value)
        value = int(match.group()) if match else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(min(max(value, low), high))


def clean_steps(steps: Any, allowed: set[str]) -> tuple[list[dict], int]:
    """Steps that are complete and only touch what is allowed, and how much had to go."""
    result: list[dict] = []
    dropped = 0
    for step in steps if isinstance(steps, list) else []:
        do = step.get("do") if isinstance(step, dict) else None
        if do == "wait":
            if (value := _number(step.get("value"), *RANGES["wait"])) is not None:
                result.append({"do": "wait", "targets": [], "value": value})
            continue
        if do not in ACTIONS:
            dropped += 1
            continue
        wanted = [t for t in dict.fromkeys(step.get("targets") or []) if isinstance(t, str)]
        targets = [t for t in wanted if t in allowed and t.split(".")[0] in ACTIONS[do]]
        dropped += len(wanted) - len(targets)
        value = None
        if do in RANGES and (value := _number(step.get("value"), *RANGES[do])) is None:
            dropped += 1
            continue
        if targets:
            result.append({"do": do, "targets": targets, "value": value})
    return result[:MAX_STEPS], dropped


def parse_command(answer: dict, things: list[dict]) -> dict:
    """The model's draft, with entity ids instead of list numbers."""
    by_id = {t["id"]: t["entity_id"] for t in things}
    steps = []
    unknown = 0
    for step in answer.get("steps") if isinstance(answer.get("steps"), list) else []:
        if not isinstance(step, dict):
            continue
        ids = [str(i) for i in step.get("ids") or []] if isinstance(step.get("ids"), list) else []
        unknown += sum(1 for i in ids if i not in by_id)
        steps.append({**step, "targets": [by_id[i] for i in ids if i in by_id]})
    clean, dropped = clean_steps(steps, set(by_id.values()))
    missing = answer.get("missing")
    return {
        "name": str(answer.get("name") or "").strip()[:60],
        "when": str(answer.get("when") or "").strip()[:300],
        "steps": clean,
        "missing": [str(m).strip()[:100] for m in missing if str(m).strip()][:10]
        if isinstance(missing, list)
        else [],
        "dropped": unknown + dropped,
    }


def compile_steps(steps: list[dict]) -> list[dict]:
    """Home Assistant script actions for the steps.

    Lights and switches in a row become one `scene.apply`: one call with every target state, which can be
    repeated without harm. Shading goes one after the other, some gateways lose commands sent at once.
    """
    actions: list[dict] = []
    states: dict[str, dict] = {}

    def flush() -> None:
        if states:
            actions.append({"action": "scene.apply", "data": {"entities": dict(states)}})
            states.clear()

    def call(action: str, entity_id: str, data: dict | None = None) -> None:
        actions.append(
            {"action": action, "target": {"entity_id": entity_id}, **({"data": data} if data else {})}
        )

    for step in steps:
        do, value = step["do"], step.get("value")
        if do == "wait":
            flush()
            actions.append({"delay": {"seconds": value}})
            continue
        for target in step["targets"]:
            if target.split(".")[0] in ("light", "switch"):
                state: dict[str, Any] = {"state": "off" if do == "off" else "on"}
                if do == "brightness":
                    state["brightness"] = max(1, round(value * 255 / 100))
                states.pop(target, None)  # the later step wins
                states[target] = state
                continue
            flush()
            if do in ("on", "off"):
                call(f"homeassistant.turn_{do}", target)
            elif do in ("open", "close"):
                call(f"cover.{do}_cover", target)
            elif do == "position":
                call("cover.set_cover_position", target, {"position": value})
            elif do == "temperature":
                call("climate.set_temperature", target, {"temperature": value})
            elif do == "scene":
                call("scene.turn_on", target)
            elif do == "press":
                call(f"{target.split('.')[0]}.press", target)
    flush()
    return actions


# --- advice: what the assistant should see ------------------------------------------

ADVICE_BATCH = 40
# What the model may suggest to release. Buttons, locks, doors, gates and plain switches can do anything
# (open the front door): releasing those is only ever the idea of a person.
MAY_RELEASE = {"light", "shading", "heating", "socket", "fan", "media"}
# What people control by voice every day: never suggested to hide, not even when it looks like a double.
KEEP_SEEN = {"light", "shading", "heating"}

ADVICE_PROMPT = """You decide which things of a home a voice assistant should see. Answer in the language "{language}".
The assistant works better with fewer, clearly useful things.

Useful: what people in the home control or ask for by voice in daily life: lights, shading, heating, sockets with
something people use, music players, room and outdoor temperature.
Not useful: technical values and switches, settings of a device, automation helpers, internal states of loudspeakers
(what is playing, next track, microphone), energy system controls, temperatures of machines.
That something seems to exist twice is no reason, doubles are dealt with elsewhere.

Only name things that should CHANGE. If in doubt, leave a thing as it is and do not name it.
Put things with the same reason together. reason: at most ten words, for a person who is not a technician.

Things (id | name | type | kind | room | device | seen now):
{things}

Answer with JSON only, no other text:
{{"changes": [{{"ids": ["1", "2"], "see": false, "reason": "..."}}]}}"""


def advice_items(things: list[dict]) -> list[dict]:
    """What the model is asked about: only things with a change it may suggest. Scenes and scripts have their own tabs."""
    released = {
        (x["device_id"], x["kind"]) for x in things if x["status"] == "assistant" and x.get("device_id")
    }
    result = []
    for x in things:
        if x["domain"] in ("scene", "script", "automation") or x["quiet"] or x["technical"] or x["locked"]:
            continue
        if x["status"] == "assistant":
            if x["kind"] not in KEEP_SEEN:
                result.append(x)
        elif (
            x["status"] == "ha"
            and x["role"] == "control"
            and x["kind"] in MAY_RELEASE
            # not when the device is already heard with something of that kind; what was merged away stays away
            and (x["device_id"], x["kind"]) not in released
            and not x["twin"]
        ):
            result.append(x)
    return result


def advice_prompt(items: list[dict], language: str) -> str:
    rows = "\n".join(
        f"{i} | {x['name']} | {x['domain']} | {x['kind']} | {x['area'] or '-'} | {x['device'] or '-'} | "
        f"{'yes' if x['status'] == 'assistant' else 'no'}"
        for i, x in enumerate(items, 1)
    )
    return ADVICE_PROMPT.format(language=language, things=rows)


def parse_advice(answer: dict, items: list[dict]) -> list[dict]:
    """[{"ids": [entity_id], "see": bool, "reason"}], only real changes, every thing once."""
    result = []
    seen: set[str] = set()
    for change in answer.get("changes") if isinstance(answer.get("changes"), list) else []:
        if not isinstance(change, dict) or not isinstance(change.get("see"), bool):
            continue
        ids = []
        for raw in change.get("ids") if isinstance(change.get("ids"), list) else []:
            if not str(raw).isdigit() or not 1 <= int(raw) <= len(items):
                continue
            item = items[int(raw) - 1]
            if (item["status"] == "assistant") == change["see"] or item["entity_id"] in seen:
                continue
            seen.add(item["entity_id"])
            ids.append(item["entity_id"])
        if ids:
            result.append(
                {"ids": ids, "see": change["see"], "reason": str(change.get("reason") or "").strip()[:120]}
            )
    return result


# --- voice log --------------------------------------------------------------------


def run_entry(run_id: str, events: list[dict]) -> dict | None:
    """One line of the log from the events of a pipeline run; None when nobody said anything.

    events: [{"type", "data", "timestamp"}] as Home Assistant keeps them for its debug view.
    """
    entry: dict[str, Any] = {
        "id": run_id,
        "at": None,
        "satellite": None,
        "device": None,
        "text": None,
        "answer": None,
        "tools": [],
        "targets": [],
        "failed": [],
        "local": None,
        "error": None,
    }
    ended = False
    for ev in events:
        kind, data = str(ev.get("type")), ev.get("data") or {}
        if kind == "run-start":
            entry["at"] = ev.get("timestamp")
            entry["satellite"] = data.get("satellite_id")
        elif kind == "stt-end":
            entry["text"] = (data.get("stt_output") or {}).get("text")
        elif kind == "intent-start":
            entry["text"] = entry["text"] or data.get("intent_input")
            entry["satellite"] = entry["satellite"] or data.get("satellite_id")
            entry["device"] = data.get("device_id")
            entry["start"] = ev.get("timestamp")
        elif kind == "intent-progress":
            delta = data.get("chat_log_delta") or {}
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):  # Home Assistant's own object
                    call = {
                        "tool_name": getattr(call, "tool_name", None),
                        "tool_args": getattr(call, "tool_args", None),
                    }
                entry["tools"].append(
                    {"name": str(call.get("tool_name") or ""), "args": plain(call.get("tool_args") or {})}
                )
            result = delta.get("tool_result")
            result = result.get("data") if isinstance(result, dict) else None
            if isinstance(result, dict):
                _targets(entry, result)
        elif kind == "intent-end":
            output = data.get("intent_output") or {}
            response = output.get("response") or {}
            entry["local"] = data.get("processed_locally")
            entry["answer"] = ((response.get("speech") or {}).get("plain") or {}).get("speech")
            _targets(entry, response.get("data") or {})
            if response.get("response_type") == "error":
                entry["error"] = str((response.get("data") or {}).get("code") or "error")
            entry["end"] = ev.get("timestamp")
        elif kind == "error":
            entry["error"] = str(data.get("code") or "error")
        elif kind == "run-end":
            ended = True
    if not (entry["text"] or "").strip() or not ended:
        return None
    entry["text"] = entry["text"].strip()[:300]
    entry["answer"] = (entry["answer"] or "")[:300] or None
    return entry


def _targets(entry: dict, data: dict) -> None:
    for slot, key in (("targets", "success"), ("failed", "failed")):
        for item in data.get(key) or []:
            if not isinstance(item, dict):
                item = {k: getattr(item, k, None) for k in ("name", "id", "type")}
            found = {"name": str(item.get("name") or ""), "id": item.get("id")}
            if str(item.get("type")) == "entity" and found not in entry[slot]:
                entry[slot].append(found)


# Words that carry the order, not the thing meant.
ORDER_WORDS = {
    "schalte", "schalt", "mach", "mache", "stell", "stelle", "setz", "setze", "dreh", "drehe", "fahr", "fahre", "starte",
    "start", "aktiviere", "bitte", "mal", "den", "die", "das", "der", "dem", "im", "in", "am", "an", "aus", "ein", "auf",
    "zu", "hoch", "runter", "und", "alexa", "prozent", "turn", "switch", "set", "the", "on", "off", "please", "to", "of",
    "open", "close",
}  # fmt: skip


def explain(inv: dict, text: str, entity_id: str, locked: bool) -> dict:
    """Why the assistant may have missed what was meant, and the one setting that helps (or none).

    Deliberately no way to store what was misheard: such lists grow without end and make other sentences wrong.
    """
    ent = inv["entities"].get(entity_id)
    if locked:
        return {"why": "locked"}
    if ent is None or not ent.get("available", True):
        return {"why": "unavailable"}
    if not ent.get("exposed") or ent.get("hidden"):
        return {"why": "not_seen", "fix": "see"}
    said = normalize(text)
    words = [w for w in said.split() if w not in ORDER_WORDS and not w.isdigit()]
    rooms = [
        (a["area_id"], n)
        for a in inv["areas"].values()
        for n in [a["name"], *(a.get("aliases") or [])]
        if normalize(n) and re.search(rf"\b{re.escape(normalize(n))}", said)
    ]
    area_id = _area_of(inv, ent)
    if ent["domain"] not in ("scene", "script") and area_id is None:
        return {"why": "no_room", "fix": "room", "area_id": rooms[0][0] if rooms else None}
    if rooms and area_id and area_id not in {r[0] for r in rooms}:
        return {"why": "other_room", "fix": "room", "area_id": rooms[0][0], "now": area_id}
    names = [normalize(n) for n in [_title(ent), *(ent.get("aliases") or [])] if normalize(n)]
    if any(n in said or set(words) & set(n.split()) for n in names):
        return {"why": "named"}
    rest = " ".join(words)
    if any(_sounds_alike(w, n) for n in names for w in [rest, *words]):
        return {"why": "misheard"}
    return (
        {"why": "other_name", "fix": "alias", "alias": rest[:1].upper() + rest[1:]}
        if rest
        else {"why": "named"}
    )
