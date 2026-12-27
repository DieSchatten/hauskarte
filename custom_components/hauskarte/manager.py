"""Scan, keep decisions, apply and undo."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.homeassistant.exposed_entities import (
    async_expose_entity,
    async_should_expose,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import description, duplicates, kinds, model, review, rules, speech, units
from . import status as fn_status
from .const import (
    ASSISTANT,
    CONF_BATCH_SIZE,
    DEFAULT_BATCH_SIZE,
    DOMAIN,
    ISSUE_NEW,
    MAX_IMAGE_LENGTH,
    SENSOR_UNIQUE_ID,
    SIGNAL_CHANGED,
    STATUS_DONE,
    STATUS_IGNORED,
    STATUS_LATER,
    STATUS_OPEN,
    STORAGE_KEY,
    STORAGE_VERSION,
    UNDO_LIMIT,
    VERSION,
)
from .inventory import (
    alias_strings,
    build_aliases,
    build_inventory,
    deserialize_aliases,
    device_entries,
    device_entry_id,
    serialize_aliases,
)
from .rules import looks_technical
from .voice_manager import VoiceLog, VoiceMixin

_LOGGER = logging.getLogger(__name__)

WRITES_MAX_AGE = 3600  # seconds the write counts are kept
FUNCTIONS_BATCH = 3  # devices per question to the model
# undo records that only keep track (not a change anyone would count)
BOOKKEEPING = {"reviewed", "decision", "proposal"}


def values_from_proposal(prop: dict) -> dict:
    """The values to write when a proposal is accepted as it is."""
    return {
        "area_id": prop["proposed"]["area_id"],
        "name": prop["proposed"]["name"],
        "entities": {
            r["entity_id"]: {
                "exposed": r["proposed"]["exposed"],
                "aliases": r["proposed"]["aliases"],
                "remove": r["proposed"]["remove"],
            }
            for r in prop["entities"]
        },
    }


class HauskarteManager(VoiceMixin):
    """State of one Hauskarte installation."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._store: Store[dict] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict[str, Any] = {
            "proposals": {},
            "decisions": {},
            "undo": [],
            "last_scan": None,
            "layout": {},
            "notes": {},
            "plans": {},
            "seen": [],
            "pins": {},
            "shown": {},
            "duplicates": [],
            "dup_decisions": {},
            "merged": {},
            "history_checked": False,
            "ai": {},
            "kind_override": {},
            "icons": {},
            "groups": [],
            "irrelevant": {},
            "archive": {},
            "reviewed": {},
            "name_ok": {},
            "locked": {},
            "commands": {},
            "advice": {},
            "advice_no": {},
            "voice_days": 0,
        }
        self.voice_log = VoiceLog(hass, lambda: self.data.get("voice_days") or 0)
        self._undo_tasks: list[asyncio.Task] = []
        self.progress: dict[str, Any] = {
            "running": False,
            "phase": None,
            "done": 0,
            "total": 0,
            "error": None,
        }
        self._scan_task: asyncio.Task | None = None
        # state rows per entity in the last 24 h, read from the recorder now and then
        self._writes_cache: dict[str, int] | None = None
        self._writes_at: float = 0.0
        self._writes_loading = False
        self._wrapped_cache: dict[str, str] | None = None
        # moods and the name check: computed once, dropped whenever something may have changed
        self._speech_cache: tuple[list, dict] | None = None
        self._watch_unsub: Callable[[], None] | None = None
        self._refresh_unsub: Callable[[], None] | None = None

    @property
    def options(self) -> dict:
        return {**self.entry.data, **self.entry.options}

    async def async_load(self) -> None:
        if stored := await self._store.async_load():
            self.data.update(stored)
        self.data.pop("wizard", None)  # the start assistant of 0.15 and older
        if self.data.get("irrelevant"):
            self._migrate_irrelevant()
        await self.voice_log.async_load()

    def _migrate_irrelevant(self) -> None:
        """Up to 0.13 a device could be marked "not relevant". That is the status "hidden" now – one undo step."""
        records: list[dict] = []
        dev_reg = dr.async_get(self.hass)
        try:
            for device_id in list(self.data["irrelevant"]):
                if dev_reg.async_get(device_id) is not None:
                    self._device_status_records(device_id, fn_status.HIDDEN, records)
        except Exception:  # never block the start for this
            _LOGGER.exception("Hauskarte: moving 'not relevant' marks to 'hidden' failed")
            return
        self.data["irrelevant"] = {}
        self._push_undo(None, "Unwichtig → Ausgeblendet", records)
        self._save()

    def _inventory(self) -> dict:
        """Registries plus what the user decided about kinds."""
        inv = build_inventory(self.hass)
        for entity_id, kind in self.data.get("kind_override", {}).items():
            if entity_id in inv["entities"]:
                inv["entities"][entity_id]["kind_override"] = kind
        return inv

    def _save(self) -> None:
        self._store.async_delay_save(lambda: self.data, 1)

    def _changed(self) -> None:
        """Map, notes or registries changed: save and refresh the description sensor."""
        self._speech_cache = None
        self._save()
        async_dispatcher_send(self.hass, SIGNAL_CHANGED)

    @callback
    def async_shutdown(self) -> None:
        for unsub in (self._watch_unsub, self._refresh_unsub):
            if unsub:
                unsub()
        self._watch_unsub = self._refresh_unsub = None
        self.voice_log.stop()

    @callback
    def exposure_changed(self) -> None:
        self.enforce_locks()
        self.schedule_refresh()

    @callback
    def schedule_refresh(self) -> None:
        """Registries changed: refresh the description once things settle."""
        self._speech_cache = None
        if self._refresh_unsub:
            return

        @callback
        def _run(_now: Any) -> None:
            self._refresh_unsub = None
            async_dispatcher_send(self.hass, SIGNAL_CHANGED)

        self._refresh_unsub = async_call_later(self.hass, 5, _run)

    @callback
    def schedule_rules_scan(self, delay: float) -> None:
        """Rules-only scan a little later; repeated calls push it back."""
        if self._watch_unsub:
            self._watch_unsub()

        @callback
        def _run(_now: Any) -> None:
            self._watch_unsub = None
            self.start_scan(False)

        self._watch_unsub = async_call_later(self.hass, delay, _run)

    # --- scanning -------------------------------------------------------

    def start_scan(self, use_llm: bool) -> bool:
        if self._scan_task and not self._scan_task.done():
            return False
        self.progress = {"running": True, "phase": "rules", "done": 0, "total": 0, "error": None}
        self._scan_task = self.entry.async_create_background_task(
            self.hass, self._scan(use_llm), "hauskarte_scan"
        )
        return True

    async def async_scan(self, use_llm: bool) -> None:
        """Scan and wait for the result (used by the service and tests)."""
        if not self.start_scan(use_llm):
            raise HomeAssistantError("A scan is already running")
        assert self._scan_task is not None
        await self._scan_task

    async def _scan(self, use_llm: bool) -> None:
        try:
            inv = self._inventory()
            self.data["proposals"] = self._merge_with_decisions(rules.build_proposals(inv))
            self.data["last_scan"] = dt_util.utcnow().isoformat()
            self._save()
            self.progress["phase"] = "duplicates"
            await self._find_duplicates(inv)
            self._save()
            if use_llm and model.configured(self.options):
                await self._ask_llm(inv)
        except Exception as err:
            _LOGGER.exception("Hauskarte scan failed")
            self.progress["error"] = str(err)
        finally:
            self.progress["running"] = False
            self.progress["phase"] = None
            self._update_issue()
            self._save()

    # --- repairs ----------------------------------------------------------

    def _open_ids(self) -> set[str]:
        return {pid for pid, p in self.data["proposals"].items() if p["status"] == STATUS_OPEN}

    @callback
    def _update_issue(self) -> None:
        """One repairs entry while there are open proposals nobody has looked at yet."""
        open_ids = self._open_ids()
        new = open_ids - set(self.data["seen"])
        if not open_ids:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_NEW)
        elif new:
            safe = sum(1 for pid in new if self.data["proposals"][pid]["safe"])
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_NEW,
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_NEW,
                translation_placeholders={"count": str(len(new)), "safe": str(safe)},
            )

    @callback
    def mark_seen(self) -> None:
        """The user looked at the panel: nothing is new any more."""
        open_ids = self._open_ids()
        if set(self.data["seen"]) != open_ids:
            self.data["seen"] = sorted(open_ids)
            self._save()
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_NEW)

    def _merge_with_decisions(self, fresh: dict[str, dict]) -> dict[str, dict]:
        result = {}
        for pid, prop in fresh.items():
            if pid.startswith("device:") and self._device_out(pid[7:]):
                continue  # hidden or disabled as a whole: nothing to tidy up there
            decision = self.data["decisions"].get(pid)
            same = decision is not None and decision["fingerprint"] == prop["fingerprint"]
            if same and decision["status"] in (STATUS_DONE, STATUS_IGNORED):
                continue
            old = self.data["proposals"].get(pid)
            if old and old["fingerprint"] == prop["fingerprint"] and old["source"] == "llm":
                prop = old  # nothing changed since the model looked at it
            prop["status"] = STATUS_LATER if same and decision["status"] == STATUS_LATER else STATUS_OPEN
            result[pid] = prop
        # Decisions about units that no longer differ are kept; they are small.
        return result

    async def _ask_llm(self, inv: dict) -> None:
        todo = [
            p
            for p in self.data["proposals"].values()
            if p["status"] == STATUS_OPEN and p["source"] != "llm" and rules.needs_llm(p)
        ]
        size = max(1, int(self.options.get(CONF_BATCH_SIZE, DEFAULT_BATCH_SIZE)))
        self.progress.update(phase="llm", done=0, total=len(todo))
        # One batch at a time: the model server is shared with the voice assistant.
        for start in range(0, len(todo), size):
            batch = todo[start : start + size]
            try:
                answers = await model.suggest(self.hass, self.options, inv, batch)
            except model.LLMError as err:
                _LOGGER.warning("Hauskarte: language model failed: %s", err)
                self.progress["error"] = str(err)
                return
            for prop in batch:
                if (answer := answers.get(prop["id"])) and prop["id"] in self.data["proposals"]:
                    merged = rules.merge_llm(prop, answer, inv)
                    merged["status"] = prop["status"]
                    self.data["proposals"][prop["id"]] = merged
            self.progress["done"] += len(batch)
            self._save()

    # --- decisions ------------------------------------------------------

    # --- writing --------------------------------------------------------

    def apply(self, pid: str, values: dict) -> dict:
        """Write the chosen values for one proposal. Returns a summary."""
        prop = self.data["proposals"].get(pid)
        if prop is None:
            raise HomeAssistantError(f"Unknown proposal {pid}")
        kind, _, key = pid.partition(":")
        dev_reg = dr.async_get(self.hass)
        ent_reg = er.async_get(self.hass)
        area_reg = ar.async_get(self.hass)
        records: list[dict] = []

        def record(kind_: str, target: str, old: Any, new: Any) -> None:
            records.append({"type": kind_, "target": target, "old": old, "new": new})

        area_id = values.get("area_id", prop["current"]["area_id"]) or None
        if area_id and area_reg.async_get_area(area_id) is None:
            raise HomeAssistantError(f"Unknown area {area_id}")
        name = values.get("name", prop["current"]["name"])
        name = (name or "").strip()[:100] or None

        if kind == "device":
            dev = dev_reg.async_get(key)
            if dev is None:
                raise HomeAssistantError("Device no longer exists")
            if area_id != dev.area_id:
                record("device_area", key, dev.area_id, area_id)
                dev_reg.async_update_device(key, area_id=area_id)
            if name != dev.name_by_user:
                record("device_name", key, dev.name_by_user, name)
                dev_reg.async_update_device(key, name_by_user=name)
        else:
            ent = ent_reg.async_get(key)
            if ent is None:
                raise HomeAssistantError("Entity no longer exists")
            if area_id != ent.area_id:
                record("entity_area", key, ent.area_id, area_id)
                ent_reg.async_update_entity(key, area_id=area_id)
            if name != ent.name:
                record("entity_name", key, ent.name, name)
                ent_reg.async_update_entity(key, name=name)

        allowed = {r["entity_id"] for r in prop["entities"]}
        for entity_id, wanted in (values.get("entities") or {}).items():
            if entity_id not in allowed or (ent := ent_reg.async_get(entity_id)) is None:
                continue
            if wanted.get("remove"):
                record("entity_removed", entity_id, None, None)
                ent_reg.async_remove(entity_id)
                continue
            if wanted.get("status"):
                self._apply_status(entity_id, wanted["status"], records)
            elif "exposed" in wanted:
                old = async_should_expose(self.hass, ASSISTANT, entity_id)
                if bool(wanted["exposed"]) != old:
                    record("entity_exposed", entity_id, old, bool(wanted["exposed"]))
                    async_expose_entity(self.hass, ASSISTANT, entity_id, bool(wanted["exposed"]))
            if isinstance(wanted.get("aliases"), list):
                clean: list[str] = []
                for alias in wanted["aliases"]:
                    if isinstance(alias, str) and (alias := alias.strip()[:60]) and alias not in clean:
                        clean.append(alias)
                if clean != alias_strings(ent.aliases):
                    record("entity_aliases", entity_id, serialize_aliases(ent.aliases), clean)
                    ent_reg.async_update_entity(entity_id, aliases=build_aliases(ent.aliases, clean))

        if "on_map" in values:
            key = description.map_id(prop)
            old = self.data["shown"].get(key)
            if old != bool(values["on_map"]):
                record("map_visible", key, old, bool(values["on_map"]))
                self.data["shown"][key] = bool(values["on_map"])

        batch = self._push_undo(pid, prop["title"], records)

        inv = self._inventory()
        self.data["decisions"][pid] = {
            "status": STATUS_DONE,
            "fingerprint": rules.fingerprint(inv, pid),
            "title": prop["title"],
            "at": dt_util.utcnow().isoformat(),
        }
        del self.data["proposals"][pid]
        self._save()
        return {"changes": len(records), "batch": batch}

    def _push_undo(self, unit: str | None, title: str, records: list[dict]) -> str | None:
        if not records:
            return None
        batch = uuid.uuid4().hex[:10]
        self.data["undo"].append(
            {
                "batch": batch,
                "unit": unit,
                "title": title,
                "at": dt_util.utcnow().isoformat(),
                "records": records,
            }
        )
        del self.data["undo"][:-UNDO_LIMIT]
        return batch

    def apply_safe(self, ids: list[str] | None = None) -> dict:
        """Accept every safe proposal (or the given ones) as proposed."""
        done = changes = 0
        for pid in list(ids or self.data["proposals"]):
            prop = self.data["proposals"].get(pid)
            if prop is None or not prop["safe"] or prop["status"] != STATUS_OPEN:
                continue
            changes += self.apply(pid, values_from_proposal(prop))["changes"]
            done += 1
        return {"proposals": done, "changes": changes}

    def undo(self) -> dict:
        """Revert the most recent batch of changes."""
        if not self.data["undo"]:
            return {"reverted": 0, "skipped": 0}
        batch = self.data["undo"].pop()
        reverted, skipped = self._revert(batch["records"])
        if batch["unit"]:
            self.data["decisions"].pop(batch["unit"], None)
        self._changed()
        return {"reverted": reverted, "skipped": skipped, "title": batch["title"]}

    async def async_undo(self) -> dict:
        """undo(), and wait for what Home Assistant has to load again."""
        self._undo_tasks = []
        result = self.undo()
        if self._undo_tasks:
            await asyncio.gather(*self._undo_tasks)
            self._undo_tasks = []
        return result

    def _revert(self, records: list[dict]) -> tuple[int, int]:
        """Put back what the records changed, newest first."""
        dev_reg = dr.async_get(self.hass)
        ent_reg = er.async_get(self.hass)
        area_reg = ar.async_get(self.hass)
        floor_reg = fr.async_get(self.hass)
        reverted = skipped = 0
        exposed_before: dict[str, bool] = {}
        for rec in records:
            if rec["type"] == "entity_exposed":
                exposed_before.setdefault(rec["target"], rec["old"])
        for rec in reversed(records):
            target, old = rec["target"], rec["old"]
            kind = rec["type"]
            if kind in (
                "layout",
                "pin",
                "map_visible",
                "dup_decision",
                "kind_override",
                "icon",
                "irrelevant",
                "archive",
                "reviewed",
                "decision",
                "proposal",
                "name_ok",
                "locked",
            ):
                store = {
                    "locked": "locked",
                    "name_ok": "name_ok",
                    "decision": "decisions",
                    "proposal": "proposals",
                    "irrelevant": "irrelevant",
                    "archive": "archive",
                    "reviewed": "reviewed",
                    "layout": "layout",
                    "pin": "pins",
                    "map_visible": "shown",
                    "dup_decision": "dup_decisions",
                    "kind_override": "kind_override",
                    "icon": "icons",
                }[kind]
                self.data.setdefault(store, {})
                if old is None:
                    self.data[store].pop(target, None)
                else:
                    self.data[store][target] = old
                if kind == "dup_decision":
                    self.data["merged"].pop(target, None)
                reverted += 1
                continue
            if kind in ("scene_config", "script_config"):
                self._undo_tasks.append(self.hass.async_create_task(self._undo_config(rec)))
                reverted += 1
                continue
            if kind == "area_labels":
                if area_reg.async_get_area(target) is None:
                    skipped += 1
                    continue
                area_reg.async_update(target, labels=set(old))
                reverted += 1
                continue
            if kind in ("label_name", "group_created"):
                label_reg = lr.async_get(self.hass)
                if label_reg.async_get_label(target) is None:
                    skipped += 1
                    continue
                if kind == "label_name":
                    label_reg.async_update(target, name=old)
                else:
                    if target in self.data.get("groups", []):
                        self.data["groups"].remove(target)
                    if rec["new"]["created"]:
                        label_reg.async_delete(target)
                reverted += 1
                continue
            if kind == "group_deleted":
                label_reg = lr.async_get(self.hass)
                name = (
                    old["name"]
                    if not label_reg.async_get_label_by_name(old["name"])
                    else f"{old['name']} (2)"
                )
                label = label_reg.async_create(name, icon=old["icon"], description=old["description"])
                self.data.setdefault("groups", []).append(label.label_id)
                for area_id in old["areas"]:
                    area = area_reg.async_get_area(area_id)
                    if area is not None:
                        area_reg.async_update(area_id, labels=set(area.labels) | {label.label_id})
                reverted += 1
                continue
            if kind == "area_to_group":
                label_reg = lr.async_get(self.hass)
                name = (
                    old["name"] if not area_reg.async_get_area_by_name(old["name"]) else f"{old['name']} (2)"
                )
                back = area_reg.async_create(
                    name, floor_id=old["floor_id"], aliases=set(old["aliases"]), labels=set(old["labels"])
                )
                for device_id, moved_to in old["devices"].items():
                    dev = dev_reg.async_get(device_id)
                    if dev is not None and dev.area_id == moved_to:
                        dev_reg.async_update_device(device_id, area_id=back.id)
                for entity_id, moved_to in old["entities"].items():
                    ent = ent_reg.async_get(entity_id)
                    if ent is not None and ent.area_id == moved_to:
                        ent_reg.async_update_entity(entity_id, area_id=back.id)
                for member, labels in old["member_labels"].items():
                    if area_reg.async_get_area(member) is not None:
                        area_reg.async_update(member, labels=set(labels))
                if not old.get("label_was_group") and target in self.data.get("groups", []):
                    self.data["groups"].remove(target)
                if old.get("label_created") and label_reg.async_get_label(target) is not None:
                    label_reg.async_delete(target)
                if old["layout"] is not None:
                    self.data["layout"][back.id] = old["layout"]
                if old["note"]:
                    self.data["notes"][back.id] = old["note"]
                reverted += 1
                continue
            if kind == "area_merged":
                # bring the room back (new id) and move its things back to it
                name = old["name"]
                if area_reg.async_get_area_by_name(name):
                    name = f"{name} (2)"
                back = area_reg.async_create(name, floor_id=old["floor_id"], aliases=set(old["aliases"]))
                for device_id in old["devices"]:
                    dev = dev_reg.async_get(device_id)
                    if dev is not None and dev.area_id == target:
                        dev_reg.async_update_device(device_id, area_id=back.id)
                for entity_id in old["entities"]:
                    ent = ent_reg.async_get(entity_id)
                    if ent is not None and ent.area_id == target:
                        ent_reg.async_update_entity(entity_id, area_id=back.id)
                if area_reg.async_get_area(target) is not None:
                    area_reg.async_update(target, aliases=set(old["target_aliases"]))
                for store, mine, theirs in (
                    ("layout", "target_layout", "layout"),
                    ("notes", "target_note", "note"),
                ):
                    if old[mine] is None:
                        self.data[store].pop(target, None)
                    else:
                        self.data[store][target] = old[mine]
                    if old[theirs] is not None:
                        self.data[store][back.id] = old[theirs]
                reverted += 1
                continue
            if kind in ("area_aliases", "floor_aliases"):
                reg = area_reg if kind == "area_aliases" else floor_reg
                exists = reg.async_get_area(target) if kind == "area_aliases" else reg.async_get_floor(target)
                if exists is None:
                    skipped += 1
                    continue
                reg.async_update(target, aliases=set(old))
                reverted += 1
                continue
            if kind in ("area_floor", "area_created", "area_name"):
                if area_reg.async_get_area(target) is None:
                    skipped += 1
                    continue
                if kind == "area_floor":
                    area_reg.async_update(target, floor_id=old)
                elif kind == "area_name":
                    area_reg.async_update(target, name=old)
                else:
                    area_reg.async_delete(target)
                    self.data["layout"].pop(target, None)
                reverted += 1
                continue
            if kind in ("floor_created", "floor_update"):
                if floor_reg.async_get_floor(target) is None:
                    skipped += 1
                    continue
                if kind == "floor_update":
                    floor_reg.async_update(target, name=old["name"], level=old["level"])
                else:
                    floor_reg.async_delete(target)
                    self.data["plans"].pop(target, None)
                reverted += 1
                continue
            if kind.startswith("device_") and dev_reg.async_get(target) is None:
                skipped += 1
                continue
            # removed and converted records point at what is gone (or at a config entry) – handled below
            if (
                kind.startswith("entity_")
                and kind not in ("entity_exposed", "entity_removed", "entity_converted")
                and ent_reg.async_get(target) is None
            ):
                skipped += 1
                continue
            if kind == "device_disabled":
                dev_reg.async_update_device(target, disabled_by=dr.DeviceEntryDisabler(old) if old else None)
            elif kind == "device_area":
                dev_reg.async_update_device(target, area_id=old)
            elif kind == "device_name":
                dev_reg.async_update_device(target, name_by_user=old)
            elif kind == "entity_area":
                ent_reg.async_update_entity(target, area_id=old)
            elif kind == "entity_name":
                ent_reg.async_update_entity(target, name=old)
            elif kind == "entity_exposed":
                async_expose_entity(self.hass, ASSISTANT, target, bool(old))
            elif kind == "entity_hidden":
                ent_reg.async_update_entity(target, hidden_by=er.RegistryEntryHider(old) if old else None)
            elif kind == "entity_disabled":
                ent_reg.async_update_entity(
                    target, disabled_by=er.RegistryEntryDisabler(old) if old else None
                )
            elif kind == "entity_aliases":
                ent = ent_reg.async_get(target)
                ent_reg.async_update_entity(target, aliases=deserialize_aliases(ent.aliases, old))
            elif kind == "entity_converted":
                switch = old if isinstance(old, str) else None
                exposed = exposed_before.get(switch, rec.get("exposed")) if switch else None
                self.hass.async_create_task(self._undo_convert(target, switch, exposed))
            elif kind == "entity_removed" and isinstance(old, dict):
                if not self._restore_entity(old):
                    skipped += 1
                    continue
            else:  # removed before 0.15: nothing kept to bring it back
                skipped += 1
                continue
            reverted += 1
        return reverted, skipped

    # --- duplicates -----------------------------------------------------

    async def _history_transitions(self, entity_ids: list[str], days: int = 7) -> dict[str, list[float]]:
        """State change moments per entity from the recorder; empty if there is none."""
        if not entity_ids or "recorder" not in self.hass.config.components:
            return {}
        try:
            from homeassistant.components.recorder import history

            try:
                from homeassistant.helpers.recorder import get_instance
            except ImportError:  # before 2025
                from homeassistant.components.recorder import get_instance
        except ImportError:
            return {}
        start = dt_util.utcnow() - timedelta(days=days)

        def fetch() -> dict:
            return history.get_significant_states(
                self.hass,
                start,
                None,
                entity_ids,
                None,
                include_start_time_state=False,
                significant_changes_only=False,
                minimal_response=False,
                no_attributes=True,
            )

        try:
            states = await get_instance(self.hass).async_add_executor_job(fetch)
        except Exception:
            _LOGGER.warning("Hauskarte: history not readable, duplicates by name only", exc_info=True)
            return {}
        result = {}
        for entity_id, items in states.items():
            rows = []
            for item in items:
                if isinstance(item, dict):
                    state, when = item.get("state"), item.get("last_changed")
                    when = dt_util.parse_datetime(when) if isinstance(when, str) else when
                else:
                    state, when = item.state, item.last_changed
                if when is not None:
                    rows.append((when.timestamp(), state))
            result[entity_id] = duplicates.transitions(sorted(rows))
        return result

    async def _find_duplicates(self, inv: dict) -> None:
        merged_away = {o for m in self.data["merged"].values() for o in m["others"]}
        cand = duplicates.candidates(inv, merged_away)
        pairs = duplicates.name_pairs(inv, cand)
        times = await self._history_transitions(list(cand))
        pairs += duplicates.history_pairs(times, cand)
        self.data["duplicates"] = duplicates.build_groups(cand, pairs)
        self.data["history_checked"] = bool(times)

    def _group(self, key: str) -> dict:
        group = next((g for g in self.data["duplicates"] if g["key"] == key), None)
        if group is None:
            raise HomeAssistantError("Unknown duplicate group")
        return group

    def merge(self, key: str, primary: str, area_id: str | None = None) -> dict:
        """One entity for the assistant; the others hidden and not exposed. Integrations untouched."""
        group = self._group(key)
        ids = [m["entity_id"] for m in group["members"]]
        if primary not in ids:
            raise HomeAssistantError("Primary is not in the group")
        ent_reg = er.async_get(self.hass)
        main = ent_reg.async_get(primary)
        if main is None:
            raise HomeAssistantError("Entity no longer exists")
        records: list[dict] = []
        if not async_should_expose(self.hass, ASSISTANT, primary):
            records.append({"type": "entity_exposed", "target": primary, "old": False, "new": True})
            async_expose_entity(self.hass, ASSISTANT, primary, True)
        member_area = next((m["area_id"] for m in group["members"] if m["area_id"]), None)
        primary_area = next(m["area_id"] for m in group["members"] if m["entity_id"] == primary)
        if area_id and ar.async_get(self.hass).async_get_area(area_id) is None:
            raise HomeAssistantError("Unknown area")
        wanted_area = area_id or (member_area if primary_area is None else None)
        if wanted_area and wanted_area != primary_area:
            # the room belongs to the device of the main entity when it has one
            dev_reg = dr.async_get(self.hass)
            dev = dev_reg.async_get(main.device_id) if main.device_id else None
            if dev is not None and main.area_id is None:
                records.append(
                    {"type": "device_area", "target": dev.id, "old": dev.area_id, "new": wanted_area}
                )
                dev_reg.async_update_device(dev.id, area_id=wanted_area)
            else:
                records.append(
                    {"type": "entity_area", "target": primary, "old": main.area_id, "new": wanted_area}
                )
                ent_reg.async_update_entity(primary, area_id=wanted_area)
        # The other names become aliases, so whatever people called it still works.
        aliases = alias_strings(main.aliases)
        for m in group["members"]:
            if m["entity_id"] != primary and not looks_technical(m["title"]) and m["title"] not in aliases:
                aliases.append(m["title"])
        if aliases != alias_strings(main.aliases):
            records.append(
                {
                    "type": "entity_aliases",
                    "target": primary,
                    "old": serialize_aliases(main.aliases),
                    "new": aliases,
                }
            )
            ent_reg.async_update_entity(primary, aliases=build_aliases(main.aliases, aliases))
        others = [i for i in ids if i != primary]
        for other in others:
            ent = ent_reg.async_get(other)
            if ent is None:
                continue
            if async_should_expose(self.hass, ASSISTANT, other):
                records.append({"type": "entity_exposed", "target": other, "old": True, "new": False})
                async_expose_entity(self.hass, ASSISTANT, other, False)
            if ent.hidden_by is None:
                records.append({"type": "entity_hidden", "target": other, "old": None, "new": "user"})
                ent_reg.async_update_entity(other, hidden_by=er.RegistryEntryHider.USER)
        records.append(
            {
                "type": "dup_decision",
                "target": key,
                "old": self.data["dup_decisions"].get(key),
                "new": "merged",
            }
        )
        self.data["dup_decisions"][key] = "merged"
        title = next(m["title"] for m in group["members"] if m["entity_id"] == primary)
        self.data["merged"][key] = {
            "primary": primary,
            "others": others,
            "title": title,
            "members": group["members"],
            "records": [r for r in records if r["type"] != "dup_decision"],
            "at": dt_util.utcnow().isoformat(),
        }
        self._push_undo(None, title, records)
        self._changed()
        return {"changes": len(records) - 1}

    def unmerge(self, key: str) -> dict:
        merged = self.data["merged"].get(key)
        if merged is None:
            raise HomeAssistantError("Not merged")
        reverted, skipped = self._revert(merged["records"])
        self.data["merged"].pop(key, None)
        self.data["dup_decisions"].pop(key, None)
        self._changed()
        return {"reverted": reverted, "skipped": skipped}

    def not_duplicate(self, key: str) -> None:
        self._group(key)
        old = self.data["dup_decisions"].get(key)
        self.data["dup_decisions"][key] = "different"
        self._push_undo(None, key, [{"type": "dup_decision", "target": key, "old": old, "new": "different"}])
        self._changed()

    # --- AI review ----------------------------------------------------------

    def start_ai_review(self, only: list[str] | None = None) -> bool:
        if not model.configured(self.options):
            raise HomeAssistantError("No language model configured")
        if self._scan_task and not self._scan_task.done():
            return False
        total = len(only) if only else 4
        self.progress = {
            "running": True,
            "phase": "ai",
            "task": None,
            "done": 0,
            "total": total,
            "error": None,
        }
        self._scan_task = self.entry.async_create_background_task(
            self.hass, self._ai_review(only), "hauskarte_ai_review"
        )
        return True

    async def async_ai_review(self, only: list[str] | None = None) -> None:
        if not self.start_ai_review(only):
            raise HomeAssistantError("A scan is already running")
        assert self._scan_task is not None
        await self._scan_task

    async def _ai_review(self, only: list[str] | None = None) -> None:
        """Ask the model about each cleanup step, one question after the other."""
        inv = self._inventory()
        snap = self.snapshot()
        language = self.hass.config.language
        area_names = {a["area_id"]: a["name"] for a in snap["areas"]}
        # a partial review (e.g. only rooms → floors) keeps the other answers
        result: dict[str, Any] = dict(self.data.get("ai") or {}) if only else {}
        result["at"] = dt_util.utcnow().isoformat()
        result["errors"] = {k: v for k, v in (result.get("errors") or {}).items() if only and k not in only}
        room_devices: dict[str, list[str]] = {}
        for dev in inv["devices"].values():
            if dev.get("area_id") and dev["entity_ids"]:
                room_devices.setdefault(dev["area_id"], []).append(
                    f"{kinds.device_kind(inv, dev)}: {dev.get('name') or dev.get('model') or '?'}"
                )
        silent = [
            {**d, "integration": g["integration"]}
            for g in snap["devices"]
            for d in g["devices"]
            if d["silent"]
        ]
        tasks = [
            (
                "floors",
                review.floors_task(inv, room_devices, language),
                lambda d: review.parse_floors(d, inv),
            ),
            (
                "duplicates",
                review.duplicates_task(snap["duplicates"], area_names) if snap["duplicates"] else None,
                lambda d: review.parse_duplicates(d, snap["duplicates"]),
            ),
            (
                "orphans",
                review.orphans_task(snap["orphans"]) if snap["orphans"] else None,
                lambda d: review.parse_orphans(d, snap["orphans"]),
            ),
            (
                "silent",
                review.silent_task(silent) if silent else None,
                lambda d: review.parse_silent(d, silent),
            ),
        ]
        try:
            for name, prompt, parse in tasks:
                if only and name not in only:
                    continue
                self.progress["task"] = name
                if prompt is not None:
                    try:
                        answer = await model.ask_json(
                            self.hass, self.options, review.system(language), prompt
                        )
                        result[name] = parse(answer)
                    except model.LLMError as err:
                        _LOGGER.warning("Hauskarte AI review %s failed: %s", name, err)
                        result["errors"][name] = str(err)
                self.progress["done"] += 1
            self.data["ai"] = result
        except Exception as err:
            _LOGGER.exception("Hauskarte AI review failed")
            self.progress["error"] = str(err)
        finally:
            self.progress.update(running=False, phase=None, task=None)
            if result["errors"]:
                self.progress["error"] = "; ".join(f"{k}: {v}" for k, v in result["errors"].items())
            self._changed()

    def apply_floor_plan(self, floors: list[dict], rooms: list[dict]) -> dict:
        """Floor names/levels and room → floor in one undo step (e.g. from the AI review)."""
        floor_reg = fr.async_get(self.hass)
        area_reg = ar.async_get(self.hass)
        records: list[dict] = []
        for f in floors:
            floor = floor_reg.async_get_floor(f["floor_id"])
            if floor is None:
                continue
            changes: dict[str, Any] = {}
            if f.get("name") and f["name"].strip() and f["name"].strip() != floor.name:
                changes["name"] = f["name"].strip()[:60]
            if "level" in f and f["level"] != floor.level:
                changes["level"] = f["level"]
            if changes:
                records.append(
                    {
                        "type": "floor_update",
                        "target": floor.floor_id,
                        "old": {"name": floor.name, "level": floor.level},
                        "new": changes,
                    }
                )
                floor_reg.async_update(floor.floor_id, **changes)
        for r in rooms:
            area = area_reg.async_get_area(r["area_id"])
            if area is None or (r["floor_id"] and floor_reg.async_get_floor(r["floor_id"]) is None):
                continue
            if area.floor_id != r["floor_id"]:
                records.append(
                    {"type": "area_floor", "target": area.id, "old": area.floor_id, "new": r["floor_id"]}
                )
                area_reg.async_update(area.id, floor_id=r["floor_id"])
        self._push_undo(None, "Etagen", records)
        self._changed()
        return {"changes": len(records)}

    def _ai_view(self, inv: dict) -> dict:
        """The stored AI review, minus what has been done meanwhile."""
        ai = self.data.get("ai") or {}
        if not ai:
            return {}
        floors_now = inv["floors"]

        # floors are set by hand (a handful, no AI wanted there); only rooms-to-floors is suggested.
        # A suggestion holds only while the room is where it was when the AI looked – changed since = decided.
        rooms = [
            r
            for r in (ai.get("floors") or {}).get("rooms", [])
            if r["area_id"] in inv["areas"]
            and r["floor_id"] in floors_now
            and inv["areas"][r["area_id"]].get("floor_id") == r.get("current_floor_id")
            and r.get("current_floor_id") != r["floor_id"]
        ]
        return {"at": ai.get("at"), "errors": ai.get("errors", {}), "floors": [], "rooms": rooms}

    # --- floors and rooms -------------------------------------------------

    def update_floor(self, floor_id: str, name: str | None, level: int | None, set_level: bool) -> None:
        floor_reg = fr.async_get(self.hass)
        floor = floor_reg.async_get_floor(floor_id)
        if floor is None:
            raise HomeAssistantError("Unknown floor")
        changes: dict[str, Any] = {}
        if name is not None and name.strip() and name.strip() != floor.name:
            changes["name"] = name.strip()[:60]
        if set_level and level != floor.level:
            changes["level"] = level
        if not changes:
            return
        old = {"name": floor.name, "level": floor.level}
        floor_reg.async_update(floor_id, **changes)
        self._push_undo(
            None, floor.name, [{"type": "floor_update", "target": floor_id, "old": old, "new": changes}]
        )
        self._changed()

    def update_area(self, area_id: str, name: str | None, floor_id: str | None, set_floor: bool) -> None:
        area_reg = ar.async_get(self.hass)
        area = area_reg.async_get_area(area_id)
        if area is None:
            raise HomeAssistantError("Unknown area")
        records = []
        if name is not None and name.strip() and name.strip() != area.name:
            try:
                area_reg.async_update(area_id, name=name.strip()[:60])
            except ValueError as err:  # Home Assistant allows every room name only once
                raise HomeAssistantError(f"Name already in use: {name.strip()}") from err
            records.append({"type": "area_name", "target": area_id, "old": area.name, "new": name.strip()})
        if set_floor and floor_id != area.floor_id:
            if floor_id and fr.async_get(self.hass).async_get_floor(floor_id) is None:
                raise HomeAssistantError("Unknown floor")
            records.append({"type": "area_floor", "target": area_id, "old": area.floor_id, "new": floor_id})
            area_reg.async_update(area_id, floor_id=floor_id)
        if records:
            self._push_undo(None, area.name, records)
            self._changed()

    def create_area(self, name: str, floor_id: str | None) -> str:
        name = (name or "").strip()[:60]
        if not name:
            raise HomeAssistantError("A room needs a name")
        area_reg = ar.async_get(self.hass)
        if area_reg.async_get_area_by_name(name):
            raise HomeAssistantError(f"Name already in use: {name}")
        area = area_reg.async_create(name, floor_id=floor_id)
        self._push_undo(None, name, [{"type": "area_created", "target": area.id, "old": None, "new": name}])
        self._changed()
        return area.id

    def area_references(self, area_id: str) -> dict:
        """Automations and scripts that name this room directly (devices keep their ids when rooms merge)."""
        found: dict[str, list[dict]] = {"automations": [], "scripts": []}
        for key, domain, func in (
            ("automations", "automation", "automations_with_area"),
            ("scripts", "script", "scripts_with_area"),
        ):
            if domain not in self.hass.config.components:
                continue
            try:
                module = __import__(f"homeassistant.components.{domain}", fromlist=[func])
                entity_ids = getattr(module, func)(self.hass, area_id)
            except (ImportError, AttributeError, KeyError):
                continue
            for entity_id in entity_ids:
                state = self.hass.states.get(entity_id)
                found[key].append({"entity_id": entity_id, "name": state.name if state else entity_id})
        return found

    def merge_areas(self, source_id: str, target_id: str) -> dict:
        """Move everything of one room into another; the old name stays as an alias. Undoable."""
        if source_id == target_id:
            raise HomeAssistantError("Choose two different rooms")
        area_reg = ar.async_get(self.hass)
        src = area_reg.async_get_area(source_id)
        dst = area_reg.async_get_area(target_id)
        if src is None or dst is None:
            raise HomeAssistantError("Unknown area")
        dev_reg = dr.async_get(self.hass)
        ent_reg = er.async_get(self.hass)
        moved_devices = [d.id for d in device_entries(dev_reg) if d.area_id == source_id]
        moved_entities = [e.entity_id for e in ent_reg.entities.values() if e.area_id == source_id]
        for device_id in moved_devices:
            dev_reg.async_update_device(device_id, area_id=target_id)
        for entity_id in moved_entities:
            ent_reg.async_update_entity(entity_id, area_id=target_id)
        aliases = set(dst.aliases) | set(src.aliases) | {src.name}
        aliases.discard(dst.name)
        old = {
            "name": src.name,
            "floor_id": src.floor_id,
            "aliases": sorted(src.aliases),
            "devices": moved_devices,
            "entities": moved_entities,
            "layout": self.data["layout"].get(source_id),
            "note": self.data["notes"].get(source_id),
            "target_aliases": sorted(dst.aliases),
            "target_layout": self.data["layout"].get(target_id),
            "target_note": self.data["notes"].get(target_id),
        }
        area_reg.async_update(target_id, aliases=aliases)
        if source_id in self.data["layout"]:
            self.data["layout"].setdefault(target_id, self.data["layout"][source_id])
            del self.data["layout"][source_id]
        if note := self.data["notes"].pop(source_id, None):
            mine = self.data["notes"].get(target_id)
            self.data["notes"][target_id] = f"{mine} · {note}" if mine else note
        area_reg.async_delete(source_id)
        self._push_undo(
            None,
            f"{src.name} → {dst.name}",
            [{"type": "area_merged", "target": target_id, "old": old, "new": None}],
        )
        self._changed()
        return {"devices": len(moved_devices), "entities": len(moved_entities)}

    # --- room groups (open spaces: "Wohnbereich" = Wohnzimmer + Esszimmer) -------------------------
    # A room group is a Home Assistant label on the member rooms, so automations can target it too.

    GROUP_DESCRIPTION = "Raumgruppe (Hauskarte)"

    def groups(self) -> list[dict]:
        label_reg = lr.async_get(self.hass)
        areas = list(ar.async_get(self.hass).async_list_areas())
        result = []
        for label_id in self.data.setdefault("groups", []):
            label = label_reg.async_get_label(label_id)
            if label is None:
                continue
            members = sorted((a.id for a in areas if label_id in a.labels), key=lambda i: i)
            result.append({"label_id": label_id, "name": label.name, "area_ids": members})
        return result

    def _set_area_labels(self, area_id: str, labels: set[str], records: list[dict]) -> None:
        area_reg = ar.async_get(self.hass)
        area = area_reg.async_get_area(area_id)
        if area is None or set(area.labels) == labels:
            return
        records.append(
            {"type": "area_labels", "target": area_id, "old": sorted(area.labels), "new": sorted(labels)}
        )
        area_reg.async_update(area_id, labels=labels)

    def _group_label(self, name: str, records: list[dict]) -> str:
        """The label for a group name: an existing one or a new one."""
        label_reg = lr.async_get(self.hass)
        label = label_reg.async_get_label_by_name(name)
        created = label is None
        if created:
            label = label_reg.async_create(name, icon="mdi:floor-plan", description=self.GROUP_DESCRIPTION)
        if label.label_id not in self.data["groups"]:
            self.data["groups"].append(label.label_id)
            records.append(
                {"type": "group_created", "target": label.label_id, "old": None, "new": {"created": created}}
            )
        return label.label_id

    def create_group(self, name: str, area_ids: list[str]) -> str:
        name = (name or "").strip()[:60]
        if not name:
            raise HomeAssistantError("A room group needs a name")
        area_reg = ar.async_get(self.hass)
        records: list[dict] = []
        label_id = self._group_label(name, records)
        for area_id in area_ids:
            area = area_reg.async_get_area(area_id)
            if area is not None:
                self._set_area_labels(area_id, set(area.labels) | {label_id}, records)
        self._push_undo(None, name, records)
        self._changed()
        return label_id

    def update_group(self, label_id: str, name: str | None, area_ids: list[str] | None) -> None:
        label_reg = lr.async_get(self.hass)
        label = label_reg.async_get_label(label_id)
        if label is None or label_id not in self.data.get("groups", []):
            raise HomeAssistantError("Unknown room group")
        records: list[dict] = []
        if name is not None and name.strip() and name.strip() != label.name:
            try:
                label_reg.async_update(label_id, name=name.strip()[:60])
            except ValueError as err:
                raise HomeAssistantError(f"Name already in use: {name.strip()}") from err
            records.append({"type": "label_name", "target": label_id, "old": label.name, "new": name.strip()})
        if area_ids is not None:
            for area in ar.async_get(self.hass).async_list_areas():
                labels = set(area.labels)
                labels = labels | {label_id} if area.id in area_ids else labels - {label_id}
                self._set_area_labels(area.id, labels, records)
        self._push_undo(None, label.name, records)
        self._changed()

    def delete_group(self, label_id: str) -> None:
        """Dissolve a group: the rooms stay, the label goes."""
        label_reg = lr.async_get(self.hass)
        label = label_reg.async_get_label(label_id)
        if label is None:
            raise HomeAssistantError("Unknown room group")
        members = [a.id for a in ar.async_get(self.hass).async_list_areas() if label_id in a.labels]
        old = {"name": label.name, "icon": label.icon, "description": label.description, "areas": members}
        for area_id in members:
            area = ar.async_get(self.hass).async_get_area(area_id)
            ar.async_get(self.hass).async_update(area_id, labels=set(area.labels) - {label_id})
        label_reg.async_delete(label_id)
        if label_id in self.data["groups"]:
            self.data["groups"].remove(label_id)
        self._push_undo(
            None, label.name, [{"type": "group_deleted", "target": label_id, "old": old, "new": None}]
        )
        self._changed()

    @staticmethod
    def _stem(name: str) -> str:
        """Wohnzimmer → wohn, Esszimmer → ess: what a device name in that room often starts with."""
        word = rules.normalize(name).replace(" ", "")
        for suffix in ("zimmer", "raum", "bereich", "kammer", "stube", "ecke", "room"):
            if word.endswith(suffix) and len(word) - len(suffix) >= 3:
                return word[: -len(suffix)]
        return word

    def convert_preview(self, area_id: str, member_ids: list[str]) -> dict:
        """What converting an area into a group would move, with a suggested room per device."""
        area_reg = ar.async_get(self.hass)
        if area_reg.async_get_area(area_id) is None:
            raise HomeAssistantError("Unknown area")
        members = [
            a for a in (area_reg.async_get_area(i) for i in member_ids) if a is not None and a.id != area_id
        ]
        inv = self._inventory()
        areas = {a.id: {"area_id": a.id, "name": a.name, "aliases": sorted(a.aliases)} for a in members}
        stems = {a.id: self._stem(a.name) for a in members}

        def suggest(*names: str | None) -> str | None:
            guess = rules.area_from_name(areas, *names) if areas else None
            if guess:
                return guess[0]
            words = " ".join(rules.normalize(n) for n in names if n).split()
            hits = [i for i, s in stems.items() if len(s) >= 3 and any(w.startswith(s) for w in words)]
            return hits[0] if len(hits) == 1 else None

        devices = [
            {
                "device_id": d["device_id"],
                "name": d.get("name") or d["device_id"],
                "what": kinds.device_kind(inv, d),
                "suggested": suggest(
                    d.get("name"), *(inv["entities"][e].get("title") for e in d["entity_ids"])
                ),
            }
            for d in inv["devices"].values()
            if d.get("area_id") == area_id
        ]
        entities = [
            {
                "entity_id": e["entity_id"],
                "name": e.get("title") or e["entity_id"],
                "what": kinds.entity_kind(e),
                "suggested": suggest(e.get("title")),
            }
            for e in inv["entities"].values()
            if e.get("area_id") == area_id
        ]
        return {"devices": devices, "entities": entities, "references": self.area_references(area_id)}

    def convert_area_to_group(
        self, area_id: str, member_ids: list[str], devices: dict[str, str], entities: dict[str, str]
    ) -> str:
        """Turn an area that is really several rooms into a room group: things move into the member rooms,
        the area is deleted and its name becomes the group label on the members. Undoable."""
        area_reg = ar.async_get(self.hass)
        area = area_reg.async_get_area(area_id)
        if area is None:
            raise HomeAssistantError("Unknown area")
        member_ids = [i for i in member_ids if i != area_id and area_reg.async_get_area(i) is not None]
        if not member_ids:
            raise HomeAssistantError("Choose at least one room for the group")
        dev_reg = dr.async_get(self.hass)
        ent_reg = er.async_get(self.hass)
        fallback = member_ids[0]
        moved_devices: dict[str, str] = {}
        for dev in device_entries(dev_reg):
            if dev.area_id == area_id:
                target = devices.get(dev.id) if devices.get(dev.id) in member_ids else fallback
                dev_reg.async_update_device(dev.id, area_id=target)
                moved_devices[dev.id] = target
        moved_entities: dict[str, str] = {}
        for ent in list(ent_reg.entities.values()):
            if ent.area_id == area_id:
                target = (
                    entities.get(ent.entity_id) if entities.get(ent.entity_id) in member_ids else fallback
                )
                ent_reg.async_update_entity(ent.entity_id, area_id=target)
                moved_entities[ent.entity_id] = target
        old = {
            "name": area.name,
            "floor_id": area.floor_id,
            "aliases": sorted(area.aliases),
            "labels": sorted(area.labels),
            "devices": moved_devices,
            "entities": moved_entities,
            "member_labels": {i: sorted(area_reg.async_get_area(i).labels) for i in member_ids},
            "layout": self.data["layout"].get(area_id),
            "note": self.data["notes"].get(area_id),
        }
        name = area.name
        area_reg.async_delete(area_id)  # first, so the group may take the same name in the label registry
        self.data["layout"].pop(area_id, None)
        self.data["notes"].pop(area_id, None)
        records: list[dict] = []
        label_id = self._group_label(name, records)
        old["label_created"] = any(r["type"] == "group_created" and r["new"]["created"] for r in records)
        old["label_was_group"] = not any(r["type"] == "group_created" for r in records)
        for member in member_ids:
            labels = set(area_reg.async_get_area(member).labels) | {label_id}
            area_reg.async_update(member, labels=labels)
        self._push_undo(
            None, name, [{"type": "area_to_group", "target": label_id, "old": old, "new": member_ids}]
        )
        self._changed()
        return label_id

    def set_device_area(self, device_id: str, area_id: str | None) -> None:
        dev_reg = dr.async_get(self.hass)
        dev = dev_reg.async_get(device_id)
        if dev is None:
            raise HomeAssistantError("Device no longer exists")
        if area_id and ar.async_get(self.hass).async_get_area(area_id) is None:
            raise HomeAssistantError("Unknown area")
        if dev.area_id == area_id:
            return
        records = [{"type": "device_area", "target": device_id, "old": dev.area_id, "new": area_id}]
        dev_reg.async_update_device(device_id, area_id=area_id)
        self._push_undo(None, dev.name_by_user or dev.name or device_id, records)
        self._refresh_unit(f"device:{device_id}")
        self._changed()

    def set_device_name(self, device_id: str, name: str | None) -> None:
        """Own name for a device (empty = back to the integration's name). Entities named after it follow."""
        dev_reg = dr.async_get(self.hass)
        dev = dev_reg.async_get(device_id)
        if dev is None:
            raise HomeAssistantError("Device no longer exists")
        name = (name or "").strip()[:100] or None
        if name == dev.name:
            name = None  # the same as the integration's name: no own name needed
        if dev.name_by_user == name:
            return
        records = [{"type": "device_name", "target": device_id, "old": dev.name_by_user, "new": name}]
        dev_reg.async_update_device(device_id, name_by_user=name)
        self._push_undo(None, name or dev.name or device_id, records)
        self._refresh_unit(f"device:{device_id}")
        self._changed()

    # --- map ------------------------------------------------------------

    @staticmethod
    def _floor_key(floor_id: str | None) -> str:
        return floor_id or ""

    def _rows(self, floor_id: str | None) -> int:
        plan = self.data["plans"].get(self._floor_key(floor_id)) or {}
        return int(plan.get("rows") or description.DEFAULT_ROWS)

    def _clamp(self, pos: dict, rows: int) -> dict:
        cols = description.GRID_COLUMNS
        try:
            x, y, w, h = (int(pos[k]) for k in "xywh")
        except (KeyError, TypeError, ValueError) as err:
            raise HomeAssistantError("Invalid position") from err
        x = min(max(x, 0), cols - 1)
        y = min(max(y, 0), rows - 1)
        return {"x": x, "y": y, "w": min(max(w, 1), cols - x), "h": min(max(h, 1), rows - y)}

    def set_position(self, area_id: str, pos: dict | None) -> None:
        area = ar.async_get(self.hass).async_get_area(area_id)
        if area is None:
            raise HomeAssistantError(f"Unknown area {area_id}")
        if pos is None:
            self.data["layout"].pop(area_id, None)
        else:
            self.data["layout"][area_id] = self._clamp(pos, self._rows(area.floor_id))
        self._changed()

    def set_note(self, key: str, text: str) -> None:
        if key != description.HOUSE_NOTE and ar.async_get(self.hass).async_get_area(key) is None:
            raise HomeAssistantError(f"Unknown area {key}")
        text = (text or "").strip()[:500]
        if text:
            self.data["notes"][key] = text
        else:
            self.data["notes"].pop(key, None)
        self._changed()

    def set_floor_plan(self, floor_id: str | None, image: str | None, rows: int | None) -> None:
        if floor_id and fr.async_get(self.hass).async_get_floor(floor_id) is None:
            raise HomeAssistantError(f"Unknown floor {floor_id}")
        plan = self.data["plans"].setdefault(self._floor_key(floor_id), {})
        if image is not None:
            if not image.startswith("data:image/") or len(image) > MAX_IMAGE_LENGTH:
                raise HomeAssistantError("Image must be a data URL below 2 MB")
            plan["image"] = image
            plan["version"] = hashlib.sha1(image.encode()).hexdigest()[:8]
        if rows is not None:
            plan["rows"] = min(max(int(rows), 4), 60)
        self._changed()

    def remove_floor_image(self, floor_id: str | None) -> None:
        plan = self.data["plans"].get(self._floor_key(floor_id)) or {}
        plan.pop("image", None)
        plan.pop("version", None)
        plan.pop("detected", None)
        self._changed()

    def floor_image(self, floor_id: str | None) -> str | None:
        return (self.data["plans"].get(self._floor_key(floor_id)) or {}).get("image")

    async def async_detect_plan(self, floor_id: str | None, gridded_image: str) -> list[dict]:
        """Let the vision model propose rooms; they wait on the map for review."""
        if not gridded_image.startswith("data:image/") or len(gridded_image) > MAX_IMAGE_LENGTH:
            raise HomeAssistantError("Image must be a data URL below 2 MB")
        inv = self._inventory()
        floor = inv["floors"].get(floor_id or "")
        try:
            rooms = await model.detect_rooms(
                self.hass,
                self.options,
                inv,
                floor["name"] if floor else "",
                gridded_image,
                description.GRID_COLUMNS,
                self._rows(floor_id),
            )
        except model.LLMError as err:
            raise HomeAssistantError(str(err)) from err
        self.data["plans"].setdefault(self._floor_key(floor_id), {})["detected"] = rooms
        self._changed()
        return rooms

    def discard_detected(self, floor_id: str | None) -> None:
        (self.data["plans"].get(self._floor_key(floor_id)) or {}).pop("detected", None)
        self._changed()

    def place_rooms(self, floor_id: str | None, rooms: list[dict], title: str) -> dict:
        """Put rooms on a floor; creates missing areas and moves areas to this floor. One undo step."""
        if floor_id and fr.async_get(self.hass).async_get_floor(floor_id) is None:
            raise HomeAssistantError(f"Unknown floor {floor_id}")
        area_reg = ar.async_get(self.hass)
        rows = self._rows(floor_id)
        records: list[dict] = []
        placed = []
        for room in rooms:
            pos = self._clamp(room, rows)
            area = area_reg.async_get_area(room["area_id"]) if room.get("area_id") else None
            if area is None:
                name = (room.get("name") or "").strip()[:60]
                if not name:
                    raise HomeAssistantError("A new room needs a name")
                area = area_reg.async_get_area_by_name(name)
                if area is None:
                    area = area_reg.async_create(name, floor_id=floor_id)
                    records.append({"type": "area_created", "target": area.id, "old": None, "new": name})
            if area.floor_id != floor_id:
                records.append(
                    {"type": "area_floor", "target": area.id, "old": area.floor_id, "new": floor_id}
                )
                area_reg.async_update(area.id, floor_id=floor_id)
            records.append(
                {"type": "layout", "target": area.id, "old": self.data["layout"].get(area.id), "new": pos}
            )
            self.data["layout"][area.id] = pos
            placed.append(area.id)
        batch = self._push_undo(None, title, records)
        self._changed()
        return {"placed": placed, "batch": batch}

    def accept_detected(self, floor_id: str | None, rooms: list[dict]) -> dict:
        result = self.place_rooms(floor_id, rooms, "Grundriss")
        self.discard_detected(floor_id)
        return result

    def create_floor(self, name: str, level: int | None) -> str:
        name = (name or "").strip()[:60]
        if not name:
            raise HomeAssistantError("A floor needs a name")
        floor_reg = fr.async_get(self.hass)
        if floor_reg.async_get_floor_by_name(name):
            raise HomeAssistantError(f"Floor {name} exists")
        floor = floor_reg.async_create(name, level=level)
        self._push_undo(
            None, name, [{"type": "floor_created", "target": floor.floor_id, "old": None, "new": name}]
        )
        self._changed()
        return floor.floor_id

    def _refresh_unit(self, pid: str) -> None:
        """Recompute one proposal after a change made on the map."""
        if pid not in self.data["proposals"]:
            return
        fresh = rules.build_proposals(self._inventory()).get(pid)
        if fresh is None:
            del self.data["proposals"][pid]
        else:
            fresh["status"] = self.data["proposals"][pid]["status"]
            self.data["proposals"][pid] = fresh

    def place_item(self, item_id: str, kind: str, area_id: str, x: float, y: float) -> dict:
        """Put a device (or device-less entity) into a room at a spot. Moves it to that area."""
        if ar.async_get(self.hass).async_get_area(area_id) is None:
            raise HomeAssistantError(f"Unknown area {area_id}")
        records: list[dict] = []
        if kind == "device":
            dev_reg = dr.async_get(self.hass)
            dev = dev_reg.async_get(item_id)
            if dev is None:
                raise HomeAssistantError("Device no longer exists")
            title = dev.name_by_user or dev.name or item_id
            if dev.area_id != area_id:
                records.append({"type": "device_area", "target": item_id, "old": dev.area_id, "new": area_id})
                dev_reg.async_update_device(item_id, area_id=area_id)
        else:
            ent_reg = er.async_get(self.hass)
            ent = ent_reg.async_get(item_id)
            if ent is None:
                raise HomeAssistantError("Entity no longer exists")
            state = self.hass.states.get(item_id)
            title = state.name if state else item_id
            if ent.area_id != area_id:
                records.append({"type": "entity_area", "target": item_id, "old": ent.area_id, "new": area_id})
                ent_reg.async_update_entity(item_id, area_id=area_id)
        pos = {"x": round(min(max(float(x), 0.03), 0.97), 3), "y": round(min(max(float(y), 0.03), 0.97), 3)}
        records.append({"type": "pin", "target": item_id, "old": self.data["pins"].get(item_id), "new": pos})
        self.data["pins"][item_id] = pos
        if self.data["shown"].get(item_id) is False:
            records.append({"type": "map_visible", "target": item_id, "old": False, "new": True})
            self.data["shown"][item_id] = True
        # A move inside the same room is not worth an undo step of its own.
        moved_room = any(r["type"] != "pin" for r in records)
        batch = self._push_undo(None, title, records) if moved_room else None
        self._refresh_unit(f"{kind}:{item_id}")
        self._changed()
        return {"batch": batch, "moved_room": moved_room}

    def set_icon(self, item_id: str, mdi: str | None, image: str | None) -> None:
        """Own symbol for a device on the map: an HA icon name or a small picture. None for both = default."""
        icons = self.data.setdefault("icons", {})
        old = icons.get(item_id)
        if image:
            if not image.startswith("data:image/") or len(image) > 200_000:
                raise HomeAssistantError("Icon must be an image below 150 kB")
            icons[item_id] = {"image": image}
        elif mdi:
            if not mdi.strip().startswith("mdi:"):
                raise HomeAssistantError("Icon name must start with mdi:")
            icons[item_id] = {"mdi": mdi.strip()[:64]}
        else:
            icons.pop(item_id, None)
        self._push_undo(
            None, item_id, [{"type": "icon", "target": item_id, "old": old, "new": icons.get(item_id)}]
        )
        self._changed()

    def set_visible(self, item_id: str, visible: bool) -> None:
        old = self.data["shown"].get(item_id)
        self.data["shown"][item_id] = visible
        self._push_undo(
            None, item_id, [{"type": "map_visible", "target": item_id, "old": old, "new": visible}]
        )
        self._changed()

    def devices_overview(self, inv: dict | None = None) -> list[dict]:
        """All devices by integration, for deciding what is still needed. Silent ones first."""
        dev_reg = dr.async_get(self.hass)
        ent_reg = er.async_get(self.hass)
        area_reg = ar.async_get(self.hass)
        archived = self._archived("device")
        shown = self.data.get("shown", {})
        speakers = {d["device_id"] for d in description.speaker_devices(inv)} if inv else set()
        in_duplicates = {
            m.get("device_id")
            for g in self.data.get("duplicates") or []
            if g["key"] not in self.data.get("dup_decisions", {})
            for m in g["members"]
        }
        groups: dict[str, dict] = {}
        for dev in device_entries(dev_reg):
            entry_id = device_entry_id(dev)
            entry = self.hass.config_entries.async_get_entry(entry_id) if entry_id else None
            entities = er.async_entries_for_device(ent_reg, dev.id, include_disabled_entities=True)
            states = [self.hass.states.get(e.entity_id) for e in entities if not e.disabled_by]
            silent = bool(entities) and all(
                s is None or s.state in ("unavailable", "unknown") or s.attributes.get("restored")
                for s in states
            )
            area = area_reg.async_get_area(dev.area_id) if dev.area_id else None
            domain = entry.domain if entry else "?"
            group = groups.setdefault(
                domain, {"integration": domain, "title": entry.title if entry else "", "devices": []}
            )
            inv_dev = (inv or {}).get("devices", {}).get(dev.id)
            group["devices"].append(
                {
                    "kind": kinds.device_kind(inv, inv_dev) if inv_dev else "other",
                    "area_id": dev.area_id,
                    "device_id": dev.id,
                    "config_entry_id": entry_id,
                    "name": dev.name_by_user or dev.name or dev.model or dev.id,
                    "original_name": dev.name or dev.model or dev.id,
                    "model": " ".join(x for x in (dev.manufacturer, dev.model) if x),
                    "area": area.name if area else None,
                    "entities": len(entities),
                    "entity_names": [
                        (
                            self.hass.states.get(e.entity_id).name
                            if self.hass.states.get(e.entity_id)
                            else e.entity_id
                        )
                        for e in entities
                        if not e.entity_category and not e.disabled_by
                    ][:4],
                    # the functions of the device: which are used, how they are called, what they are
                    "functions": (functions := [self._function(inv, e, inv_dev) for e in entities]),
                    "status": fn_status.DISABLED if dev.disabled_by else fn_status.device_status(functions),
                    "what": ((self.data.get("fn_ai") or {}).get(dev.id) or {}).get("what"),
                    "silent": silent and not dev.disabled_by and dev.id not in archived,
                    "archived": dev.id in archived,
                    # going through it: done (kept from the old device archive too), what is suggested
                    **(
                        unit_state := self._unit_state(
                            units.device_unit(dev.id), [e.entity_id for e in entities]
                        )
                    ),
                    "reviewed": unit_state["reviewed"] or dev.id in archived,
                    "suggestions": self._suggestions(self._unit_proposals([f"device:{dev.id}"]), functions),
                    # on the map unless hidden there; by default what the assistant uses
                    "on_map": shown.get(dev.id, any(f["exposed"] for f in functions) or dev.id in speakers),
                    "in_duplicates": dev.id in in_duplicates,
                    "disabled": dev.disabled_by is not None,
                    "deletable": bool(entry and entry.supports_remove_device),
                }
            )
        for group in groups.values():
            group["devices"].sort(key=lambda d: (not d["silent"], d["disabled"], d["name"].lower()))
            group["silent"] = sum(d["silent"] for d in group["devices"])
        return sorted(groups.values(), key=lambda g: (-g["silent"], g["integration"]))

    def _devices_with_ai(self, inv: dict, ai: dict) -> list[dict]:
        groups = self.devices_overview(inv)
        silent_ai = ai.get("silent") or {}
        for g in groups:
            for d in g["devices"]:
                d["ai"] = silent_ai.get(d["device_id"]) if d["silent"] else None
        return groups

    def _with_wrap_cache(self, func):
        """Run func with the switch_as_x lookup read once (it is needed for every function)."""
        if self._wrapped_cache is not None:
            return func()
        self._wrapped_cache = self._wrapped()
        try:
            return func()
        finally:
            self._wrapped_cache = None

    def exposure_overview(self) -> dict:
        return self._with_wrap_cache(self._exposure_overview)

    def _exposure_overview(self) -> dict:
        """Every entity and whether the voice assistant sees it, to go through and switch."""
        inv = self._inventory()
        ent_reg = er.async_get(self.hass)
        floors = {f["floor_id"]: f["name"] for f in inv["floors"].values()}
        merged_away = {o for m in self.data["merged"].values() for o in m["others"]}
        used = self.used_in()
        items = []
        for ent in inv["entities"].values():
            if ent["restored"] or (entry := ent_reg.async_get(ent["entity_id"])) is None:
                continue  # not provided any more: the orphans step deals with those
            dev = inv["devices"].get(ent["device_id"] or "")
            area = inv["areas"].get(duplicates.effective_area(inv, ent) or "")
            items.append(
                {
                    **self._function(inv, entry, dev),
                    "device_id": dev["device_id"] if dev else None,
                    "device": dev["name"] if dev else None,
                    "area_id": area["area_id"] if area else None,
                    "area": area["name"] if area else None,
                    "floor": floors.get(area["floor_id"]) if area else None,
                    # not your doing: diagnostic values and what an integration hides; shown on request
                    "quiet": bool(ent["entity_category"])
                    or entry.hidden_by is er.RegistryEntryHider.INTEGRATION,
                    "twin": ent["entity_id"] in merged_away,
                    "used_in": used.get(ent["entity_id"], 0),
                }
            )
        # disabled ones are not in the inventory; listed so what was switched off can be found and brought back
        dev_reg = dr.async_get(self.hass)
        for entry in ent_reg.entities.values():
            if entry.disabled_by is None or entry.platform == DOMAIN:
                continue
            dev = dev_reg.async_get(entry.device_id) if entry.device_id else None
            area = inv["areas"].get(entry.area_id or (dev.area_id if dev else None) or "")
            by_you = entry.disabled_by is er.RegistryEntryDisabler.USER or (
                entry.disabled_by is er.RegistryEntryDisabler.DEVICE
                and dev is not None
                and dev.disabled_by is dr.DeviceEntryDisabler.USER
            )
            items.append(
                {
                    **self._function(inv, entry, None),
                    "device_id": entry.device_id,
                    "device": (dev.name_by_user or dev.name) if dev else None,
                    "area_id": area["area_id"] if area else None,
                    "area": area["name"] if area else None,
                    "floor": floors.get(area["floor_id"]) if area else None,
                    "quiet": not by_you,  # switched off by the integration itself: shown on request
                    "twin": entry.entity_id in merged_away,
                }
            )
        items.sort(key=lambda x: ((x["area"] or "~").lower(), x["name"].lower()))
        return {"entities": items}

    def _entity_status(self, ent: er.RegistryEntry) -> str:
        return fn_status.entity_status(
            async_should_expose(self.hass, ASSISTANT, ent.entity_id),
            ent.hidden_by is not None,
            ent.disabled_by is not None,
        )

    def _device_out(self, device_id: str) -> bool:
        """Hidden or disabled as a whole: every function at least hidden."""
        dev = dr.async_get(self.hass).async_get(device_id)
        if dev is None or dev.disabled_by is not None:
            return True
        entries = er.async_entries_for_device(
            er.async_get(self.hass), device_id, include_disabled_entities=True
        )
        return bool(entries) and all(e.hidden_by is not None or e.disabled_by is not None for e in entries)

    def _function(self, inv: dict | None, ent: er.RegistryEntry, dev: dict | None) -> dict:
        state = self.hass.states.get(ent.entity_id)
        name = state.name if state else (ent.name or ent.original_name or ent.entity_id)
        inv_ent = (inv or {}).get("entities", {}).get(ent.entity_id) or {
            # disabled entities are not in the inventory; enough to tell what they are
            "entity_id": ent.entity_id,
            "domain": ent.domain,
            "title": name,
            "name": ent.name,
            "original_name": ent.original_name,
            "device_class": ent.device_class or ent.original_device_class,
            "kind_override": self.data["kind_override"].get(ent.entity_id),
        }
        category = ent.entity_category.value if ent.entity_category else None
        raw = (
            ((self.data.get("fn_ai") or {}).get(ent.device_id or "") or {})
            .get("functions", {})
            .get(ent.entity_id)
        )
        current = self._entity_status(ent)
        kind = kinds.entity_kind(inv_ent, dev["name"] if dev else None)
        own_kind = self.data["kind_override"].get(ent.entity_id)
        auto_kind = kinds.entity_kind({**inv_ent, "kind_override": None}, dev["name"] if dev else None)
        ai = None
        if raw:
            # each part holds only while undecided: status not touched since, kind not chosen by hand
            status_open = (
                raw.get("status") and raw.get("from", current) == current and raw["status"] != current
            )
            kind_open = raw.get("kind") and not own_kind and raw["kind"] != kind
            if status_open or kind_open:
                ai = {
                    "status": raw["status"] if status_open else None,
                    "kind": raw["kind"] if kind_open else None,
                    "reason": raw.get("reason", ""),
                }
        wrapped = self._wrapped_cache if self._wrapped_cache is not None else self._wrapped()
        return {
            "entity_id": ent.entity_id,
            "name": name,
            "own_name": ent.name,
            "aliases": alias_strings(ent.aliases),
            "domain": ent.domain,
            "device_class": ent.device_class or ent.original_device_class,
            "unit": (state.attributes.get("unit_of_measurement") if state else None)
            or ent.unit_of_measurement,
            "kind": kind,
            "kind_override": own_kind,
            "auto_kind": auto_kind,
            "role": fn_status.role(ent.domain, category),
            # HA shows this switch as something else (or this is what it shows instead of a switch)
            "wrapped_as": wrapped.get(ent.entity_id),
            "wraps": next((s for s, shown in wrapped.items() if shown == ent.entity_id), None),
            "technical": category is not None,
            "status": current,
            "exposed": async_should_expose(self.hass, ASSISTANT, ent.entity_id),
            "locked": self.is_locked(ent.entity_id),
            "hidden": ent.hidden_by is not None,
            "writes": (self._writes_cache or {}).get(ent.entity_id)
            if self._writes_cache is not None
            else None,
            "ai": ai,
        }

    # --- units: one device (or the device-less functions of an integration) to go through -----------

    def _wrapped(self) -> dict[str, str]:
        """Switches HA shows as something else (switch_as_x): switch entity → the entity shown instead."""
        ent_reg = er.async_get(self.hass)
        result = {}
        for entry in self.hass.config_entries.async_entries("switch_as_x"):
            source = entry.options.get("entity_id")
            try:
                source = er.async_validate_entity_id(ent_reg, source) if source else None
            except vol.Invalid:  # unknown registry id
                source = None
            shown = er.async_entries_for_config_entry(ent_reg, entry.entry_id)
            if source and shown:
                result[source] = shown[0].entity_id
        return result

    def _unit_proposals(self, pids: list[str]) -> list[dict]:
        """Open (or later) proposals of a unit, with the current status read fresh."""
        ent_reg = er.async_get(self.hass)
        found = []
        for pid in pids:
            prop = self.data["proposals"].get(pid)
            if prop is None:
                continue
            rows = []
            for r in prop["entities"]:
                entry = ent_reg.async_get(r["entity_id"])
                exposed = async_should_expose(self.hass, ASSISTANT, r["entity_id"])
                status = (
                    self._entity_status(entry) if entry else fn_status.entity_status(exposed, False, False)
                )
                aliases = alias_strings(entry.aliases) if entry else r["current"].get("aliases")
                rows.append({**r, "now": {"status": status, "exposed": exposed, "aliases": aliases}})
            kind, _, key = pid.partition(":")
            if kind == "device":
                dev = dr.async_get(self.hass).async_get(key)
                now = {"area_id": dev.area_id, "name": dev.name_by_user} if dev else prop["current"]
            else:
                ent = ent_reg.async_get(key)
                now = {"area_id": ent.area_id, "name": ent.name} if ent else prop["current"]
            found.append({**prop, "now": now, "entities": rows})
        return found

    def _suggestions(self, proposals: list[dict], functions: list[dict]) -> list[dict]:
        """Suggestions of a unit; what is locked is never suggested for the assistant."""
        return [
            s
            for s in units.suggestions(proposals, functions)
            if not (
                s["type"] == "status"
                and s["value"] == fn_status.ASSISTANT
                and self.is_locked(s.get("entity_id") or "")
            )
        ]

    def _unit_state(self, unit: str, entity_ids: list[str]) -> dict:
        done = (self.data.get("reviewed") or {}).get(unit)
        return {"unit": unit, "reviewed": bool(done) and units.still_done(done.get("fp"), entity_ids)}

    def standalone_units(self, inv: dict) -> list[dict]:
        """Functions without a device (scenes, scripts, helpers …), one unit per integration."""
        ent_reg = er.async_get(self.hass)
        groups: dict[str, list[er.RegistryEntry]] = {}
        for ent in inv["entities"].values():
            if (
                ent.get("device_id")
                or ent.get("restored")
                or ent["domain"] in rules.NEVER_DOMAINS
                or ent.get("platform") == DOMAIN
            ):
                continue
            entry = ent_reg.async_get(ent["entity_id"])
            if entry is not None:
                groups.setdefault(ent.get("platform") or "?", []).append(entry)
        result = []
        for platform, entries in sorted(groups.items()):
            functions = []
            for entry in sorted(entries, key=lambda e: e.entity_id):
                f = self._function(inv, entry, None)
                area = inv["areas"].get(entry.area_id or "")
                functions.append({**f, "area_id": entry.area_id, "area": area["name"] if area else None})
            unit = units.standalone_unit(platform)
            proposals = self._unit_proposals([f"entity:{f['entity_id']}" for f in functions])
            result.append(
                {
                    **self._unit_state(unit, [f["entity_id"] for f in functions]),
                    "integration": platform,
                    "functions": functions,
                    "suggestions": self._suggestions(proposals, functions),
                }
            )
        return result

    def _queue(self, devices: list[dict], standalone: list[dict], inv: dict) -> list[str]:
        """What is left to go through, in house order: floors top down, rooms, devices; then without room."""
        order: dict[str | None, int] = {}
        for i, floor in enumerate(description.floors_top_down(inv)):
            for j, area in enumerate(description.rooms_of(inv, floor["floor_id"])):
                order[area["area_id"]] = i * 1000 + j
        for j, area in enumerate(description.rooms_of(inv, None)):
            order.setdefault(area["area_id"], 900_000 + j)
        todo = [
            d
            for d in devices
            if not d["reviewed"]
            and d["status"] not in (fn_status.HIDDEN, fn_status.DISABLED)
            and d["functions"]
        ]
        todo.sort(key=lambda d: (order.get(d["area_id"], 999_999), (d["name"] or "").lower()))
        return [d["unit"] for d in todo] + [s["unit"] for s in standalone if not s["reviewed"]]

    def review_reset(self, unit: str) -> dict:
        """Back into the clean-up list, and what was turned down there is suggested again. Undoable."""
        info = self._unit_info(unit)
        store = self.data.setdefault("reviewed", {})
        records = []
        if unit in store:
            records.append({"type": "reviewed", "target": unit, "old": store[unit], "new": None})
            del store[unit]
        archive = self.data.setdefault("archive", {})
        if unit in archive:  # kept in the device archive of 0.15: that counted as done too
            records.append({"type": "archive", "target": unit, "old": archive[unit], "new": None})
            del archive[unit]
        fresh = rules.build_proposals(self._inventory())
        for pid in info["pids"]:
            decision = self.data["decisions"].get(pid)
            if decision and decision["status"] == STATUS_IGNORED:
                records.append({"type": "decision", "target": pid, "old": decision, "new": None})
                del self.data["decisions"][pid]
                if pid in fresh:
                    records.append(
                        {
                            "type": "proposal",
                            "target": pid,
                            "old": self.data["proposals"].get(pid),
                            "new": True,
                        }
                    )
                    self.data["proposals"][pid] = {**fresh[pid], "status": STATUS_OPEN}
        if records:
            self._push_undo(None, info["title"], records)
        self._changed()
        return {"reset": bool(records)}

    async def _apply_suggestions(self, chosen: list[dict], info: dict, records: list[dict]) -> None:
        dev_reg = dr.async_get(self.hass)
        ent_reg = er.async_get(self.hass)
        for s in chosen:
            target = s.get("entity_id")
            if s["type"] == "area":
                area_id = s["value"]
                if ar.async_get(self.hass).async_get_area(area_id) is None:
                    continue
                if target:
                    ent = ent_reg.async_get(target)
                    if ent and ent.area_id != area_id:
                        records.append(
                            {"type": "entity_area", "target": target, "old": ent.area_id, "new": area_id}
                        )
                        ent_reg.async_update_entity(target, area_id=area_id)
                elif (dev := dev_reg.async_get(info["device_id"])) and dev.area_id != area_id:
                    records.append(
                        {"type": "device_area", "target": dev.id, "old": dev.area_id, "new": area_id}
                    )
                    dev_reg.async_update_device(dev.id, area_id=area_id)
            elif s["type"] == "name":
                if target:
                    ent = ent_reg.async_get(target)
                    if ent and ent.name != s["value"]:
                        records.append(
                            {"type": "entity_name", "target": target, "old": ent.name, "new": s["value"]}
                        )
                        ent_reg.async_update_entity(target, name=s["value"])
                elif (dev := dev_reg.async_get(info["device_id"])) and dev.name_by_user != s["value"]:
                    records.append(
                        {"type": "device_name", "target": dev.id, "old": dev.name_by_user, "new": s["value"]}
                    )
                    dev_reg.async_update_device(dev.id, name_by_user=s["value"])
            elif s["type"] == "status":
                self._apply_status(target, s["value"], records)
            elif s["type"] == "aliases":
                ent = ent_reg.async_get(target)
                if ent is not None:
                    records.append(
                        {
                            "type": "entity_aliases",
                            "target": target,
                            "old": serialize_aliases(ent.aliases),
                            "new": s["value"],
                        }
                    )
                    ent_reg.async_update_entity(target, aliases=build_aliases(ent.aliases, s["value"]))
            elif s["type"] == "kind":
                old = self.data["kind_override"].get(target)
                records.append({"type": "kind_override", "target": target, "old": old, "new": s["value"]})
                self.data["kind_override"][target] = s["value"]
            elif s["type"] == "convert":
                await self._convert(target, s["value"], records)

    async def review(self, unit: str, apply_ids: list[str], done: bool) -> dict:
        """Apply the ticked suggestions of a unit and, if done, remember it as gone through. One undo step."""
        info = self._unit_info(unit)
        chosen = units.apply_order([s for s in info["suggestions"] if s["id"] in set(apply_ids)])
        records: list[dict] = []
        try:
            await self._apply_suggestions(chosen, info, records)
        except Exception:
            # what was written already must stay undoable as one step
            if records:
                self._push_undo(None, info["title"], records)
                self._changed()
            raise
        self._decided_by_hand(records)
        inv = self._inventory()
        for pid in info["pids"]:
            if pid not in self.data["proposals"]:
                continue
            if done:
                # gone through: what was not ticked was not wanted – it comes back only when something changes;
                # proposal and decision go into the undo step, so undo brings the proposal back as well
                decision = {
                    "status": STATUS_DONE if any(c.get("pid") == pid for c in chosen) else STATUS_IGNORED,
                    "fingerprint": rules.fingerprint(inv, pid),
                    "title": self.data["proposals"][pid]["title"],
                    "at": dt_util.utcnow().isoformat(),
                }
                records.append(
                    {
                        "type": "decision",
                        "target": pid,
                        "old": self.data["decisions"].get(pid),
                        "new": decision,
                    }
                )
                records.append(
                    {"type": "proposal", "target": pid, "old": self.data["proposals"][pid], "new": None}
                )
                self.data["decisions"][pid] = decision
                del self.data["proposals"][pid]
            else:
                self._refresh_unit(pid)
        if done:
            store = self.data.setdefault("reviewed", {})
            ids = info["entity_ids"]
            if info["device_id"]:
                ids = [
                    e.entity_id
                    for e in er.async_entries_for_device(
                        er.async_get(self.hass), info["device_id"], include_disabled_entities=True
                    )
                ]
            new = {"fp": units.fingerprint(ids), "at": dt_util.utcnow().isoformat()}
            records.append({"type": "reviewed", "target": unit, "old": store.get(unit), "new": new})
            store[unit] = new
        if records:
            self._push_undo(None, info["title"], records)
        self._changed()
        return {"changes": sum(1 for r in records if r["type"] not in BOOKKEEPING)}

    def _unit_info(self, unit: str) -> dict:
        return self._with_wrap_cache(lambda: self._unit_info_now(unit))

    def _unit_info_now(self, unit: str) -> dict:
        """Suggestions, proposals and entities of one unit, as the panel sees them."""
        inv = self._inventory()
        ent_reg = er.async_get(self.hass)
        kind, _, key = unit.partition(":")
        if kind == "device":
            dev = dr.async_get(self.hass).async_get(key)
            if dev is None:
                raise HomeAssistantError("Device no longer exists")
            entries = er.async_entries_for_device(ent_reg, key, include_disabled_entities=True)
            functions = [self._function(inv, e, inv["devices"].get(key)) for e in entries]
            pids = [f"device:{key}"]
            title = dev.name_by_user or dev.name or key
            device_id = key
        elif kind == "standalone":
            found = next((s for s in self.standalone_units(inv) if s["unit"] == unit), None)
            if found is None:
                raise HomeAssistantError("Nothing left there")
            functions = found["functions"]
            pids = [f"entity:{f['entity_id']}" for f in functions]
            title = key
            device_id = None
        else:
            raise HomeAssistantError(f"Unknown unit {unit}")
        return {
            "suggestions": self._suggestions(self._unit_proposals(pids), functions),
            "pids": pids,
            "entity_ids": [f["entity_id"] for f in functions],
            "title": title,
            "device_id": device_id,
        }

    async def _convert(self, entity_id: str, domain: str, records: list[dict]) -> str | None:
        """Let HA show a switch as a light (cover, fan …): a new entity in front, the switch behind it.

        HA's own "Show as" (switch_as_x) takes over name and exposure and hides the switch; automations keep
        working. Aliases and an own area of the switch are carried over here. Undo removes it again.
        """
        ent_reg = er.async_get(self.hass)
        ent = ent_reg.async_get(entity_id)
        if ent is None or ent.domain != "switch" or domain not in units.KIND_DOMAIN.values():
            raise HomeAssistantError("Only a switch can be shown as something else")
        if entity_id in self._wrapped():
            return self._wrapped()[entity_id]
        exposed_before = async_should_expose(self.hass, ASSISTANT, entity_id)
        flow = await self.hass.config_entries.flow.async_init(
            "switch_as_x", context={"source": config_entries.SOURCE_USER}
        )
        result = await self.hass.config_entries.flow.async_configure(
            flow["flow_id"], {"entity_id": entity_id, "target_domain": domain}
        )
        entry = result.get("result")
        if entry is None:
            raise HomeAssistantError(
                f"HA did not create the {domain}: {result.get('reason') or result.get('errors')}"
            )
        shown = None
        for _ in range(50):  # the new entity appears once the entry is set up
            if found := er.async_entries_for_config_entry(ent_reg, entry.entry_id):
                shown = found[0].entity_id
                break
            await asyncio.sleep(0.1)
        records.append(
            {
                "type": "entity_converted",
                "target": entry.entry_id,
                "old": entity_id,
                "new": shown,
                "exposed": exposed_before,  # the switch, before HA moved its exposure to the new entity
            }
        )
        if shown:
            new = ent_reg.async_get(shown)
            ent_reg.async_update_entity(
                shown,
                aliases=build_aliases(new.aliases, alias_strings(ent.aliases)),
                area_id=ent.area_id or new.area_id,
            )
        return shown

    async def _undo_convert(self, entry_id: str, switch: str | None, exposed: bool | None) -> None:
        """HA's own removal unhides the switch and hands it the light's exposure; then the one it had before."""
        if self.hass.config_entries.async_get_entry(entry_id) is not None:
            await self.hass.config_entries.async_remove(entry_id)
        if switch and exposed is not None:
            async_expose_entity(self.hass, ASSISTANT, switch, bool(exposed))
        self._changed()

    async def convert(self, entity_id: str, domain: str) -> dict:
        records: list[dict] = []
        shown = await self._convert(entity_id, domain, records)
        if records:
            self._push_undo(None, entity_id, records)
            self._changed()
        return {"entity_id": shown}

    def _apply_status(self, entity_id: str, wanted: str, records: list[dict]) -> None:
        """Put one entity on a status of the ladder; what changes goes into `records`."""
        if wanted not in fn_status.STATUSES:
            raise HomeAssistantError(f"Unknown status {wanted}")
        if wanted == fn_status.ASSISTANT and self.is_locked(entity_id):
            return  # never by voice, whoever asks
        ent_reg = er.async_get(self.hass)
        ent = ent_reg.async_get(entity_id)
        exposed = async_should_expose(self.hass, ASSISTANT, entity_id)
        if exposed != (wanted == fn_status.ASSISTANT):
            records.append(
                {"type": "entity_exposed", "target": entity_id, "old": exposed, "new": not exposed}
            )
            async_expose_entity(self.hass, ASSISTANT, entity_id, not exposed)
        if ent is None:
            return  # without a registry entry only the assistant part exists
        if wanted in (fn_status.ASSISTANT, fn_status.HA) and ent.hidden_by is not None:
            records.append(
                {"type": "entity_hidden", "target": entity_id, "old": ent.hidden_by.value, "new": None}
            )
            ent_reg.async_update_entity(entity_id, hidden_by=None)
        elif wanted == fn_status.HIDDEN and ent.hidden_by is None:
            records.append({"type": "entity_hidden", "target": entity_id, "old": None, "new": "user"})
            ent_reg.async_update_entity(entity_id, hidden_by=er.RegistryEntryHider.USER)
        if wanted == fn_status.DISABLED and ent.disabled_by is None:
            records.append({"type": "entity_disabled", "target": entity_id, "old": None, "new": "user"})
            ent_reg.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.USER)
        elif (
            wanted != fn_status.DISABLED
            and ent.disabled_by is not None
            # off because the device or the integration entry is off: that is switched there
            and ent.disabled_by
            not in (er.RegistryEntryDisabler.DEVICE, er.RegistryEntryDisabler.CONFIG_ENTRY)
        ):
            records.append(
                {"type": "entity_disabled", "target": entity_id, "old": ent.disabled_by.value, "new": None}
            )
            ent_reg.async_update_entity(entity_id, disabled_by=None)

    def _decided_by_hand(self, records: list[dict]) -> None:
        """A status set by hand is a decision: proposals stop suggesting otherwise for these entities.

        The entity rows take over what is now true; a proposal left with nothing to change is done.
        """
        touched = {r["target"] for r in records if r["type"].startswith("entity_")}
        if not touched:
            return
        inv = self._inventory()
        for pid, prop in list(self.data["proposals"].items()):
            rows = [r for r in prop["entities"] if r["entity_id"] in touched]
            if not rows:
                continue
            for row in rows:
                exposed = async_should_expose(self.hass, ASSISTANT, row["entity_id"])
                row["current"]["exposed"] = row["proposed"]["exposed"] = exposed
            still = (
                any(rules.entity_changed(r) for r in prop["entities"])
                or prop["proposed"]["area_id"] != prop["current"]["area_id"]
                or prop["proposed"]["name"] != prop["current"]["name"]
            )
            if not still:
                self.data["decisions"][pid] = {
                    "status": STATUS_DONE,
                    "fingerprint": rules.fingerprint(inv, pid),
                    "title": prop["title"],
                    "at": dt_util.utcnow().isoformat(),
                }
                del self.data["proposals"][pid]

    def set_status(self, entity_ids: list[str], wanted: str) -> dict:
        """Several functions on one status, in one undo step."""
        if wanted == fn_status.ASSISTANT and len(entity_ids) == 1 and self.is_locked(entity_ids[0]):
            raise HomeAssistantError("This is locked: never by voice")
        records: list[dict] = []
        for entity_id in entity_ids:
            if (
                self.hass.states.get(entity_id) is None
                and er.async_get(self.hass).async_get(entity_id) is None
            ):
                continue
            self._apply_status(entity_id, wanted, records)
        self._decided_by_hand(records)
        if records:
            title = entity_ids[0] if len(entity_ids) == 1 else f"{len(entity_ids)} Funktionen"
            self._push_undo(None, title, records)
            self._changed()
        return {"changes": len(records)}

    def _device_status_records(self, device_id: str, wanted: str, records: list[dict]) -> None:
        if wanted not in fn_status.STATUSES:
            raise HomeAssistantError(f"Unknown status {wanted}")
        dev_reg = dr.async_get(self.hass)
        dev = dev_reg.async_get(device_id)
        if dev is None:
            raise HomeAssistantError("Device no longer exists")
        if wanted == fn_status.DISABLED:
            if dev.disabled_by is None:
                records.append({"type": "device_disabled", "target": device_id, "old": None, "new": "user"})
                dev_reg.async_update_device(device_id, disabled_by=dr.DeviceEntryDisabler.USER)
            return
        if dev.disabled_by is not None:
            records.append(
                {"type": "device_disabled", "target": device_id, "old": dev.disabled_by.value, "new": None}
            )
            dev_reg.async_update_device(device_id, disabled_by=None)
        entries = er.async_entries_for_device(
            er.async_get(self.hass), device_id, include_disabled_entities=True
        )
        functions = [
            {
                "entity_id": e.entity_id,
                "technical": e.entity_category is not None,
                "status": self._entity_status(e),
            }
            for e in entries
        ]
        for entity_id, target in fn_status.targets_for_device(functions, wanted).items():
            self._apply_status(entity_id, target, records)

    def set_device_status(self, device_id: str, wanted: str) -> dict:
        """All functions of a device up to this status (the device status is a ceiling). Undoable."""
        records: list[dict] = []
        self._device_status_records(device_id, wanted, records)
        self._decided_by_hand(records)
        dev = dr.async_get(self.hass).async_get(device_id)
        if records:
            self._push_undo(None, dev.name_by_user or dev.name or device_id, records)
            if fn_status.RANK[wanted] >= fn_status.RANK[fn_status.HIDDEN]:
                self.data["proposals"].pop(f"device:{device_id}", None)
            else:
                self._refresh_unit(f"device:{device_id}")
            self._changed()
        return {"changes": len(records)}

    # --- what functions cost and who uses them -----------------------------

    def writes_stale(self) -> bool:
        return self._writes_cache is None or time.monotonic() - self._writes_at > WRITES_MAX_AGE

    def refresh_writes_soon(self) -> None:
        """Read the write counts in the background when they are old; the next look at the page shows them."""
        if self.writes_stale() and not self._writes_loading:
            self._writes_loading = True
            self.entry.async_create_background_task(self.hass, self.load_writes(), "hauskarte_writes")

    async def load_writes(self) -> dict[str, int]:
        """State rows per entity in the last 24 h – what an entity costs the database. Kept for an hour."""
        try:
            if not self.writes_stale():
                return self._writes_cache or {}
            if "recorder" not in self.hass.config.components:
                return {}
            try:
                from homeassistant.components.recorder.db_schema import States, StatesMeta
                from homeassistant.components.recorder.util import session_scope
                from sqlalchemy import func, select

                try:
                    from homeassistant.helpers.recorder import get_instance
                except ImportError:  # before 2025
                    from homeassistant.components.recorder import get_instance
            except ImportError:
                return {}
            since = time.time() - 86400

            def count() -> dict[str, int]:
                with session_scope(hass=self.hass, read_only=True) as session:
                    rows = session.execute(
                        select(StatesMeta.entity_id, func.count(States.state_id))
                        .join(States, States.metadata_id == StatesMeta.metadata_id)
                        .where(States.last_updated_ts > since)
                        .group_by(StatesMeta.entity_id)
                    )
                    return {entity_id: int(n) for entity_id, n in rows}

            try:
                result = await get_instance(self.hass).async_add_executor_job(count)
            except Exception:
                _LOGGER.warning("Hauskarte: write counts not readable from the recorder", exc_info=True)
                return {}
            self._writes_cache = result
            self._writes_at = time.monotonic()
            return result
        finally:
            self._writes_loading = False

    def used_in(self) -> dict[str, int]:
        """How many automations and scripts name each entity (only the ones that do)."""
        counts: dict[str, int] = {}
        for domain in ("automation", "script"):
            if domain not in self.hass.config.components:
                continue
            try:
                module = __import__(f"homeassistant.components.{domain}", fromlist=["entities_in_" + domain])
                func = getattr(module, "entities_in_" + domain)
            except (ImportError, AttributeError):
                continue
            for state in self.hass.states.async_all(domain):
                try:
                    for entity_id in func(self.hass, state.entity_id):
                        counts[entity_id] = counts.get(entity_id, 0) + 1
                except (KeyError, AttributeError):
                    continue
        return counts

    # --- AI: what is this device, and which status for its functions --------

    def _function_payload(self, device_id: str, writes: dict[str, int], used: dict[str, int]) -> dict | None:
        dev = dr.async_get(self.hass).async_get(device_id)
        if dev is None:
            return None
        entry = self.hass.config_entries.async_get_entry(device_entry_id(dev) or "")
        area = ar.async_get(self.hass).async_get_area(dev.area_id) if dev.area_id else None
        entries = er.async_entries_for_device(
            er.async_get(self.hass), device_id, include_disabled_entities=True
        )
        functions = []
        for ent in entries[:25]:
            f = self._function(None, ent, None)
            functions.append(
                {
                    "entity_id": ent.entity_id,
                    "name": f["name"],
                    "domain": ent.domain,
                    "device_class": f["device_class"],
                    "unit": f["unit"],
                    "technical": f["technical"],
                    "status": f["status"],
                    "writes_per_day": writes.get(ent.entity_id),
                    "used_in": used.get(ent.entity_id, 0),
                }
            )
        if not functions:
            return None
        return {
            "device_id": device_id,
            "name": dev.name_by_user or dev.name,
            "manufacturer": dev.manufacturer,
            "model": dev.model,
            "integration": entry.domain if entry else None,
            "room": area.name if area else None,
            "functions": functions,
        }

    def start_functions_review(self, device_ids: list[str]) -> bool:
        if not model.configured(self.options):
            raise HomeAssistantError("No language model configured")
        if self._scan_task and not self._scan_task.done():
            return False
        device_ids = [d for d in dict.fromkeys(device_ids) if dr.async_get(self.hass).async_get(d)]
        if not device_ids:
            return False
        batches = [device_ids[i : i + FUNCTIONS_BATCH] for i in range(0, len(device_ids), FUNCTIONS_BATCH)]
        self.progress = {
            "running": True,
            "phase": "ai",
            "task": "functions",
            "done": 0,
            "total": len(batches),
            "error": None,
        }
        self._scan_task = self.entry.async_create_background_task(
            self.hass, self._functions_review(batches), "hauskarte_functions_review"
        )
        return True

    async def _functions_review(self, batches: list[list[str]]) -> None:
        """One small question per few devices, one after the other: the model is shared with the voice assistant."""
        language = self.hass.config.language
        store = self.data.setdefault("fn_ai", {})
        try:
            writes = await self.load_writes()
            used = self.used_in()
            for batch in batches:
                devices = self._with_wrap_cache(
                    lambda b=batch: [p for d in b if (p := self._function_payload(d, writes, used))]
                )
                if devices:
                    try:
                        answer = await model.ask_json(
                            self.hass,
                            self.options,
                            review.system(language),
                            review.functions_task(devices, language),
                        )
                    except model.LLMError as err:
                        _LOGGER.warning("Hauskarte AI functions review failed: %s", err)
                        self.progress["error"] = str(err)
                    else:
                        at = dt_util.utcnow().isoformat()
                        for device_id, found in review.parse_functions(answer, devices).items():
                            store[device_id] = {**found, "at": at}
                self.progress["done"] += 1
                self._changed()
        finally:
            self.progress["running"] = False
            self.progress["phase"] = None
            self._save()

    def update_entity(self, entity_id: str, changes: dict) -> dict:
        """One function (entity): status, own name, kind, aliases – in one undo step."""
        ent_reg = er.async_get(self.hass)
        ent = ent_reg.async_get(entity_id)
        if ent is None:
            raise HomeAssistantError("Only entities with a registry entry can be changed here")
        records: list[dict] = []
        if "status" in changes:
            self._apply_status(entity_id, changes["status"], records)
            self._decided_by_hand(records)
        if "area" in changes:
            area_id = changes["area"] or None
            if area_id and ar.async_get(self.hass).async_get_area(area_id) is None:
                raise HomeAssistantError(f"Unknown area {area_id}")
            if area_id != ent.area_id:
                records.append(
                    {"type": "entity_area", "target": entity_id, "old": ent.area_id, "new": area_id}
                )
                ent_reg.async_update_entity(entity_id, area_id=area_id)
        if "name" in changes:
            name = (changes["name"] or "").strip()[:100] or None
            if name != ent.name:
                records.append({"type": "entity_name", "target": entity_id, "old": ent.name, "new": name})
                ent_reg.async_update_entity(entity_id, name=name)
        if isinstance(changes.get("aliases"), list):
            clean: list[str] = []
            for alias in changes["aliases"]:
                if isinstance(alias, str) and (alias := alias.strip()[:60]) and alias not in clean:
                    clean.append(alias)
            if clean != alias_strings(ent.aliases):
                records.append(
                    {
                        "type": "entity_aliases",
                        "target": entity_id,
                        "old": serialize_aliases(ent.aliases),
                        "new": clean,
                    }
                )
                ent_reg.async_update_entity(entity_id, aliases=build_aliases(ent.aliases, clean))
        if "kind" in changes:
            kind = changes["kind"] or None
            old_kind = self.data["kind_override"].get(entity_id)
            if kind != old_kind:
                records.append({"type": "kind_override", "target": entity_id, "old": old_kind, "new": kind})
                if kind:
                    self.data["kind_override"][entity_id] = kind
                else:
                    self.data["kind_override"].pop(entity_id, None)
        if records:
            self._push_undo(None, changes.get("name") or ent.name or ent.original_name or entity_id, records)
            self._changed()
        ent = ent_reg.async_get(entity_id)
        return {"changes": len(records), "aliases": alias_strings(ent.aliases)}

    def set_entity_aliases(self, entity_id: str, aliases: list[str]) -> list[str]:
        return self.update_entity(entity_id, {"aliases": aliases})["aliases"]

    # --- archive: decided to keep (or removed, restorable), no longer shown in the clean-up lists ----

    def _entity_snapshot(self, ent: er.RegistryEntry) -> dict:
        """Everything needed to put a removed registry entry back exactly as it was."""
        return {
            "entity_id": ent.entity_id,
            "domain": ent.domain,
            "platform": ent.platform,
            "unique_id": ent.unique_id,
            "config_entry_id": ent.config_entry_id,
            "device_id": ent.device_id,
            "area_id": ent.area_id,
            "name": ent.name,
            "original_name": ent.original_name,
            "aliases": alias_strings(ent.aliases),
            "hidden_by": ent.hidden_by.value if ent.hidden_by else None,
            "disabled_by": ent.disabled_by.value if ent.disabled_by else None,
            "entity_category": ent.entity_category.value if ent.entity_category else None,
            "original_device_class": ent.original_device_class,
            "unit_of_measurement": ent.unit_of_measurement,
            "exposed": async_should_expose(self.hass, ASSISTANT, ent.entity_id),
        }

    def _restore_entity(self, snap: dict) -> bool:
        """Create the registry entry again; the integration finds it by its unique id when it is back."""
        ent_reg = er.async_get(self.hass)
        if ent_reg.async_get(snap["entity_id"]) or ent_reg.async_get_entity_id(
            snap["domain"], snap["platform"], snap["unique_id"]
        ):
            return False  # there again (came back by itself, or the id is taken)
        config_entry = self.hass.config_entries.async_get_entry(snap.get("config_entry_id") or "")
        device_ok = snap.get("device_id") and dr.async_get(self.hass).async_get(snap["device_id"])
        extra: dict[str, Any] = {}
        if config_entry is not None:
            extra["config_entry"] = config_entry
        if snap.get("entity_category"):
            extra["entity_category"] = EntityCategory(snap["entity_category"])
        new = ent_reg.async_get_or_create(
            snap["domain"],
            snap["platform"],
            snap["unique_id"],
            suggested_object_id=snap["entity_id"].split(".", 1)[1],
            device_id=snap["device_id"] if device_ok else None,
            original_name=snap.get("original_name"),
            original_device_class=snap.get("original_device_class"),
            unit_of_measurement=snap.get("unit_of_measurement"),
            **extra,
        )
        entity_id = new.entity_id
        if entity_id != snap["entity_id"]:
            ent_reg.async_update_entity(entity_id, new_entity_id=snap["entity_id"])
            entity_id = snap["entity_id"]
        area_ok = snap.get("area_id") and ar.async_get(self.hass).async_get_area(snap["area_id"])
        ent_reg.async_update_entity(
            entity_id,
            name=snap.get("name"),
            area_id=snap["area_id"] if area_ok else None,
            aliases=build_aliases(ent_reg.async_get(entity_id).aliases, snap.get("aliases") or []),
            hidden_by=er.RegistryEntryHider(snap["hidden_by"]) if snap.get("hidden_by") else None,
            disabled_by=er.RegistryEntryDisabler(snap["disabled_by"]) if snap.get("disabled_by") else None,
        )
        async_expose_entity(self.hass, ASSISTANT, entity_id, bool(snap.get("exposed")))
        return True

    def archive(self, items: list[dict]) -> dict:
        """Keep these orphaned entities / silent devices as they are, but stop showing them. One undo step."""
        inv = self._inventory()
        dev_reg = dr.async_get(self.hass)
        store = self.data.setdefault("archive", {})
        records = []
        at = dt_util.utcnow().isoformat()
        for item in items:
            kind, target = item.get("kind"), item.get("id")
            key = f"{kind}:{target}"
            if kind == "entity" and target in inv["entities"]:
                ent = inv["entities"][target]
                title, integration = ent.get("title") or target, ent.get("platform")
            elif kind == "device" and (dev := dev_reg.async_get(target)) is not None:
                title = dev.name_by_user or dev.name or target
                entry = self.hass.config_entries.async_get_entry(device_entry_id(dev) or "")
                integration = entry.domain if entry else None
            else:
                continue
            new = {
                "key": key,
                "kind": kind,
                "id": target,
                "title": title,
                "integration": integration,
                "how": "kept",
                "at": at,
            }
            records.append({"type": "archive", "target": key, "old": store.get(key), "new": new})
            store[key] = new
        if records:
            self._push_undo(None, f"{len(records)} ins Archiv", records)
            self._changed()
        return {"archived": len(records)}

    def unarchive(self, key: str) -> dict:
        """Back into the clean-up list; a removed entity is created again first."""
        store = self.data.setdefault("archive", {})
        item = store.get(key)
        if item is None:
            raise HomeAssistantError("Not in the archive")
        restored = False
        if item["how"] == "removed" and item.get("snapshot"):
            restored = self._restore_entity(item["snapshot"])
        del store[key]
        self._push_undo(None, item["title"], [{"type": "archive", "target": key, "old": item, "new": None}])
        self._changed()
        return {"restored": restored}

    def _archived(self, kind: str) -> set[str]:
        return {i["id"] for i in (self.data.get("archive") or {}).values() if i["kind"] == kind}

    def remove_orphans(self, entity_ids: list[str]) -> dict:
        """Remove the chosen registry entries, but only those still not provided by anyone."""
        ent_reg = er.async_get(self.hass)
        records = []
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            if ent_reg.async_get(entity_id) is None or not (state and state.attributes.get("restored")):
                continue
            snap = self._entity_snapshot(ent_reg.async_get(entity_id))
            records.append({"type": "entity_removed", "target": entity_id, "old": snap, "new": None})
            ent_reg.async_remove(entity_id)
            key = f"entity:{entity_id}"
            item = {
                "key": key,
                "kind": "entity",
                "id": entity_id,
                "title": state.name if state else entity_id,
                "integration": snap["platform"],
                "how": "removed",
                "at": dt_util.utcnow().isoformat(),
                "snapshot": snap,
            }
            archive = self.data.setdefault("archive", {})
            records.append({"type": "archive", "target": key, "old": archive.get(key), "new": item})
            archive[key] = item
        removed = sum(1 for r in records if r["type"] == "entity_removed")
        self._push_undo(None, f"{removed} verwaiste Entitäten", records)
        self._changed()
        return {"removed": removed}

    def description_text(self) -> str:
        return description.build_description(
            self._inventory(),
            self.data["layout"],
            self.data["notes"],
            self.hass.config.language,
            self.groups(),
        )

    def scene_names(self) -> list[dict]:
        """The scenes the assistant may use, with every name they listen to; for templates of the user."""
        return [
            {"name": m["name"], "aliases": m["aliases"], "place": p["name"], "entity_ids": m["entity_ids"]}
            for p in speech.mood_places(self._inventory(), self.groups(), exposed_only=True)
            for m in p["moods"]
        ]

    # --- speech: moods and the name check ----------------------------------------

    def _speech(self, inv: dict, groups: list[dict]) -> tuple[list, dict]:
        if self._speech_cache is None:
            self._speech_cache = (
                speech.mood_places(inv, groups),
                speech.name_check(inv, set(self.data.get("name_ok") or {})),
            )
        return self._speech_cache

    def update_mood(self, entity_ids: list[str], aliases: list[str] | None, exposed: bool | None) -> dict:
        """One mood (the scenes of one room or room group): aliases and assistant, in one undo step."""
        ent_reg = er.async_get(self.hass)
        records: list[dict] = []
        title = None
        for entity_id in entity_ids:
            ent = ent_reg.async_get(entity_id)
            if ent is None or ent.domain != "scene":
                raise HomeAssistantError(f"Not a scene: {entity_id}")
            title = title or ent.name or ent.original_name or entity_id
            if exposed is not None:
                self._apply_status(entity_id, fn_status.ASSISTANT if exposed else fn_status.HA, records)
            if aliases is not None:
                clean: list[str] = []
                for alias in aliases:
                    if isinstance(alias, str) and (alias := alias.strip()[:60]) and alias not in clean:
                        clean.append(alias)
                if clean != alias_strings(ent.aliases):
                    records.append(
                        {
                            "type": "entity_aliases",
                            "target": entity_id,
                            "old": serialize_aliases(ent.aliases),
                            "new": clean,
                        }
                    )
                    ent_reg.async_update_entity(entity_id, aliases=build_aliases(ent.aliases, clean))
        if records:
            self._decided_by_hand(records)
            self._push_undo(None, title or "Stimmung", records)
            self._changed()
        return {"changes": len(records)}

    def name_fix(self, key: str, action: str, value: str | None = None, side: str | None = None) -> dict:
        """Act on one finding of the name check: correct it, add an alias, rename, or leave it as it is."""
        found = speech.name_check(self._inventory(), set(self.data.get("name_ok") or {}))
        finding = next((f for group in found.values() for f in group if f["key"] == key), None)
        if finding is None:
            raise HomeAssistantError("This finding is no longer there")
        if action == "ok":
            ok = self.data.setdefault("name_ok", {})
            self._push_undo(
                None, "Name passt", [{"type": "name_ok", "target": key, "old": None, "new": True}]
            )
            ok[key] = True
            self._changed()
            return {"changes": 1}
        if action == "alias":
            alias = (value or finding.get("suggest") or "").strip()
            if not alias or "entity_id" not in finding:
                raise HomeAssistantError("No alias given")
            return self.update_entity(finding["entity_id"], {"aliases": [alias]})
        if action == "fix":
            target, new = finding, finding.get("new")
        elif action == "rename" and side in ("a", "b"):
            target, new = finding[side], (value or "").strip()
        else:
            raise HomeAssistantError(f"Unknown action {action}")
        if not new or not target.get("kind"):
            raise HomeAssistantError("No new name")
        self._rename_spoken(target, new)
        return {"changes": 1}

    def _rename_spoken(self, item: dict, new: str) -> None:
        """Give a room, floor or entity (or one of its aliases) the corrected name, undoable."""
        old_name = item["name"]
        if item["kind"] in ("area", "floor"):
            if not item["alias"]:
                if item["kind"] == "area":
                    self.update_area(item["id"], new, None, False)
                else:
                    self.update_floor(item["id"], new, None, False)
                return
            reg = ar.async_get(self.hass) if item["kind"] == "area" else fr.async_get(self.hass)
            entry = (
                reg.async_get_area(item["id"]) if item["kind"] == "area" else reg.async_get_floor(item["id"])
            )
            if entry is None:
                raise HomeAssistantError("Unknown room or floor")
            aliases = sorted(entry.aliases)
            wanted = {new if a == old_name else a for a in aliases}
            reg.async_update(item["id"], aliases=wanted)
            rec = {
                "type": f"{item['kind']}_aliases",
                "target": item["id"],
                "old": aliases,
                "new": sorted(wanted),
            }
            self._push_undo(None, entry.name, [rec])
            self._changed()
            return
        ent_reg = er.async_get(self.hass)
        ent = ent_reg.async_get(item["id"])
        if ent is None:
            raise HomeAssistantError("Only entities with a registry entry can be renamed here")
        if item["alias"]:
            aliases = [new if a == old_name else a for a in alias_strings(ent.aliases)]
            self.update_entity(item["id"], {"aliases": aliases})
            return
        # the wrong word may come from the device name: correct it there, all its functions follow
        dev = dr.async_get(self.hass).async_get(ent.device_id) if ent.device_id else None
        dev_name = (dev.name_by_user or dev.name) if dev else None
        if ent.name is None and dev_name and old_name.startswith(dev_name) and not new.startswith(dev_name):
            new_dev = new[: len(new) - (len(old_name) - len(dev_name))].strip()
            if new_dev and new.endswith(old_name[len(dev_name) :]):
                self.set_device_name(dev.id, new_dev)
                return
        self.update_entity(item["id"], {"name": new})

    # --- reading --------------------------------------------------------

    def _for_panel(self, prop: dict, inv: dict) -> dict:
        """A proposal plus what the panel shows besides: kinds and the map box."""
        prop = self._with_map_choice(prop)
        key = description.map_id(prop)
        if prop["kind"] == "device" and key in inv["devices"]:
            dev = inv["devices"][key]
            prop["what"] = kinds.device_kind(inv, dev)
            dev_name = dev.get("name")
        else:
            dev_name = None
            ent = inv["entities"].get(key)
            prop["what"] = kinds.entity_kind(ent) if ent else "other"
        ent_reg = er.async_get(self.hass)
        rows = []
        for r in prop["entities"]:
            entry = ent_reg.async_get(r["entity_id"])
            # read fresh: proposals stored before 0.14 do not know the status yet
            current = {
                **r["current"],
                "status": self._entity_status(entry)
                if entry
                else fn_status.entity_status(r["current"]["exposed"], False, False),
            }
            row = {**r, "current": current}
            if r["entity_id"] in inv["entities"]:
                row["what"] = kinds.entity_kind(inv["entities"][r["entity_id"]], dev_name)
            rows.append(row)
        prop["entities"] = rows
        return prop

    def _with_map_choice(self, prop: dict) -> dict:
        """Whether the card's "show on map" box starts ticked."""
        shown = self.data["shown"].get(description.map_id(prop))
        if shown is None:
            shown = "speaker" in prop["flags"] or any(
                r["proposed"]["exposed"] and not r["proposed"]["remove"] for r in prop["entities"]
            )
        return {**prop, "on_map": shown}

    def snapshot(self) -> dict:
        """Everything the panel shows."""
        return self._with_wrap_cache(self._snapshot)

    def _snapshot(self) -> dict:
        inv = self._inventory()
        floors = inv["floors"]
        areas = sorted(
            (
                {
                    "area_id": a["area_id"],
                    "name": a["name"],
                    "floor": floors[a["floor_id"]]["name"] if a.get("floor_id") in floors else None,
                    "level": floors[a["floor_id"]]["level"] if a.get("floor_id") in floors else None,
                }
                for a in inv["areas"].values()
            ),
            key=lambda a: (a["level"] is None, a["level"] or 0, a["floor"] or "", a["name"]),
        )
        open_ids = self._open_ids()
        ai = self.data.get("ai") or {}
        groups = self.groups()
        sensor = er.async_get(self.hass).async_get_entity_id("sensor", DOMAIN, SENSOR_UNIQUE_ID)
        return {
            "version": VERSION,
            "map": description.build_map(
                inv,
                self.data["layout"],
                self.data["notes"],
                open_ids,
                self.data["plans"],
                self.data["pins"],
                self.data["shown"],
                self.data["merged"],
                self.data.get("icons", {}),
                groups,
            ),
            "description": description.build_description(
                inv, self.data["layout"], self.data["notes"], self.hass.config.language, groups
            ),
            "sensor": sensor,
            **dict(zip(("moods", "names"), self._speech(inv, groups), strict=True)),
            "orphans": [
                {**g, "ai": (ai.get("orphans") or {}).get(g["integration"])}
                for g in rules.orphans(inv, skip=self._archived("entity"))
            ],
            "archive": [
                {k: v for k, v in item.items() if k != "snapshot"}
                for item in sorted(
                    (self.data.get("archive") or {}).values(), key=lambda i: i["at"], reverse=True
                )
            ],
            "devices": (devices := self._devices_with_ai(inv, ai)),
            "standalone": (standalone := self.standalone_units(inv)),
            "queue": self._queue([d for g in devices for d in g["devices"]], standalone, inv),
            "duplicates": [
                {**g, "ai": (ai.get("duplicates") or {}).get(g["key"])}
                for g in self.data["duplicates"]
                if g["key"] not in self.data["dup_decisions"]
            ],
            "ai": self._ai_view(inv),
            "groups": groups,
            "merged": [
                {
                    "key": k,
                    "title": m["title"],
                    "primary": m["primary"],
                    "members": m["members"],
                    "at": m["at"],
                }
                for k, m in self.data["merged"].items()
            ],
            "history_checked": self.data.get("history_checked", False),
            "progress": self.progress,
            "last_scan": self.data["last_scan"],
            "llm": model.configured(self.options),
            "areas": areas,
            "proposals": sorted(
                (self._for_panel(p, inv) for p in self.data["proposals"].values()),
                key=lambda p: (
                    p["status"] != STATUS_OPEN,
                    "speaker" not in p["flags"],
                    not p["safe"],
                    p["title"].lower(),
                ),
            ),
            "history": [
                {"batch": b["batch"], "title": b["title"], "at": b["at"], "changes": len(b["records"])}
                for b in reversed(self.data["undo"][-30:])
            ],
        }
