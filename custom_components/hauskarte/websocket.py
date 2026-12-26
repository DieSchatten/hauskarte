"""Websocket commands for the panel."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .manager import HauskarteManager
from .status import STATUSES
from .voice_manager import LOG_DAYS

_STATUS = vol.In(list(STATUSES))


def _manager(hass: HomeAssistant) -> HauskarteManager | None:
    return hass.data.get(DOMAIN)


@callback
def async_register(hass: HomeAssistant) -> None:
    for command in (
        ws_state,
        ws_scan,
        ws_apply_safe,
        ws_undo,
        ws_position,
        ws_note,
        ws_floor_plan,
        ws_floor_image,
        ws_remove_floor_image,
        ws_detect_plan,
        ws_discard_detected,
        ws_place_rooms,
        ws_create_floor,
        ws_place_item,
        ws_item_visible,
        ws_remove_orphans,
        ws_device_status,
        ws_review,
        ws_review_reset,
        ws_convert,
        ws_archive,
        ws_unarchive,
        ws_ai_functions,
        ws_device_name,
        ws_exposure,
        ws_entity_aliases,
        ws_entity_update,
        ws_mood_update,
        ws_name_fix,
        ws_set_status,
        ws_merge,
        ws_unmerge,
        ws_not_duplicate,
        ws_floor_update,
        ws_area_update,
        ws_area_create,
        ws_device_area,
        ws_ai_review,
        ws_apply_floor_plan,
        ws_item_icon,
        ws_area_references,
        ws_merge_areas,
        ws_group_create,
        ws_group_update,
        ws_group_delete,
        ws_group_convert_preview,
        ws_group_convert,
        ws_voice,
        ws_scene_get,
        ws_scene_save,
        ws_scene_delete,
        ws_command_draft,
        ws_command_test,
        ws_command_save,
        ws_command_delete,
        ws_lock,
        ws_voice_advice,
        ws_voice_advice_apply,
        ws_voice_log,
        ws_voice_log_set,
        ws_voice_log_clear,
        ws_voice_explain,
    ):
        websocket_api.async_register_command(hass, command)


async def _run_async(connection, msg, manager: HauskarteManager | None, func) -> None:
    """Like _run, for manager methods that have to wait (other integrations, the recorder)."""
    if manager is None:
        connection.send_error(msg["id"], "not_loaded", "Hauskarte is not set up")
        return
    try:
        result: Any = await func(manager)
    except (HomeAssistantError, ValueError) as err:  # ValueError: HA's registries refuse a change
        connection.send_error(msg["id"], "failed", str(err))
        return
    connection.send_result(msg["id"], result)


def _run(hass: HomeAssistant, connection, msg, func) -> None:
    manager = _manager(hass)
    if manager is None:
        connection.send_error(msg["id"], "not_loaded", "Hauskarte is not set up")
        return
    try:
        result: Any = func(manager)
    except (HomeAssistantError, ValueError) as err:  # ValueError: HA's registries refuse a change
        connection.send_error(msg["id"], "failed", str(err))
        return
    connection.send_result(msg["id"], result)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "hauskarte/state"})
@callback
def ws_state(hass, connection, msg) -> None:
    def state(m: HauskarteManager) -> dict:
        m.mark_seen()
        m.refresh_writes_soon()
        return m.snapshot()

    _run(hass, connection, msg, state)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "hauskarte/scan", vol.Optional("use_llm", default=True): bool}
)
@callback
def ws_scan(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: {"started": m.start_scan(msg["use_llm"])})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "hauskarte/apply_safe", vol.Optional("ids"): [str]})
@callback
def ws_apply_safe(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.apply_safe(msg.get("ids")))


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "hauskarte/undo"})
@websocket_api.async_response
async def ws_undo(hass, connection, msg) -> None:
    await _run_async(connection, msg, _manager(hass), lambda m: m.async_undo())


_POSITION = {vol.Required("x"): int, vol.Required("y"): int, vol.Required("w"): int, vol.Required("h"): int}
_FLOOR = vol.Any(str, None)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/position",
        vol.Required("area_id"): str,
        vol.Required("position"): vol.Any(_POSITION, None),
    }
)
@callback
def ws_position(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.set_position(msg["area_id"], msg["position"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "hauskarte/note", vol.Required("key"): str, vol.Required("text"): str}
)
@callback
def ws_note(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.set_note(msg["key"], msg["text"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/floor_plan",
        vol.Required("floor_id"): _FLOOR,
        vol.Optional("image"): str,
        vol.Optional("rows"): int,
    }
)
@callback
def ws_floor_plan(hass, connection, msg) -> None:
    _run(
        hass, connection, msg, lambda m: m.set_floor_plan(msg["floor_id"], msg.get("image"), msg.get("rows"))
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "hauskarte/floor_image", vol.Required("floor_id"): _FLOOR}
)
@callback
def ws_floor_image(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: {"image": m.floor_image(msg["floor_id"])})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "hauskarte/remove_floor_image", vol.Required("floor_id"): _FLOOR}
)
@callback
def ws_remove_floor_image(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.remove_floor_image(msg["floor_id"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/detect_plan",
        vol.Required("floor_id"): _FLOOR,
        vol.Required("image"): str,
    }
)
@websocket_api.async_response
async def ws_detect_plan(hass, connection, msg) -> None:
    manager = _manager(hass)
    if manager is None:
        connection.send_error(msg["id"], "not_loaded", "Hauskarte is not set up")
        return
    try:
        rooms = await manager.async_detect_plan(msg["floor_id"], msg["image"])
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "failed", str(err))
        return
    connection.send_result(msg["id"], {"rooms": rooms})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "hauskarte/discard_detected", vol.Required("floor_id"): _FLOOR}
)
@callback
def ws_discard_detected(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.discard_detected(msg["floor_id"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/place_rooms",
        vol.Required("floor_id"): _FLOOR,
        vol.Required("rooms"): [
            {
                vol.Optional("area_id"): vol.Any(str, None),
                vol.Optional("name"): vol.Any(str, None),
                **_POSITION,
            }
        ],
        vol.Optional("detected", default=False): bool,
    }
)
@callback
def ws_place_rooms(hass, connection, msg) -> None:
    def place(m: HauskarteManager) -> dict:
        if msg["detected"]:
            return m.accept_detected(msg["floor_id"], msg["rooms"])
        return m.place_rooms(msg["floor_id"], msg["rooms"], msg["rooms"][0].get("name") or "Karte")

    _run(hass, connection, msg, place)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/create_floor",
        vol.Required("name"): str,
        vol.Optional("level"): vol.Any(int, None),
    }
)
@callback
def ws_create_floor(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: {"floor_id": m.create_floor(msg["name"], msg.get("level"))})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/place_item",
        vol.Required("item_id"): str,
        vol.Required("kind"): vol.In(["device", "entity"]),
        vol.Required("area_id"): str,
        vol.Required("x"): vol.Coerce(float),
        vol.Required("y"): vol.Coerce(float),
    }
)
@callback
def ws_place_item(hass, connection, msg) -> None:
    _run(
        hass,
        connection,
        msg,
        lambda m: m.place_item(msg["item_id"], msg["kind"], msg["area_id"], msg["x"], msg["y"]),
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/item_visible",
        vol.Required("item_id"): str,
        vol.Required("visible"): bool,
    }
)
@callback
def ws_item_visible(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.set_visible(msg["item_id"], msg["visible"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "hauskarte/remove_orphans", vol.Required("entity_ids"): [str]}
)
@callback
def ws_remove_orphans(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.remove_orphans(msg["entity_ids"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/entity_aliases",
        vol.Required("entity_id"): str,
        vol.Required("aliases"): [str],
    }
)
@callback
def ws_entity_aliases(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.set_entity_aliases(msg["entity_id"], msg["aliases"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/entity_update",
        vol.Required("entity_id"): str,
        vol.Required("changes"): {
            vol.Optional("status"): _STATUS,
            vol.Optional("name"): vol.Any(str, None),
            vol.Optional("aliases"): [str],
            vol.Optional("kind"): vol.Any(str, None),
            vol.Optional("area"): vol.Any(str, None),
        },
    }
)
@callback
def ws_entity_update(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.update_entity(msg["entity_id"], msg["changes"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/mood_update",
        vol.Required("entity_ids"): [str],
        vol.Optional("aliases"): [str],
        vol.Optional("exposed"): bool,
    }
)
@callback
def ws_mood_update(hass, connection, msg) -> None:
    _run(
        hass,
        connection,
        msg,
        lambda m: m.update_mood(msg["entity_ids"], msg.get("aliases"), msg.get("exposed")),
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/name_fix",
        vol.Required("key"): str,
        vol.Required("action"): vol.In(["fix", "ok", "alias", "rename"]),
        vol.Optional("value"): str,
        vol.Optional("side"): vol.In(["a", "b"]),
    }
)
@callback
def ws_name_fix(hass, connection, msg) -> None:
    _run(
        hass,
        connection,
        msg,
        lambda m: m.name_fix(msg["key"], msg["action"], msg.get("value"), msg.get("side")),
    )


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "hauskarte/exposure"})
@callback
def ws_exposure(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.exposure_overview())


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/set_status",
        vol.Required("entity_ids"): [str],
        vol.Required("status"): _STATUS,
    }
)
@callback
def ws_set_status(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.set_status(msg["entity_ids"], msg["status"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/device_name",
        vol.Required("device_id"): str,
        vol.Required("name"): vol.Any(str, None),
    }
)
@callback
def ws_device_name(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.set_device_name(msg["device_id"], msg["name"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/archive",
        vol.Required("items"): [
            {vol.Required("kind"): vol.In(["entity", "device"]), vol.Required("id"): str}
        ],
    }
)
@callback
def ws_archive(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.archive(msg["items"]))


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "hauskarte/unarchive", vol.Required("key"): str})
@callback
def ws_unarchive(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.unarchive(msg["key"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/review",
        vol.Required("unit"): str,
        vol.Optional("apply", default=[]): [str],
        vol.Optional("done", default=False): bool,
    }
)
@websocket_api.async_response
async def ws_review(hass, connection, msg) -> None:
    await _run_async(
        connection, msg, _manager(hass), lambda m: m.review(msg["unit"], msg["apply"], msg["done"])
    )


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "hauskarte/review_reset", vol.Required("unit"): str})
@callback
def ws_review_reset(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.review_reset(msg["unit"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/convert",
        vol.Required("entity_id"): str,
        vol.Required("domain"): vol.In(["light", "cover", "fan", "lock", "valve"]),
    }
)
@websocket_api.async_response
async def ws_convert(hass, connection, msg) -> None:
    await _run_async(connection, msg, _manager(hass), lambda m: m.convert(msg["entity_id"], msg["domain"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "hauskarte/ai_functions", vol.Required("device_ids"): [str]}
)
@callback
def ws_ai_functions(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: {"started": m.start_functions_review(msg["device_ids"])})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/device_status",
        vol.Required("device_id"): str,
        vol.Required("status"): _STATUS,
    }
)
@callback
def ws_device_status(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.set_device_status(msg["device_id"], msg["status"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/merge",
        vol.Required("key"): str,
        vol.Required("primary"): str,
        vol.Optional("area_id"): vol.Any(str, None),
    }
)
@callback
def ws_merge(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.merge(msg["key"], msg["primary"], msg.get("area_id")))


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "hauskarte/unmerge", vol.Required("key"): str})
@callback
def ws_unmerge(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.unmerge(msg["key"]))


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "hauskarte/not_duplicate", vol.Required("key"): str})
@callback
def ws_not_duplicate(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.not_duplicate(msg["key"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/floor_update",
        vol.Required("floor_id"): str,
        vol.Optional("name"): str,
        vol.Optional("level"): vol.Any(int, None),
    }
)
@callback
def ws_floor_update(hass, connection, msg) -> None:
    _run(
        hass,
        connection,
        msg,
        lambda m: m.update_floor(msg["floor_id"], msg.get("name"), msg.get("level"), "level" in msg),
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/area_update",
        vol.Required("area_id"): str,
        vol.Optional("name"): str,
        vol.Optional("floor_id"): vol.Any(str, None),
    }
)
@callback
def ws_area_update(hass, connection, msg) -> None:
    _run(
        hass,
        connection,
        msg,
        lambda m: m.update_area(msg["area_id"], msg.get("name"), msg.get("floor_id"), "floor_id" in msg),
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/area_create",
        vol.Required("name"): str,
        vol.Optional("floor_id"): vol.Any(str, None),
    }
)
@callback
def ws_area_create(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: {"area_id": m.create_area(msg["name"], msg.get("floor_id"))})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/device_area",
        vol.Required("device_id"): str,
        vol.Required("area_id"): vol.Any(str, None),
    }
)
@callback
def ws_device_area(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.set_device_area(msg["device_id"], msg["area_id"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/ai_review",
        vol.Optional("only"): [vol.In(["floors", "duplicates", "orphans", "silent"])],
    }
)
@callback
def ws_ai_review(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: {"started": m.start_ai_review(msg.get("only"))})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/apply_floor_plan",
        vol.Optional("floors", default=[]): [
            {
                vol.Required("floor_id"): str,
                vol.Optional("name"): str,
                vol.Optional("level"): vol.Any(int, None),
            }
        ],
        vol.Optional("rooms", default=[]): [
            {vol.Required("area_id"): str, vol.Required("floor_id"): vol.Any(str, None)}
        ],
    }
)
@callback
def ws_apply_floor_plan(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.apply_floor_plan(msg["floors"], msg["rooms"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/item_icon",
        vol.Required("item_id"): str,
        vol.Optional("mdi"): vol.Any(str, None),
        vol.Optional("image"): vol.Any(str, None),
    }
)
@callback
def ws_item_icon(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.set_icon(msg["item_id"], msg.get("mdi"), msg.get("image")))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "hauskarte/area_references", vol.Required("area_id"): str}
)
@callback
def ws_area_references(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.area_references(msg["area_id"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/merge_areas",
        vol.Required("source_id"): str,
        vol.Required("target_id"): str,
    }
)
@callback
def ws_merge_areas(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.merge_areas(msg["source_id"], msg["target_id"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/group_create",
        vol.Required("name"): str,
        vol.Optional("area_ids", default=[]): [str],
    }
)
@callback
def ws_group_create(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: {"label_id": m.create_group(msg["name"], msg["area_ids"])})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/group_update",
        vol.Required("label_id"): str,
        vol.Optional("name"): str,
        vol.Optional("area_ids"): [str],
    }
)
@callback
def ws_group_update(hass, connection, msg) -> None:
    _run(
        hass, connection, msg, lambda m: m.update_group(msg["label_id"], msg.get("name"), msg.get("area_ids"))
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "hauskarte/group_delete", vol.Required("label_id"): str}
)
@callback
def ws_group_delete(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.delete_group(msg["label_id"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/group_convert_preview",
        vol.Required("area_id"): str,
        vol.Required("member_ids"): [str],
    }
)
@callback
def ws_group_convert_preview(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.convert_preview(msg["area_id"], msg["member_ids"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/group_convert",
        vol.Required("area_id"): str,
        vol.Required("member_ids"): [str],
        vol.Optional("devices", default={}): {str: str},
        vol.Optional("entities", default={}): {str: str},
    }
)
@callback
def ws_group_convert(hass, connection, msg) -> None:
    _run(
        hass,
        connection,
        msg,
        lambda m: {
            "label_id": m.convert_area_to_group(
                msg["area_id"], msg["member_ids"], msg["devices"], msg["entities"]
            )
        },
    )


# --- voice: scenes, commands, locks, advice, log ---------------------------------------

_STEPS = [
    {
        vol.Required("do"): str,
        vol.Optional("targets", default=[]): [str],
        vol.Optional("value"): vol.Any(int, float, None),
    }
]


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/voice",
    }
)
@websocket_api.async_response
async def ws_voice(hass, connection, msg) -> None:
    await _run_async(connection, msg, _manager(hass), lambda m: m.voice_overview())


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/scene_get",
        vol.Required("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_scene_get(hass, connection, msg) -> None:
    await _run_async(connection, msg, _manager(hass), lambda m: m.scene_get(msg["entity_id"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/scene_save",
        vol.Required("name"): str,
        vol.Required("entities"): [str],
        vol.Optional("entity_id"): str,
        vol.Optional("aliases"): [str],
        vol.Optional("live", default=True): bool,
    }
)
@websocket_api.async_response
async def ws_scene_save(hass, connection, msg) -> None:
    await _run_async(
        connection,
        msg,
        _manager(hass),
        lambda m: m.scene_save(
            msg["name"], msg["entities"], msg.get("entity_id"), msg.get("aliases"), msg["live"]
        ),
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/scene_delete",
        vol.Required("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_scene_delete(hass, connection, msg) -> None:
    await _run_async(connection, msg, _manager(hass), lambda m: m.scene_delete(msg["entity_id"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/command_draft",
        vol.Required("text"): str,
    }
)
@websocket_api.async_response
async def ws_command_draft(hass, connection, msg) -> None:
    await _run_async(connection, msg, _manager(hass), lambda m: m.command_draft(msg["text"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/command_test",
        vol.Required("steps"): _STEPS,
    }
)
@websocket_api.async_response
async def ws_command_test(hass, connection, msg) -> None:
    await _run_async(connection, msg, _manager(hass), lambda m: m.command_test(msg["steps"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/command_save",
        vol.Required("name"): str,
        vol.Required("when"): str,
        vol.Required("steps"): _STEPS,
        vol.Optional("text", default=""): str,
        vol.Optional("entity_id"): str,
        vol.Optional("aliases"): [str],
    }
)
@websocket_api.async_response
async def ws_command_save(hass, connection, msg) -> None:
    await _run_async(
        connection,
        msg,
        _manager(hass),
        lambda m: m.command_save(
            msg["name"], msg["when"], msg["text"], msg["steps"], msg.get("entity_id"), msg.get("aliases")
        ),
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/command_delete",
        vol.Required("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_command_delete(hass, connection, msg) -> None:
    await _run_async(connection, msg, _manager(hass), lambda m: m.command_delete(msg["entity_id"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/lock",
        vol.Required("entity_id"): str,
        vol.Required("locked"): bool,
    }
)
@callback
def ws_lock(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.set_locked(msg["entity_id"], msg["locked"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/voice_advice",
    }
)
@callback
def ws_voice_advice(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: {"started": m.start_voice_advice()})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/voice_advice_apply",
        vol.Optional("see", default=[]): [str],
        vol.Optional("hide", default=[]): [str],
        vol.Optional("turn_down", default=[]): [str],
    }
)
@callback
def ws_voice_advice_apply(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.voice_advice_apply(msg["see"], msg["hide"], msg["turn_down"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/voice_log",
    }
)
@callback
def ws_voice_log(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.voice_log_view())


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/voice_log_set",
        vol.Required("days"): vol.In(LOG_DAYS),
    }
)
@websocket_api.async_response
async def ws_voice_log_set(hass, connection, msg) -> None:
    await _run_async(connection, msg, _manager(hass), lambda m: m.voice_log_set(msg["days"]))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/voice_log_clear",
    }
)
@websocket_api.async_response
async def ws_voice_log_clear(hass, connection, msg) -> None:
    await _run_async(connection, msg, _manager(hass), lambda m: m.voice_log.async_clear())


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "hauskarte/voice_explain",
        vol.Required("run_id"): str,
        vol.Required("entity_id"): str,
    }
)
@callback
def ws_voice_explain(hass, connection, msg) -> None:
    _run(hass, connection, msg, lambda m: m.voice_explain(msg["run_id"], msg["entity_id"]))
