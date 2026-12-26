"""Everything of the "Voice" section that touches Home Assistant: scenes, commands, locks, advice, log."""

from __future__ import annotations

import logging
import uuid
from collections import deque
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.homeassistant.exposed_entities import async_expose_entity, async_should_expose
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.script import Script
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from . import configfile, model, voice
from . import status as fn_status
from .const import ASSISTANT, DOMAIN
from .inventory import alias_strings, build_aliases, serialize_aliases
from .rules import normalize

if TYPE_CHECKING:
    from .manager import HauskarteManager

_LOGGER = logging.getLogger(__name__)

LOG_KEY = f"{DOMAIN}.voice_log"
LOG_EVERY = timedelta(seconds=15)
LOG_MAX = 5000
LOG_DAYS = (0, 1, 14)


def _clean_aliases(aliases: list[str] | None) -> list[str]:
    clean: list[str] = []
    for alias in aliases or []:
        if isinstance(alias, str) and (alias := alias.strip()[:60]) and alias not in clean:
            clean.append(alias)
    return clean


class VoiceLog:
    """What was said to the assistant and what it did. Kept only here, for a set number of days, no sound."""

    def __init__(self, hass: HomeAssistant, days) -> None:
        self.hass = hass
        self._days = days
        self._store: Store[dict] = Store(hass, 1, LOG_KEY)
        self.entries: list[dict] = []
        self._seen: deque[str] = deque(maxlen=400)
        self._scenes: deque[tuple[str, str]] = deque(maxlen=50)  # (time, scene) switched on lately
        self._unsubs: list = []
        self._broken = False

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self.entries = stored.get("entries", [])
        self._seen.extend(e["id"] for e in self.entries[-400:])
        self.start()

    @callback
    def start(self) -> None:
        self.stop()
        if not self._days():
            return
        self._skip_existing()
        self._unsubs = [
            async_track_time_interval(self.hass, self._tick, LOG_EVERY),
            self.hass.bus.async_listen("call_service", self._service_called),
        ]

    @callback
    def stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []

    @callback
    def _service_called(self, event: Event) -> None:
        if event.data.get("domain") != "scene" or event.data.get("service") != "turn_on":
            return
        ids = (event.data.get("service_data") or {}).get("entity_id") or []
        for entity_id in [ids] if isinstance(ids, str) else ids:
            self._scenes.append((event.time_fired.isoformat(), entity_id))

    def _runs(self) -> dict[str, list]:
        """Home Assistant's debug view keeps the last few runs of every assistant."""
        data = self.hass.data.get("assist_pipeline")
        runs: dict[str, list] = {}
        for by_run in list(getattr(data, "pipeline_debug", {}).values()):
            for run_id, run in list(by_run.items()):
                runs[run_id] = list(run.events)
        return runs

    @callback
    def _skip_existing(self) -> None:
        """Only what is said from now on, not what Home Assistant still remembers."""
        if not self.entries:
            self._seen.extend(self._runs_safe())

    def _runs_safe(self) -> dict[str, list]:
        try:
            return self._runs()
        except Exception:
            if not self._broken:
                _LOGGER.warning("Hauskarte: the voice log cannot read the assistant's runs", exc_info=True)
            self._broken = True
            return {}

    @callback
    def _tick(self, _now: datetime) -> None:
        self.collect()

    @callback
    def collect(self) -> None:
        if not self._days():
            return
        new = []
        for run_id, events in self._runs_safe().items():
            if run_id in self._seen:
                continue
            plain = [{"type": str(e.type), "data": e.data, "timestamp": e.timestamp} for e in events]
            if not any(e["type"] == "run-end" for e in plain):
                continue
            self._seen.append(run_id)
            if (entry := voice.run_entry(run_id, plain)) is None:
                continue
            start, end = entry.pop("start", None), entry.pop("end", None)
            if start and end and not entry["targets"] and entry["local"]:
                # a fixed sentence of an automation: it only answers, the scene it switched on tells more
                entry["scenes"] = sorted({s for at, s in self._scenes if start <= at <= end})
            new.append(entry)
        if new:
            self.entries = sorted([*self.entries, *new], key=lambda e: e["at"] or "")
        self._prune(bool(new))

    @callback
    def _prune(self, changed: bool) -> None:
        limit = (dt_util.utcnow() - timedelta(days=self._days())).isoformat()
        kept = [e for e in self.entries if (e["at"] or "") >= limit][-LOG_MAX:]
        if changed or len(kept) != len(self.entries):
            self.entries = kept
            self.save()

    @callback
    def save(self) -> None:
        self._store.async_delay_save(lambda: {"entries": self.entries}, 5)

    async def async_clear(self) -> None:
        self.entries = []
        await self._store.async_save({"entries": []})


class VoiceMixin:
    """Part of HauskarteManager."""

    # --- locks: never by voice ----------------------------------------------------

    def _lock_key(self: HauskarteManager, entity_id: str) -> str:
        ent = er.async_get(self.hass).async_get(entity_id)
        return f"device:{ent.device_id}" if ent and ent.device_id else f"entity:{entity_id}"

    def _uses(self: HauskarteManager, entity_id: str) -> set[str]:
        """What a scene or script switches, devices and rooms resolved to their entities."""
        domain = entity_id.split(".")[0]
        if domain not in ("scene", "script"):
            return set()
        found: set[str] = set()
        state = self.hass.states.get(entity_id)
        if domain == "scene":
            if state and isinstance(members := state.attributes.get("entity_id"), (list, tuple)):
                found.update(m for m in members if isinstance(m, str))
            return found
        from homeassistant.components import script

        if script.DOMAIN not in self.hass.data:
            return set()
        ent_reg = er.async_get(self.hass)
        try:
            found.update(script.entities_in_script(self.hass, entity_id))
            for device_id in script.devices_in_script(self.hass, entity_id):
                found.update(e.entity_id for e in er.async_entries_for_device(ent_reg, device_id))
        except (KeyError, AttributeError):
            return found
        return found

    def is_locked(self: HauskarteManager, entity_id: str, seen: frozenset[str] = frozenset()) -> bool:
        """Locked itself or with its device; a scene or script also when it moves something locked."""
        locked = self.data.get("locked") or {}
        if not locked or entity_id in seen:
            return False
        if f"entity:{entity_id}" in locked or self._lock_key(entity_id) in locked:
            return True
        return any(self.is_locked(e, seen | {entity_id}) for e in self._uses(entity_id))

    @callback
    def enforce_locks(self: HauskarteManager) -> None:
        """Take back what somebody released for the assistant elsewhere although it is locked."""
        if not self.data.get("locked"):
            return
        ent_reg = er.async_get(self.hass)
        candidates = [
            e.entity_id
            for e in ent_reg.entities.values()
            if e.disabled_by is None and (e.options.get(ASSISTANT) or {}).get("should_expose") is not False
        ]
        candidates += [k.split(":", 1)[1] for k in self.data["locked"] if k.startswith("entity:")]
        for entity_id in candidates:
            if self.is_locked(entity_id) and async_should_expose(self.hass, ASSISTANT, entity_id):
                async_expose_entity(self.hass, ASSISTANT, entity_id, False)

    def set_locked(self: HauskarteManager, entity_id: str, locked: bool) -> dict:
        """Lock or release the device behind an entity (or the entity itself). One undo step."""
        key = self._lock_key(entity_id)
        store = self.data.setdefault("locked", {})
        if not locked and key not in store:
            key = f"entity:{entity_id}"
        if locked == (key in store):
            return {"changes": 0}
        records: list[dict] = [
            {"type": "locked", "target": key, "old": store.get(key), "new": True if locked else None}
        ]
        if locked:
            store[key] = True
            for entry in list(er.async_get(self.hass).entities.values()):
                if self.is_locked(entry.entity_id) and async_should_expose(
                    self.hass, ASSISTANT, entry.entity_id
                ):
                    records.append(
                        {"type": "entity_exposed", "target": entry.entity_id, "old": True, "new": False}
                    )
                    async_expose_entity(self.hass, ASSISTANT, entry.entity_id, False)
            if er.async_get(self.hass).async_get(entity_id) is None:
                async_expose_entity(self.hass, ASSISTANT, entity_id, False)
        else:
            store.pop(key, None)
        self._decided_by_hand(records)
        self._push_undo(None, self._title_of(entity_id), records)
        self._changed()
        return {"changes": len(records)}

    def _title_of(self: HauskarteManager, entity_id: str) -> str:
        state = self.hass.states.get(entity_id)
        return state.name if state else entity_id

    # --- the section at a glance ---------------------------------------------------

    def _light_effects(self: HauskarteManager) -> set[str]:
        return {s.entity_id for s in self.hass.states.async_all("light") if s.attributes.get("effect_list")}

    async def voice_overview(self: HauskarteManager) -> dict:
        """Scenes, commands and places for the panel."""
        inv = self._inventory()
        groups = self.groups()
        scene_file = await configfile.async_read_all(self.hass, configfile.SCENE)
        script_file = await configfile.async_read_all(self.hass, configfile.SCRIPT)
        ent_reg = er.async_get(self.hass)
        scenes: dict[str, dict] = {}
        for ent in inv["entities"].values():
            if ent["domain"] != "scene":
                continue
            entry = ent_reg.async_get(ent["entity_id"])
            state = self.hass.states.get(ent["entity_id"])
            scenes[ent["entity_id"]] = {
                "own": entry.platform == "homeassistant" and entry.unique_id in scene_file,
                "count": len(ent.get("members") or []),
                "icon": state.attributes.get("icon") if state else None,
                "locked": self.is_locked(ent["entity_id"]),
            }
        commands = []
        for ent in inv["entities"].values():
            if ent["domain"] != "script" or ent.get("hidden"):
                continue
            entry = ent_reg.async_get(ent["entity_id"])
            config = script_file.get(entry.unique_id) or {}
            own = (self.data.get("commands") or {}).get(entry.unique_id)
            item = {
                "entity_id": ent["entity_id"],
                "key": entry.unique_id,
                "name": ent["title"],
                "when": str(config.get("description") or ""),
                "aliases": ent["aliases"],
                "exposed": ent["exposed"],
                "locked": self.is_locked(ent["entity_id"]),
                "own": own is not None,
                # changed in Home Assistant's editor since: the steps here would overwrite that
                "changed": own is not None and config.get("sequence") != own["sequence"],
            }
            if own is not None:
                item |= {"text": own["text"], "steps": self._steps_out(own["steps"])}
            commands.append(item)
        commands.sort(key=lambda c: (not c["own"], c["name"].lower()))
        return {
            "scenes": scenes,
            "commands": commands,
            "places": voice.scene_places(inv, groups, self._light_effects(), self.is_locked),
            "advice": self._advice_view(),
            "log_days": self.data.get("voice_days") or 0,
        }

    def _steps_out(self: HauskarteManager, steps: list[dict]) -> list[dict]:
        return [
            {
                **s,
                "targets": [
                    {"entity_id": t, "name": voice.spoken_title(self._title_of(t))} for t in s["targets"]
                ],
            }
            for s in steps
        ]

    # --- scenes ----------------------------------------------------------------------

    def _name_taken(self: HauskarteManager, name: str, but: str | None) -> bool:
        """Scenes and commands share their names: "Good night" must mean one thing."""
        for entry in er.async_get(self.hass).entities.values():
            if entry.domain not in ("scene", "script") or entry.entity_id == but or entry.disabled_by:
                continue
            names = [self._title_of(entry.entity_id), *alias_strings(entry.aliases)]
            if normalize(name) in {normalize(n) for n in names}:
                return True
        return False

    async def scene_get(self: HauskarteManager, entity_id: str) -> dict:
        """A scene from scenes.yaml with what it stores, for the editor."""
        entry = er.async_get(self.hass).async_get(entity_id)
        config = None
        if entry is not None and entry.platform == "homeassistant":
            config = (await configfile.async_read_all(self.hass, configfile.SCENE)).get(entry.unique_id)
        if config is None:
            raise HomeAssistantError("Only scenes made in Home Assistant can be changed here")
        items = []
        for target, stored in (config.get("entities") or {}).items():
            items.append(
                {
                    "entity_id": target,
                    "name": voice.spoken_title(self._title_of(target)),
                    "stored": stored if isinstance(stored, dict) else {"state": self._state_text(stored)},
                }
            )
        return {
            "entity_id": entity_id,
            "name": config.get("name") or self._title_of(entity_id),
            "aliases": alias_strings(entry.aliases),
            "items": items,
        }

    @staticmethod
    def _state_text(value: Any) -> str:
        return {True: "on", False: "off"}.get(value, str(value)) if isinstance(value, bool) else str(value)

    async def scene_save(
        self: HauskarteManager,
        name: str,
        entity_ids: list[str],
        entity_id: str | None = None,
        aliases: list[str] | None = None,
        live: bool = True,
    ) -> dict:
        """Create a scene (or change `entity_id`) and give it to the assistant. One undo step.

        live: store the things as they are now; otherwise keep what the scene has, without what was removed.
        """
        name = name.strip()[:60]
        if not name:
            raise HomeAssistantError("The scene needs a name")
        if self._name_taken(name, entity_id):
            raise HomeAssistantError(f"There is already a scene or command called {name}")
        if any(self.is_locked(e) for e in entity_ids):
            raise HomeAssistantError("One of the things is locked")
        ent_reg = er.async_get(self.hass)
        old: dict | None = None
        if entity_id:
            entry = ent_reg.async_get(entity_id)
            key = entry.unique_id if entry else ""
            old = (await configfile.async_read_all(self.hass, configfile.SCENE)).get(key)
            if old is None:
                raise HomeAssistantError("Only scenes made in Home Assistant can be changed here")
        else:
            key = uuid.uuid4().hex
        stored = (old or {}).get("entities") or {}
        states: dict[str, Any] = {}
        silent: list[str] = []
        for target in dict.fromkeys(entity_ids):
            state = self.hass.states.get(target)
            now = voice.capture(target, state.state, dict(state.attributes)) if state and live else None
            if now is not None:
                states[target] = now
            elif target in stored:
                states[target] = stored[target]  # not reporting right now: keep what it had
            else:
                silent.append(self._title_of(target))
        if not states:
            raise HomeAssistantError("Nothing to store: none of the things reports its state")
        config = {**(old or {}), "name": name, "entities": states}
        records: list[dict] = []
        if config != old:
            await configfile.async_write(self.hass, configfile.SCENE, key, config)
            records.append({"type": "scene_config", "target": key, "old": old, "new": True})
        entity_id = configfile.entity_id_of(self.hass, configfile.SCENE, key)
        self._speakable(entity_id, aliases, records if old else [], expose=old is None)
        self._already_reviewed("homeassistant", entity_id, records)
        if records:
            self._push_undo(None, name, records)
            self._changed()
        return {"entity_id": entity_id, "name": name, "count": len(states), "silent": silent}

    def _speakable(
        self: HauskarteManager, entity_id: str, aliases: list[str] | None, records: list[dict], expose: bool
    ) -> None:
        ent_reg = er.async_get(self.hass)
        entry = ent_reg.async_get(entity_id)
        if aliases is not None and (clean := _clean_aliases(aliases)) != alias_strings(entry.aliases):
            records.append(
                {
                    "type": "entity_aliases",
                    "target": entity_id,
                    "old": serialize_aliases(entry.aliases),
                    "new": clean,
                }
            )
            ent_reg.async_update_entity(entity_id, aliases=build_aliases(entry.aliases, clean))
        if expose:
            async_expose_entity(self.hass, ASSISTANT, entity_id, True)

    def _already_reviewed(self: HauskarteManager, platform: str, entity_id: str, records: list[dict]) -> None:
        """Made here on purpose: it does not bring its integration back into the clean-up list."""
        store = self.data.get("reviewed") or {}
        done = store.get(f"standalone:{platform}")
        if not done or done.get("fp") is None or entity_id in done["fp"].split("|"):
            return
        new = {**done, "fp": "|".join(sorted([*filter(None, done["fp"].split("|")), entity_id]))}
        records.append({"type": "reviewed", "target": f"standalone:{platform}", "old": done, "new": new})
        store[f"standalone:{platform}"] = new

    async def _config_delete(self: HauskarteManager, kind: str, entity_id: str) -> dict:
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None or entry.platform != configfile.PLATFORM[kind]:
            raise HomeAssistantError("Only what was made in Home Assistant can be deleted here")
        title = self._title_of(entity_id)
        snapshot = self._entity_snapshot(entry)
        key = entry.unique_id
        if key not in await configfile.async_read_all(self.hass, kind):
            raise HomeAssistantError("Only what was made in Home Assistant can be deleted here")
        old = await configfile.async_write(self.hass, kind, key, None)
        record = {"type": f"{kind}_config", "target": key, "old": old, "new": None, "entity": snapshot}
        if kind == configfile.SCRIPT:
            record["command"] = (self.data.get("commands") or {}).pop(key, None)
        self._push_undo(None, title, [record])
        self._changed()
        return {"changes": 1, "name": title}

    async def scene_delete(self: HauskarteManager, entity_id: str) -> dict:
        return await self._config_delete(configfile.SCENE, entity_id)

    async def _undo_config(self: HauskarteManager, rec: dict) -> None:
        """Put a scene or script back as it was before the change (nothing before: take it away)."""
        kind = rec["type"].removesuffix("_config")
        key = rec["target"]
        try:
            await configfile.async_write(self.hass, kind, key, rec["old"])
        except HomeAssistantError:
            _LOGGER.exception("Hauskarte: undoing the change to %s %s failed", kind, key)
            return
        if kind == configfile.SCRIPT:
            store = self.data.setdefault("commands", {})
            if rec.get("command"):
                store[key] = rec["command"]
            else:
                store.pop(key, None)
        entity_id = configfile.entity_id_of(self.hass, kind, key)
        if entity_id and (snap := rec.get("entity")):
            ent_reg = er.async_get(self.hass)
            if entity_id != snap["entity_id"] and ent_reg.async_get(snap["entity_id"]) is None:
                ent_reg.async_update_entity(entity_id, new_entity_id=snap["entity_id"])
                entity_id = snap["entity_id"]
            area_id = snap.get("area_id")
            ent_reg.async_update_entity(
                entity_id,
                name=snap.get("name"),
                area_id=area_id if area_id and ar.async_get(self.hass).async_get_area(area_id) else None,
                aliases=build_aliases(ent_reg.async_get(entity_id).aliases, snap.get("aliases") or []),
            )
            async_expose_entity(self.hass, ASSISTANT, entity_id, bool(snap.get("exposed")))
        self._changed()

    # scenes by voice ("remember this as …"): the same scenes, from a script or automation

    async def service_save_scene(
        self: HauskarteManager,
        name: str,
        area_ids: list[str] | None = None,
        device_id: str | None = None,
        covers: bool = False,
    ) -> dict:
        """Store the lights of some rooms as a scene; the same name again replaces it.

        Without rooms: the room of the device that asks.
        """
        if not area_ids and device_id:
            dev = dr.async_get(self.hass).async_get(device_id)
            area_ids = [dev.area_id] if dev and dev.area_id else []
        places = voice.scene_places(self._inventory(), [], self._light_effects(), self.is_locked)
        chosen = [p for p in places if set(p["area_ids"]) & set(area_ids or [])]
        ids = [i["entity_id"] for p in chosen for i in p["lights"] + (p["covers"] if covers else [])]
        if not ids:
            raise HomeAssistantError("No room with lights")
        existing = None
        own = await configfile.async_read_all(self.hass, configfile.SCENE)
        for entry in er.async_get(self.hass).entities.values():
            if (
                entry.platform == "homeassistant"
                and entry.domain == "scene"
                and entry.unique_id in own
                and normalize(name)
                in {normalize(n) for n in [self._title_of(entry.entity_id), *alias_strings(entry.aliases)]}
            ):
                existing = entry.entity_id
        if existing:
            name = self._title_of(existing)
        result = await self.scene_save(name, ids, existing)
        return {**result, "rooms": [p["name"] for p in chosen], "replaced": existing is not None}

    async def service_delete_scene(self: HauskarteManager, name: str) -> dict:
        own = await configfile.async_read_all(self.hass, configfile.SCENE)
        for entry in er.async_get(self.hass).entities.values():
            if (
                entry.platform == "homeassistant"
                and entry.domain == "scene"
                and entry.unique_id in own
                and normalize(name) == normalize(self._title_of(entry.entity_id))
            ):
                return await self.scene_delete(entry.entity_id)
        raise HomeAssistantError(f"There is no scene called {name}")

    # --- voice commands ---------------------------------------------------------------

    async def command_draft(self: HauskarteManager, text: str) -> dict:
        """The language model turns a request into steps; nothing is stored or switched yet."""
        if not model.configured(self.options):
            raise HomeAssistantError("No language model configured")
        things = voice.command_things(self._inventory(), self.is_locked)
        try:
            answer = await model.ask_json(
                self.hass,
                self.options,
                voice.command_prompt(things, self.hass.config.language),
                text.strip()[:1000],
            )
        except model.LLMError as err:
            raise HomeAssistantError(f"The language model did not answer: {err}") from err
        draft = voice.parse_command(answer, things)
        return {**draft, "steps": self._steps_out(draft["steps"])}

    def _checked_steps(self: HauskarteManager, steps: list[dict]) -> list[dict]:
        allowed = {t["entity_id"] for t in voice.command_things(self._inventory(), self.is_locked)}
        clean, dropped = voice.clean_steps(steps, allowed)
        if not clean:
            raise HomeAssistantError("The command has no steps")
        if dropped:
            raise HomeAssistantError("A step uses something the assistant may not use")
        return clean

    async def command_test(self: HauskarteManager, steps: list[dict]) -> dict:
        """Run the steps once, without storing anything."""
        sequence = cv.SCRIPT_SCHEMA(voice.compile_steps(self._checked_steps(steps)))
        script = Script(self.hass, sequence, "Hauskarte", DOMAIN)
        self.entry.async_create_background_task(
            self.hass, script.async_run(context=Context()), "hauskarte_command_test"
        )
        return {"started": True}

    async def command_save(
        self: HauskarteManager,
        name: str,
        when: str,
        text: str,
        steps: list[dict],
        entity_id: str | None = None,
        aliases: list[str] | None = None,
    ) -> dict:
        """Create a voice command (or change `entity_id`) as a Home Assistant script. One undo step."""
        name = name.strip()[:60]
        if not name:
            raise HomeAssistantError("The command needs a name")
        if self._name_taken(name, entity_id):
            raise HomeAssistantError(f"There is already a scene or command called {name}")
        clean = self._checked_steps(steps)
        ent_reg = er.async_get(self.hass)
        store = self.data.setdefault("commands", {})
        scripts = await configfile.async_read_all(self.hass, configfile.SCRIPT)
        old = None
        if entity_id:
            entry = ent_reg.async_get(entity_id)
            key = entry.unique_id if entry else ""
            if key not in store or key not in scripts:
                raise HomeAssistantError("Only commands made here can be changed here")
            old = scripts[key]
        else:
            base = key = slugify(name) or "command"
            n = 2
            while (
                key in scripts or ent_reg.async_get(f"script.{key}") or self.hass.states.get(f"script.{key}")
            ):
                key, n = f"{base}_{n}", n + 1
        sequence = voice.compile_steps(clean)
        config = {
            **(old or {"mode": "restart"}),
            "alias": name,
            "description": when.strip()[:300],
            "sequence": sequence,
        }
        records: list[dict] = []
        before = store.get(key)
        await configfile.async_write(self.hass, configfile.SCRIPT, key, config)
        records.append({"type": "script_config", "target": key, "old": old, "new": True, "command": before})
        store[key] = {"text": text.strip()[:1000], "steps": clean, "sequence": sequence}
        entity_id = configfile.entity_id_of(self.hass, configfile.SCRIPT, key)
        self._speakable(entity_id, aliases, records if old else [], expose=old is None)
        self._already_reviewed("script", entity_id, records)
        self._push_undo(None, name, records)
        self._changed()
        return {"entity_id": entity_id, "name": name}

    async def command_delete(self: HauskarteManager, entity_id: str) -> dict:
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None or entry.unique_id not in (self.data.get("commands") or {}):
            raise HomeAssistantError("Only commands made here can be deleted here")
        return await self._config_delete(configfile.SCRIPT, entity_id)

    # --- advice --------------------------------------------------------------------------

    def _gone(self: HauskarteManager) -> list[str]:
        """Released for the assistant, but no longer there."""
        data = self.hass.data.get("homeassistant.exposed_entities")
        ent_reg = er.async_get(self.hass)
        return sorted(
            entity_id
            for entity_id, item in getattr(data, "entities", {}).items()
            if (item.assistants.get(ASSISTANT) or {}).get("should_expose")
            and self.hass.states.get(entity_id) is None
            and ent_reg.async_get(entity_id) is None
        )

    def _advice_view(self: HauskarteManager) -> dict:
        advice = self.data.get("advice") or {}
        items = []
        for change in advice.get("changes") or []:
            ids = [
                e
                for e in change["ids"]
                if er.async_get(self.hass).async_get(e) is not None
                and async_should_expose(self.hass, ASSISTANT, e) != change["see"]
                and not (change["see"] and self.is_locked(e))
            ]
            if ids:
                items.append(
                    {
                        "see": change["see"],
                        "reason": change["reason"],
                        "items": [
                            {"entity_id": e, "name": voice.spoken_title(self._title_of(e))} for e in ids
                        ],
                    }
                )
        return {"at": advice.get("at"), "changes": items, "gone": self._gone(), "error": advice.get("error")}

    def start_voice_advice(self: HauskarteManager) -> bool:
        if not model.configured(self.options):
            raise HomeAssistantError("No language model configured")
        if self._scan_task and not self._scan_task.done():
            return False
        turned_down = self.data.get("advice_no") or {}
        items = [
            x
            for x in self.exposure_overview()["entities"]
            if x["status"] in (fn_status.ASSISTANT, fn_status.HA)
            and not x["quiet"]
            and not x["technical"]
            and (x["status"] == fn_status.ASSISTANT or x["role"] == fn_status.CONTROL)
            and x["entity_id"] not in turned_down
            and not self.is_locked(x["entity_id"])
        ]
        batches = [items[i : i + voice.ADVICE_BATCH] for i in range(0, len(items), voice.ADVICE_BATCH)]
        self.progress = {
            "running": True,
            "phase": "ai",
            "task": "voice",
            "done": 0,
            "total": len(batches),
            "error": None,
        }
        self._scan_task = self.entry.async_create_background_task(
            self.hass, self._voice_advice(batches), "hauskarte_voice_advice"
        )
        return True

    async def _voice_advice(self: HauskarteManager, batches: list[list[dict]]) -> None:
        """One question after the other: the model is shared with the voice assistant."""
        found: dict[tuple[bool, str], list[str]] = {}
        try:
            for batch in batches:
                try:
                    answer = await model.ask_json(
                        self.hass,
                        self.options,
                        voice.advice_prompt(batch, self.hass.config.language),
                        "What should change?",
                    )
                except model.LLMError as err:
                    _LOGGER.warning("Hauskarte voice advice failed: %s", err)
                    self.progress["error"] = str(err)
                else:
                    for change in voice.parse_advice(answer, batch):
                        found.setdefault((change["see"], change["reason"]), []).extend(change["ids"])
                self.progress["done"] += 1
            if found or not self.progress["error"]:
                self.data["advice"] = {
                    "at": dt_util.utcnow().isoformat(),
                    "changes": [
                        {"see": see, "reason": reason, "ids": ids} for (see, reason), ids in found.items()
                    ],
                }
        finally:
            self.progress["running"] = False
            self.progress["phase"] = None
            self._changed()

    def voice_advice_apply(
        self: HauskarteManager, see: list[str], hide: list[str], turn_down: list[str]
    ) -> dict:
        """Take over ticked advice in one undo step; what is turned down is not suggested again."""
        records: list[dict] = []
        gone = set(self._gone())
        for entity_id in [*see, *hide]:
            if entity_id in gone:
                records.append({"type": "entity_exposed", "target": entity_id, "old": True, "new": False})
                async_expose_entity(self.hass, ASSISTANT, entity_id, False)
            elif er.async_get(self.hass).async_get(entity_id) is not None:
                self._apply_status(
                    entity_id, fn_status.ASSISTANT if entity_id in see else fn_status.HA, records
                )
        for entity_id in turn_down:
            self.data.setdefault("advice_no", {})[entity_id] = True
        if turn_down and (advice := self.data.get("advice")):
            for change in advice["changes"]:
                change["ids"] = [e for e in change["ids"] if e not in turn_down]
        self._decided_by_hand(records)
        if records:
            first = self._title_of([*see, *hide][0])
            rest = len(see) + len(hide) - 1
            self._push_undo(None, f"{first} +{rest}" if rest else first, records)
        self._changed()
        return {"changes": len(records)}

    # --- log ---------------------------------------------------------------------------------

    def voice_log_view(self: HauskarteManager) -> dict:
        self.voice_log.collect()
        ent_reg, dev_reg, area_reg = er.async_get(self.hass), dr.async_get(self.hass), ar.async_get(self.hass)

        def place(entry: dict) -> str | None:
            """The room of the loudspeaker, or its name."""
            sat = ent_reg.async_get(entry.get("satellite") or "")
            dev = dev_reg.async_get((sat.device_id if sat else entry.get("device")) or "")
            area_id = (sat.area_id if sat else None) or (dev.area_id if dev else None)
            if area_id and (area := area_reg.async_get_area(area_id)):
                return area.name
            if dev is not None:
                return dev.name_by_user or dev.name
            return None

        return {
            "days": self.data.get("voice_days") or 0,
            "entries": [
                {
                    **e,
                    "place": place(e),
                    "scenes": [self._title_of(s) for s in e.get("scenes") or []],
                    "tools": [
                        {**t, "title": self._title_of(f"script.{t['name'].removeprefix('script__')}")}
                        if t["name"].startswith("script__")
                        else t
                        for t in e["tools"]
                    ],
                }
                for e in reversed(self.voice_log.entries[-500:])
            ],
        }

    async def voice_log_set(self: HauskarteManager, days: int) -> dict:
        self.data["voice_days"] = days
        self._save()
        if days:
            self.voice_log.start()
            self.voice_log.collect()
        else:
            self.voice_log.stop()
            await self.voice_log.async_clear()
        return {"days": days}

    def voice_explain(self: HauskarteManager, run_id: str, entity_id: str) -> dict:
        """Mark a line as wrong and say what would help."""
        entry = next((e for e in self.voice_log.entries if e["id"] == run_id), None)
        if entry is None:
            raise HomeAssistantError("This line is no longer in the log")
        entry["wrong"] = {"entity_id": entity_id, "name": self._title_of(entity_id)}
        self.voice_log.save()
        result = voice.explain(self._inventory(), entry["text"], entity_id, self.is_locked(entity_id))
        return {**result, "entity_id": entity_id, "name": self._title_of(entity_id)}
