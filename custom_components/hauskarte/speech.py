"""Speech: moods (scenes) per room and a name check for voice assistants.

Pure functions on the plain inventory (see inventory.py).

Moods: many lighting systems create one scene per light and mood ("Kitchen-Cooking") without a room.
The room comes from the scene itself, from the light named in front of the separator, or from the
members of the scene. A mood that every room of a room group has is listed once for the group.

Name check: speech recognition mishears, and Home Assistant matches German sentences word for word.
Names that differ by a typo, names that sound alike, and things to switch without an alias make that
worse. Similarity uses the Cologne phonetics (Kölner Phonetik) and the Levenshtein distance.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from functools import lru_cache

from .rules import CONTROL_DOMAINS, looks_technical, normalize

# Moods that only switch on or off: every light has them, saying them adds nothing.
ON_OFF = {"ein", "aus", "an", "on", "off"}
SEPARATORS = "-:|–"
# Things a voice assistant switches or starts.
SPEAK_DOMAINS = (CONTROL_DOMAINS - {"weather", "todo"}) | {"scene", "script"}


# --- similarity -----------------------------------------------------------------

_COLOGNE_FOLD = str.maketrans({"ä": "a", "ö": "o", "ü": "u", "ß": "s"})


@lru_cache(maxsize=4096)
def cologne(text: str | None) -> str:
    """Cologne phonetics of a text (words joined), e.g. "Esszimmer" → "0866"."""
    word = re.sub(r"[^a-z]", "", (text or "").lower().translate(_COLOGNE_FOLD))
    codes = []
    for i, ch in enumerate(word):
        prev = word[i - 1] if i else ""
        nxt = word[i + 1] if i + 1 < len(word) else ""
        if ch in "aeijouy":
            code = "0"
        elif ch == "h":
            code = ""
        elif ch == "b":
            code = "1"
        elif ch == "p":
            code = "3" if nxt == "h" else "1"
        elif ch in "dt":
            code = "8" if nxt in ("c", "s", "z") else "2"
        elif ch in "fvw":
            code = "3"
        elif ch in "gkq":
            code = "4"
        elif ch == "c":
            if i == 0:
                code = "4" if nxt in "ahkloqrux" else "8"
            else:
                code = "8" if prev in "sz" or nxt not in "ahkoqux" else "4"
        elif ch == "x":
            code = "8" if prev in "ckq" else "48"
        elif ch == "l":
            code = "5"
        elif ch in "mn":
            code = "6"
        elif ch == "r":
            code = "7"
        elif ch in "sz":
            code = "8"
        else:
            code = ""
        codes.append(code)
    out = ""
    for code in "".join(codes):
        if not out or out[-1] != code:
            out += code
    return out[:1] + out[1:].replace("0", "") if out else ""


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        new = [i]
        for j, cb in enumerate(b, 1):
            new.append(min(row[j] + 1, new[j - 1] + 1, row[j - 1] + (ca != cb)))
        row = new
    return row[-1]


def _only_inflection(a: str, b: str) -> bool:
    """ "licht"/"lichter", "lampe"/"lampen": the same word, not a typo."""
    short, long = sorted((a, b), key=len)
    return long.startswith(short) and long[len(short) :] in ("s", "n", "e", "en", "er", "es", "ern")


def _sounds_alike(a: str, b: str) -> bool:
    """Two normalized names that speech recognition may mix up; only the words that differ count.

    "Bad" and "Bett" sound alike, "Raffstore Ost" and "Raffstore West" do not, "Bad" and "Bad Spiegel"
    are told apart by the extra word.
    """
    wa, wb = a.split(), b.split()
    while wa and wb and wa[0] == wb[0]:
        wa, wb = wa[1:], wb[1:]
    while wa and wb and wa[-1] == wb[-1]:
        wa, wb = wa[:-1], wb[:-1]
    ra, rb = " ".join(wa), " ".join(wb)
    if not ra or not rb or _only_inflection(ra, rb):
        return False
    if cologne(ra) and cologne(ra) == cologne(rb):
        return True
    shorter = min(len(ra), len(rb))
    limit = 1 if shorter < 8 else 2
    return shorter >= 4 and abs(len(ra) - len(rb)) <= limit and levenshtein(ra, rb) <= limit


def _digits(text: str) -> str:
    return "".join(re.findall(r"\d+", text))


# --- moods ----------------------------------------------------------------------


def _area_of(inv: dict, ent: dict) -> str | None:
    dev = inv["devices"].get(ent.get("device_id") or "")
    area_id = ent.get("area_id") or (dev.get("area_id") if dev else None)
    return area_id if area_id in inv["areas"] else None


def _title(ent: dict) -> str:
    return ent.get("title") or ent.get("name") or ent.get("original_name") or ent["entity_id"]


def _names_to_areas(inv: dict) -> list[dict[str, set[str]]]:
    """Normalized names of things with a room → their rooms, most telling first: lights, other things, rooms."""
    lights: dict[str, set[str]] = {}
    things: dict[str, set[str]] = {}
    rooms: dict[str, set[str]] = {}
    for area in inv["areas"].values():
        rooms.setdefault(normalize(area["name"]), set()).add(area["area_id"])
    for dev in inv["devices"].values():
        if dev.get("area_id") in inv["areas"] and dev.get("name"):
            things.setdefault(normalize(dev["name"]), set()).add(dev["area_id"])
    for ent in inv["entities"].values():
        if ent["domain"] == "scene" or not (area_id := _area_of(inv, ent)):
            continue
        target = lights if ent["domain"] == "light" else things
        target.setdefault(normalize(_title(ent)), set()).add(area_id)
    return [lights, things, rooms]


def _place_of_members(
    inv: dict, members: list[str], groups: list[dict] | None
) -> tuple[str | None, str | None]:
    """(area_id, group label_id) of what a scene sets.

    One room: that room. Several rooms: the room group that covers more of it than any single room
    (a light outside the group does not change that), otherwise the room with the most members.
    """
    rooms = Counter(a for m in members if m in inv["entities"] and (a := _area_of(inv, inv["entities"][m])))
    if not rooms:
        return None, None
    best, most = min(rooms.items(), key=lambda x: (-x[1], x[0]))
    covered = [
        (sum(n for a, n in rooms.items() if a in g["area_ids"]), len(g["area_ids"]), g["label_id"])
        for g in groups or []
    ]
    covered = [c for c in covered if c[0] > most]
    if covered:
        return None, min(covered, key=lambda c: (-c[0], c[1], c[2]))[2]
    return best, None


def _scene_place(
    inv: dict, ent: dict, names: list[dict[str, set[str]]], groups: list[dict] | None = None
) -> tuple[str | None, str | None, str]:
    """(area_id, group label_id, mood name) of one scene."""
    title = _title(ent).strip()
    own = _area_of(inv, ent)
    # "Kitchen-Cooking": the longest front part that names a light (or else a thing, a room) in one room
    for i in sorted((i for i, ch in enumerate(title) if ch in SEPARATORS), reverse=True):
        front, rest = normalize(title[:i]), title[i + 1 :].strip()
        if not rest:
            continue
        for tier in names:
            if front in tier:
                if own or len(tier[front]) == 1:
                    return own or next(iter(tier[front])), None, rest
                break  # named, but in several rooms: the room stays open
    area_id, group_id = own, None
    if area_id is None and ent.get("members"):
        area_id, group_id = _place_of_members(inv, ent["members"], groups)
    name = title
    if area_id:
        room = inv["areas"][area_id]["name"]
        if normalize(title).startswith(normalize(room) + " ") and len(title) > len(room) + 1:
            name = title[len(room) :].strip(" " + SEPARATORS)
    return area_id, group_id, name


def scene_moods(inv: dict, groups: list[dict] | None = None) -> list[dict]:
    """Every visible scene as a mood: entity_id, area_id, group_id, name, aliases, exposed. No on/off moods."""
    names = _names_to_areas(inv)
    result = []
    for ent in inv["entities"].values():
        if ent["domain"] != "scene" or ent.get("hidden") or ent.get("entity_category"):
            continue
        area_id, group_id, name = _scene_place(inv, ent, names, groups)
        if normalize(name) in ON_OFF or not normalize(name):
            continue
        result.append(
            {
                "entity_id": ent["entity_id"],
                "area_id": area_id,
                "group_id": group_id,
                "name": name,
                "aliases": list(ent.get("aliases") or []),
                "exposed": bool(ent.get("exposed")),
            }
        )
    return sorted(result, key=lambda m: (m["area_id"] or "~", normalize(m["name"]), m["entity_id"]))


def mood_places(inv: dict, groups: list[dict] | None, exposed_only: bool = False) -> list[dict]:
    """Moods per place: room groups first (moods every room of the group has), then rooms, then no room.

    [{"key", "name", "rooms": [names], "moods": [{"key", "name", "entity_ids", "aliases", "exposed"}]}]
    """
    areas = inv["areas"]
    by_area: dict[str | None, dict[str, list[dict]]] = {}
    by_group: dict[str, dict[str, list[dict]]] = {}  # scenes that span the rooms of a group themselves
    for m in scene_moods(inv, groups):
        if exposed_only and not m["exposed"]:
            continue
        if m["group_id"]:
            by_group.setdefault(m["group_id"], {}).setdefault(normalize(m["name"]), []).append(m)
            continue
        by_area.setdefault(m["area_id"], {}).setdefault(normalize(m["name"]), []).append(m)

    def entry(key: str, items: list[dict]) -> dict:
        aliases: list[str] = []
        for m in items:
            aliases += [a for a in m["aliases"] if a not in aliases]
        return {
            "key": key,
            "name": min((m["name"] for m in items), key=lambda n: (n != n.strip(), n)),
            "entity_ids": sorted(m["entity_id"] for m in items),
            "aliases": aliases,
            "exposed": all(m["exposed"] for m in items),
        }

    places = []
    taken: set[tuple[str, str]] = set()
    usable = [g for g in groups or [] if len([a for a in g["area_ids"] if a in areas]) >= 2]
    for g in sorted(usable, key=lambda g: (-len(g["area_ids"]), g["name"].lower())):
        members = sorted(a for a in g["area_ids"] if a in areas)
        common = set.intersection(*(set(by_area.get(a, {})) for a in members))
        common = {n for n in common if not any((a, n) in taken for a in members)}
        whole = by_group.get(g["label_id"], {})
        if not common and not whole:
            continue
        moods = []
        for n in sorted(common | set(whole)):
            items = [m for a in members for m in by_area[a][n]] if n in common else []
            moods.append(entry(f"{g['label_id']}:{n}", items + whole.get(n, [])))
            if n in common:
                taken.update((a, n) for a in members)
        places.append(
            {
                "key": f"group:{g['label_id']}",
                "name": g["name"],
                "rooms": sorted(areas[a]["name"] for a in members),
                "moods": moods,
            }
        )
    rooms = []
    for area_id, items in by_area.items():
        left = {n: ms for n, ms in items.items() if (area_id, n) not in taken} if area_id else items
        if not left:
            continue
        rooms.append(
            {
                "key": f"area:{area_id}" if area_id else "none",
                "name": areas[area_id]["name"] if area_id else "",
                "rooms": [],
                "moods": [entry(f"{area_id or ''}:{n}", left[n]) for n in sorted(left)],
            }
        )
    rooms.sort(key=lambda p: (p["key"] == "none", p["name"].lower()))
    return places + rooms


# --- name check -----------------------------------------------------------------


def _key(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:12]


def _spoken(inv: dict) -> list[dict]:
    """Everything a person may say: rooms, floors, and what the assistant may use (names and aliases)."""
    items = []
    for f in inv["floors"].values():
        items.append(
            {"kind": "floor", "id": f["floor_id"], "name": f["name"], "area_id": None, "alias": False}
        )
        items += [
            {"kind": "floor", "id": f["floor_id"], "name": a, "area_id": None, "alias": True}
            for a in f.get("aliases") or []
        ]
    for a in inv["areas"].values():
        items.append({"kind": "area", "id": a["area_id"], "name": a["name"], "area_id": None, "alias": False})
        items += [
            {"kind": "area", "id": a["area_id"], "name": x, "area_id": None, "alias": True}
            for x in a.get("aliases") or []
        ]
    for e in inv["entities"].values():
        if not e.get("exposed") or e.get("hidden") or e.get("entity_category"):
            continue
        area_id = _area_of(inv, e)
        items.append(
            {"kind": "entity", "id": e["entity_id"], "name": _title(e), "area_id": area_id, "alias": False}
        )
        items += [
            {"kind": "entity", "id": e["entity_id"], "name": x, "area_id": area_id, "alias": True}
            for x in e.get("aliases") or []
        ]
    return [i for i in items if normalize(i["name"]) and not looks_technical(i["name"])]


def _word_counts(inv: dict) -> tuple[Counter, dict[str, str]]:
    """How often each word occurs in all names of the house (the usual spelling wins), and how it is written."""
    counts: Counter = Counter()
    forms: dict[str, Counter] = {}
    names = [a["name"] for a in inv["areas"].values()] + [f["name"] for f in inv["floors"].values()]
    names += [d["name"] for d in inv["devices"].values() if d.get("name")]
    names += [_title(e) for e in inv["entities"].values()]
    for n in names:
        for word in re.findall(r"[^\W_]+", n):
            counts[normalize(word)] += 1
            forms.setdefault(normalize(word), Counter())[word] += 1
    return counts, {w: c.most_common(1)[0][0] for w, c in forms.items()}


def _replace_word(text: str, wrong: str, right: str) -> str:
    """Replace a (normalized) word in a name, keeping the rest as written."""

    def swap(m: re.Match) -> str:
        word = m.group(0)
        if normalize(word) != wrong:
            return word
        return right[:1].upper() + right[1:] if word[:1].isupper() else right

    return re.sub(r"[^\W_]+", swap, text)


def name_check(inv: dict, ok: set[str] | None = None) -> dict[str, list[dict]]:
    """Typos, names that sound alike, and things to switch without an alias. Keys in `ok` are left out."""
    ok = ok or set()
    spoken = _spoken(inv)
    counts, written = _word_counts(inv)

    words = sorted(
        {w for i in spoken for w in normalize(i["name"]).split() if len(w) >= 5 and not w.isdigit()}
    )
    by_sound: dict[str, list[str]] = {}
    for w in words:  # a typo sounds like the word it should be: compare only within the same sound
        by_sound.setdefault(cologne(w), []).append(w)
    fixes: dict[str, str] = {}
    for same in by_sound.values():
        for i, a in enumerate(same):
            for b in same[i + 1 :]:
                if abs(len(a) - len(b)) > 2 or _only_inflection(a, b):
                    continue
                if levenshtein(a, b) > (1 if min(len(a), len(b)) < 8 else 2):
                    continue
                rare, usual = (a, b) if counts[a] < counts[b] else (b, a)
                if counts[rare] == counts[usual]:
                    continue  # no usual spelling: rather a question of sounding alike
                fixes[rare] = usual

    taken = {(i["kind"] == "entity", i["area_id"], normalize(i["name"])) for i in spoken}

    def collides(item: dict, new: str) -> bool:
        """The corrected name would be the name of something else in the same place."""
        return (item["kind"] == "entity", item["area_id"], normalize(new)) in taken

    typos = []
    for item in spoken:
        norm = normalize(item["name"]).split()
        doubled = re.sub(r"\b([^\W_]+)(\s+\1\b)+", r"\1", item["name"], flags=re.IGNORECASE)
        if doubled != item["name"]:  # "Bad Bad": a device name and the same entity name
            key = _key("typo", item["kind"], item["id"], item["name"], doubled)
            if key not in ok and not collides(item, doubled):
                typos.append({**item, "key": key, "new": doubled, "wrong": None, "usual": None})
            continue
        for wrong in [w for w in norm if w in fixes]:
            usual = fixes[wrong]
            new = _replace_word(item["name"], wrong, written.get(usual, usual))
            key = _key("typo", item["kind"], item["id"], item["name"], new)
            if key in ok or new == item["name"] or collides(item, new):
                continue
            typos.append({**item, "key": key, "new": new, "wrong": wrong, "usual": usual})

    # names that sound alike: rooms among themselves, things within the same room
    similar = []
    seen: set[tuple[str, str]] = set()
    typo_pairs = set(fixes.items())
    places: dict[tuple, list[dict]] = {}
    for item in spoken:  # rooms and floors among themselves, things per room
        places.setdefault(("entity", item["area_id"]) if item["kind"] == "entity" else ("place",), []).append(
            item
        )
    pairs = [(a, b) for group in places.values() for i, a in enumerate(group) for b in group[i + 1 :]]
    for a, b in pairs:
        if a["id"] == b["id"]:
            continue
        na, nb = normalize(a["name"]), normalize(b["name"])
        if na == nb:
            if a["kind"] != "entity":
                continue  # a room named like its floor is told apart by the question
            # the same name twice in one room: which one is meant?
        elif _digits(na) != _digits(nb) or not _sounds_alike(na, nb):
            continue  # "Flur" and "Flur 2" are told apart by the number
        if any((x, y) in typo_pairs or (y, x) in typo_pairs for x in na.split() for y in nb.split()):
            continue  # already offered as a typo
        pair = tuple(sorted((f"{a['kind']}:{a['id']}:{na}", f"{b['kind']}:{b['id']}:{nb}")))
        key = _key("similar", *pair)
        if key in ok or pair in seen:
            continue
        seen.add(pair)
        similar.append({"key": key, "a": a, "b": b})

    # things to switch or start that have no alias
    moods = {m["entity_id"]: m for m in scene_moods(inv)}
    no_alias = []
    for e in inv["entities"].values():
        if (
            e["domain"] not in SPEAK_DOMAINS
            or not e.get("exposed")
            or e.get("hidden")
            or e.get("entity_category")
            or e.get("aliases")
        ):
            continue
        title = _title(e)
        suggest = None
        if e["entity_id"] in moods and normalize(moods[e["entity_id"]]["name"]) != normalize(title):
            suggest = moods[e["entity_id"]]["name"]
        elif e["domain"] == "scene" and e["entity_id"] not in moods:
            continue  # an on/off "mood": nobody says it by name
        key = _key("alias", e["entity_id"])
        if key in ok:
            continue
        no_alias.append(
            {
                "key": key,
                "entity_id": e["entity_id"],
                "name": title,
                "domain": e["domain"],
                "area_id": _area_of(inv, e)
                or (moods[e["entity_id"]]["area_id"] if e["entity_id"] in moods else None),
                "suggest": suggest,
            }
        )
    no_alias.sort(key=lambda x: (x["area_id"] or "~", x["domain"], normalize(x["name"])))
    return {"typos": typos, "similar": similar, "no_alias": no_alias}
