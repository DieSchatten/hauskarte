"""Read and write scenes and scripts where Home Assistant's own editors keep them.

scenes.yaml (a list, each scene with an id) and scripts.yaml (by key). What is made here can be opened and
changed in Home Assistant's editors, and the other way round.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util.file import write_utf8_file_atomic
from homeassistant.util.yaml import dump, load_yaml

from .voice import plain

SCENE = "scene"
SCRIPT = "script"
FILES = {SCENE: "scenes.yaml", SCRIPT: "scripts.yaml"}
PLATFORM = {SCENE: "homeassistant", SCRIPT: "script"}
WAIT = 10.0  # seconds until a reloaded scene or script has to be there

_LOCK = asyncio.Lock()


def _load(path: str) -> Any:
    return load_yaml(path) if os.path.isfile(path) else None


def _get(kind: str, data: Any, key: str) -> dict | None:
    if kind == SCENE:
        return next((s for s in data or [] if str(s.get("id")) == key), None)
    return (data or {}).get(key)


def _replace(path: str, kind: str, key: str, config: dict | None) -> dict | None:
    """Read, change one entry and write in one go; the entry as it was before."""
    data = _load(path)
    if data is None:
        data = [] if kind == SCENE else {}
    if not isinstance(data, list if kind == SCENE else dict):
        raise HomeAssistantError(f"{os.path.basename(path)} has an unexpected format")
    old = plain(_get(kind, data, key))
    if kind == SCENE:
        index = next((i for i, s in enumerate(data) if str(s.get("id")) == key), None)
        if config is None:
            if index is not None:
                data.pop(index)
        elif index is None:
            data.append({"id": key, **config})
        else:
            data[index] = {"id": key, **{k: v for k, v in config.items() if k != "id"}}
    elif config is None:
        data.pop(key, None)
    else:
        data[key] = config
    write_utf8_file_atomic(path, dump(data))
    return old


def entity_id_of(hass: HomeAssistant, kind: str, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(kind, PLATFORM[kind], key)


async def async_read_all(hass: HomeAssistant, kind: str) -> dict[str, dict]:
    """Every entry of the file by its id or key."""
    data = await hass.async_add_executor_job(_load, hass.config.path(FILES[kind]))
    if kind == SCENE:
        return {str(s["id"]): plain(s) for s in data or [] if isinstance(s, dict) and s.get("id")}
    return {str(k): plain(v) for k, v in (data or {}).items() if isinstance(v, dict)}


async def async_write(hass: HomeAssistant, kind: str, key: str, config: dict | None) -> dict | None:
    """Create, change or (None) delete one entry and load it. Returns the entry as it was before.

    When Home Assistant does not pick the entry up, the file is put back as it was.
    """
    path = hass.config.path(FILES[kind])
    async with _LOCK:
        old = await hass.async_add_executor_job(_replace, path, kind, key, config)
        try:
            await hass.services.async_call(kind, "reload", blocking=True)
            if config is not None:
                await _wait_for(hass, kind, key)
        except Exception as err:
            await hass.async_add_executor_job(_replace, path, kind, key, old)
            raise HomeAssistantError(
                f"Home Assistant does not load {FILES[kind]}. configuration.yaml needs the line "
                f'"{kind}: !include {FILES[kind]}" ({err})'
            ) from err
        if config is None and (entity_id := entity_id_of(hass, kind, key)):
            er.async_get(hass).async_remove(entity_id)
    return old


async def _wait_for(hass: HomeAssistant, kind: str, key: str) -> None:
    for _ in range(int(WAIT * 10)):
        entity_id = entity_id_of(hass, kind, key)
        if entity_id and (state := hass.states.get(entity_id)) and not state.attributes.get("restored"):
            return
        await asyncio.sleep(0.1)
    raise TimeoutError("not loaded")
