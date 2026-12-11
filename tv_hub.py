"""
MediaLab on the TV: what /tv shows, and where you stopped.

  /api/tv/home       Continue watching (where you stopped, and the next episode of shows you're
                     part-way through), Recently added, then rows by category
  /api/tv/section    Shows, Films or one category, as rows
  /api/tv/show       a show's seasons with what you've watched, and what to play next
  /api/tv/progress   remember the position in anything in the library

"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

import categories
import media_hub
import core

router = APIRouter(prefix="/api/tv", tags=["tv"])

SCHEMA = """
CREATE TABLE IF NOT EXISTS hub_progress (
  item_id INTEGER PRIMARY KEY, position REAL NOT NULL DEFAULT 0, duration REAL, watched INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);
"""
_ready = False


def _conn():
    global _ready
    c = media_hub._conn()
    if not _ready:
        c.executescript(SCHEMA)
        _ready = True
    return c


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _progress(conn, ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    out: dict[int, dict[str, Any]] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        q = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT * FROM hub_progress WHERE item_id IN ({q})", chunk):
            out[r["item_id"]] = dict(r)
    return out


def _with_progress(conn, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prog = _progress(conn, [i["id"] for i in items if i.get("group", "item") == "item" and "id" in i and isinstance(i["id"], int)])
    for it in items:
        p = prog.get(it.get("id")) if isinstance(it.get("id"), int) else None
        it["position"] = p["position"] if p else 0
        it["watched"] = bool(p and p["watched"])
    return items


def _items(conn, clause: str, params: list, order: str = "m.added_at DESC") -> list[dict[str, Any]]:
    return [media_hub._item_out(r) for r in conn.execute(media_hub._sel(clause) + f" ORDER BY {order}", params)]


def _on(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only what can play now: things on an unplugged drive are left out of the TV's rows and mixes."""
    return [i for i in items if i.get("online", True)]


def offline_drives(conn) -> list[str]:
    """Labels of library drives that are unplugged and have things on them."""
    return [r["label"] or r["path"] for r in conn.execute(
        "SELECT label, path FROM media_sources WHERE online = 0 AND item_count > 0 ORDER BY label")]


def offline_note(conn) -> str:
    drives = offline_drives(conn)
    if not drives:
        return ""
    names = ", ".join(drives)
    return f"{names} {'is' if len(drives) == 1 else 'are'} unplugged, so {'its' if len(drives) == 1 else 'their'} videos are hidden until plugged back in."


def continue_watching(conn, limit: int = 20) -> list[dict[str, Any]]:
    """Part-watched things first (most recent first), then the next episode of shows you've been watching."""
    rows = conn.execute("""SELECT p.*, m.show FROM hub_progress p JOIN media_items m ON m.id = p.item_id
                           WHERE m.missing = 0 ORDER BY p.updated_at DESC LIMIT 200""").fetchall()
    out, seen_shows, seen = [], set(), set()
    ids_partial = [r["item_id"] for r in rows if not r["watched"] and r["position"] > 30
                   and (not r["duration"] or r["position"] < r["duration"] - 30)]
    room: list[int] = []
    order = {i: n for n, i in enumerate(ids_partial + room)}
    for r in rows:
        if r["item_id"] in order or not r["show"] or r["show"] in seen_shows:
            if r["show"]:
                seen_shows.add(r["show"])
            continue
        seen_shows.add(r["show"])
        if not r["watched"]:
            continue
        # finished an episode: offer the next one in the show
        eps = sorted(_items(conn, "m.missing = 0 AND m.show = ?", [r["show"]]), key=media_hub._ep_key)
        idx = next((n for n, e in enumerate(eps) if e["id"] == r["item_id"]), None)
        prog = _progress(conn, [e["id"] for e in eps])
        nxt = next((e for e in eps[(idx + 1 if idx is not None else 0):] if not (prog.get(e["id"]) or {}).get("watched")), None)
        if nxt and nxt["id"] not in order:
            nxt["next_up"] = True
            order[nxt["id"]] = len(order)
            seen.add(nxt["id"])
            out.append(nxt)
    ids = [i for i in order if i not in seen]
    if ids:
        q = ",".join("?" * len(ids))
        found = {i["id"]: i for i in _items(conn, f"m.missing = 0 AND m.id IN ({q})", ids)}
        out += [found[i] for i in ids if i in found]
    out.sort(key=lambda i: order.get(i["id"], 1e9))
    return _with_progress(conn, _on(out)[:limit])




@router.get("/home")
@media_hub.one_at_a_time
def home(kind: str = "video"):
    kf = kind if kind in ("video", "audio") else ""
    with _conn() as conn:
        cont = continue_watching(conn)
        # kids' shows and films have their own area (Kids in the menu); the other rows leave them out
        clause, params = media_hub._filter_sql(kind=kf, kids="no")
        entries = _on(media_hub._grouped_query(conn, clause, params, "recent"))
        _with_progress(conn, entries)
        note = offline_note(conn)
    kids: list[dict[str, Any]] = []
    if kf != "audio":
        with _conn() as conn:
            kc, kp = media_hub._filter_sql(kind="video", kids="only")
            kids = _with_progress(conn, _on(media_hub._grouped_query(conn, kc, kp, "recent")))
    rows = []
    if cont:
        rows.append({"title": "Continue watching", "big": True, "items": cont})
    if kids:  # every kids' show and film in one place, and nowhere else
        rows.append({"title": "Kids", "items": kids, "section": "kids", "kids": True})
    if entries:
        rows.append({"title": "Recently added", "items": entries[:24]})
    shows = [e for e in entries if e["group"] == "show" and not e.get("channel")]
    if shows:
        rows.append({"title": "Shows", "items": shows[:24], "section": "shows"})
    films = [e for e in entries if e.get("type") == "Film"]
    if films:
        rows.append({"title": "Films", "items": films[:24], "section": "type:Film"})
    counts: dict[str, int] = {}
    for e in entries:
        counts[e["type"]] = counts.get(e["type"], 0) + 1
    for t in sorted(counts, key=lambda k: -counts[k]):
        if t == "Film":
            continue
        rows.append({"title": t, "items": [e for e in entries if e["type"] == t][:24], "section": "type:" + t})
    return {"rows": rows, "offline_note": note}


@router.get("/section")
@media_hub.one_at_a_time
def section(name: str = Query(..., max_length=120)):
    """shows | films | kids | type:<category> | genre:<genre> | decade:<year>, as rows.
    Kids' things are only in kids (and genre:Kids); every other section leaves them out."""
    kids_area = name in ("kids", "genre:Kids")
    if name == "kids":
        name = "genre:Kids"
    with _conn() as conn:
        clause, params = media_hub._filter_sql(kind="video", kids="only" if kids_area else "no")
        entries = _on(media_hub._grouped_query(conn, clause, params, "recent"))
        _with_progress(conn, entries)
    if name == "shows":
        pick = [e for e in entries if e["group"] == "show" and not e.get("channel")]
        split = "type"
    elif name.startswith("type:"):
        pick = [e for e in entries if e.get("type") == name[5:] or name[5:] in (e.get("types") or [])]
        split = "genre"
    elif name.startswith("genre:"):  # a genre, or a family of them ("Nature & science")
        want = set(categories.members(name[6:], "video"))
        pick = [e for e in entries if want & set(e.get("genres") or [])]
        split = "genre" if len(want) > 1 else "type"
    elif name.startswith("decade:"):
        d = categories.decade_of(name[7:])
        pick = [e for e in entries if d and categories.decade_of(e.get("year")) == d]
        split = "type"
    else:
        raise HTTPException(status_code=400, detail="Unknown section.")
    rows = [{"title": "Everything", "items": pick}] if len(pick) <= 12 else []
    if len(pick) > 12 or not rows:
        groups: dict[str, list] = {}
        for e in pick:
            if split == "genre":
                gs = e.get("genres") or ["Other"]
                if name.startswith("genre:"):  # inside a family: the first genre that belongs to it
                    gs = [g for g in gs if g in want] or gs
                keys = gs[:1]
            elif split == "group":
                keys = ["Channels" if e["group"] == "show" else "Videos"]
            else:
                keys = [e.get("type") or "Other"]
            for k in keys:
                groups.setdefault(k, []).append(e)
        rows = [{"title": "Recently added", "items": pick[:24]}] + \
               [{"title": k, "items": v} for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
    return {"rows": rows}


@router.get("/show")
@media_hub.one_at_a_time
def show(name: str = Query(..., max_length=200)):
    d = media_hub.show_detail(name=name)
    with _conn() as conn:
        all_items = [i for s in d["seasons"] for i in s["items"]]
        _with_progress(conn, all_items)
    nxt = next((i for i in all_items if i["position"] > 30 and not i["watched"]), None) \
        or next((i for i in all_items if not i["watched"]), None) or (all_items[0] if all_items else None)
    try:
        import video_meta
        info = video_meta.show_info(name)
    except Exception:
        info = {}
    return {"show": name, "count": d["count"], "summary": d["summary"], "seasons": d["seasons"], "next_id": nxt["id"] if nxt else None,
            "started": any(i["watched"] or i["position"] > 30 for i in all_items),
            "poster_url": info.get("poster_url"), "about": info.get("summary"), "year": info.get("year")}


class Progress(BaseModel):
    position: float | None = None
    duration: float | None = None
    watched: bool | None = None


@router.post("/progress/{item_id}")
def save_progress(item_id: int, body: Progress):
    with _conn() as conn:
        r = conn.execute("SELECT id, external_id, duration FROM media_items WHERE id = ?", (item_id,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Item not found.")
        watched = 1 if body.watched else 0
        pos = 0.0 if watched else float(body.position or 0)
        conn.execute("""INSERT INTO hub_progress(item_id, position, duration, watched, updated_at) VALUES(?, ?, ?, ?, ?)
                        ON CONFLICT(item_id) DO UPDATE SET position = excluded.position,
                          duration = COALESCE(excluded.duration, hub_progress.duration),
                          watched = CASE WHEN ? IS NULL THEN hub_progress.watched ELSE excluded.watched END,
                          updated_at = excluded.updated_at""",
                     (item_id, pos, body.duration or r["duration"], watched, _now(), body.watched))
    return {"ok": True}


# ---------------------------------------------------------------- one-press playlists ("mixes") and browsing

MIXES = [  # (key, title): offered when the library has enough for them
    ("genre:Kids", "Kids TV"),
    ("genre:Kids+bedtime", "Kids bedtime"),
    ("type:Documentary+genre:Nature", "Nature documentaries"),
    ("person:David Attenborough", "David Attenborough"),  # every programme of his, under any name (attenborough.py)
    ("genre:Science", "Science"),
    ("genre:History", "History"),
    ("genre:Space", "Space"),
    ("genre:Ocean", "Ocean"),
    ("genre:Travel", "Travel"),
    ("genre:Comedy", "Comedy"),
    ("type:Documentary", "All documentaries"),
    ("type:TV series", "TV series"),
    ("type:Film", "Films"),
]
MIN_MIX = 2


def _match(it: dict[str, Any], key: str) -> bool:
    for part in key.split("+"):
        k, _, v = part.partition(":")
        if k == "genre" and not set(categories.members(v, "video")) & set(it.get("genres") or []):
            return False
        if k == "decade" and categories.decade_of(it.get("year")) != categories.decade_of(v):
            return False
        if k == "type" and it.get("type") != v:
            return False
        if k == "bedtime" and not 0 < (it.get("duration") or 0) <= BEDTIME_EPISODE:
            return False
        if k == "person" and it.get("id") not in _person_set(v):
            return False
    return True


_PERSON: dict[str, tuple[float, set]] = {}


def _person_set(person: str) -> set:
    import time
    at, ids = _PERSON.get(person, (0.0, set()))
    if time.time() - at > 30:
        ids = set(media_hub._person_ids(person))
        _PERSON[person] = (time.time(), ids)
    return ids


BEDTIME_EPISODE = 15 * 60   # bedtime mixes: only short episodes...
BEDTIME_TOTAL = 30 * 60     # ...and stop at about half an hour


def _bedtime(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out, total = [], 0
    for i in items:
        if out and total + (i.get("duration") or 0) > BEDTIME_TOTAL + 5 * 60:
            break
        out.append(i)
        total += i.get("duration") or 0
        if total >= BEDTIME_TOTAL:
            break
    return out


def is_kids(it: dict[str, Any]) -> bool:
    return "Kids" in (it.get("genres") or [])


def _for_key(items: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    """Kids' mixes are made of kids' things; every other mix leaves them out."""
    want = "genre:Kids" in key.split("+")
    return [i for i in items if is_kids(i) == want]


def _all_videos(conn) -> list[dict[str, Any]]:
    return _on(_items(conn, "m.missing = 0 AND m.kind = 'video'", []))


@router.get("/mixes")
def mixes():
    """Ready-to-play mixes for the home screen: Kids TV, Nature documentaries… plus any big genre."""
    with _conn() as conn:
        items = _all_videos(conn)
    out, used = [], set()
    grown = [i for i in items if not is_kids(i)]
    for key, title in MIXES:
        pick = [i for i in _for_key(items, key) if _match(i, key)]
        if "bedtime" in key.split("+"):
            pick = _bedtime(pick)
        if len(pick) >= MIN_MIX:
            out.append({"key": key, "title": title, "count": len(pick), "pics": [i["thumb_url"] for i in pick[:4]]})
            used.add(key)
    genres: dict[str, int] = {}
    for i in grown:
        for g in i.get("genres") or []:
            genres[g] = genres.get(g, 0) + 1
    for g, n in sorted(genres.items(), key=lambda x: -x[1]):
        if n >= 3 and f"genre:{g}" not in used and g not in {i["type"] for i in items}:
            pick = [i for i in grown if g in (i.get("genres") or [])]
            out.append({"key": f"genre:{g}", "title": g, "count": n, "pics": [i["thumb_url"] for i in pick[:4]]})
    return {"mixes": out}


@router.get("/mix")
@media_hub.one_at_a_time
def mix(key: str = Query(..., max_length=200), limit: int = 0):
    """The videos of a mix in play order: things not yet watched first, shuffled across shows,
    but each show's episodes stay in their own order."""
    import random
    if key.startswith("person:"):
        return _person_mix(key, limit)
    limit = limit or 200
    with _conn() as conn:
        items = [i for i in _for_key(_all_videos(conn), key) if _match(i, key)]  # the TV plays most files; others are converted
        _with_progress(conn, items)
    by_show: dict[str, list] = {}
    singles = []
    for i in items:
        (by_show.setdefault(i["show"], []) if i.get("show") else singles).append(i)
    lanes = [sorted(v, key=media_hub._ep_key) for v in by_show.values()] + [[s] for s in singles]
    for lane in lanes:  # start each show at its first unwatched episode
        n = next((k for k, e in enumerate(lane) if not e["watched"]), 0)
        lane[:] = lane[n:] + lane[:n]
    random.shuffle(lanes)
    out: list[dict[str, Any]] = []
    while any(lanes) and len(out) < limit:
        for lane in lanes:
            if lane:
                out.append(lane.pop(0))
    out.sort(key=lambda i: i["watched"])  # stable: unwatched first, interleaving kept
    if "bedtime" in key.split("+"):
        out = _bedtime(out)
    return {"key": key, "items": out[:limit]}


def _person_mix(key: str, limit: int = 0) -> dict[str, Any]:
    """A person's whole channel, played through in order: programme by programme, oldest first, each one's
    episodes in order, starting at the first one not yet watched. Kids' titles are not left out here."""
    import attenborough
    with _conn() as conn:
        work = attenborough.matches(conn)
        items = [i for i in _all_videos(conn) if i["id"] in work]
        _with_progress(conn, items)
    years = {t: y for t, y, _a, _r in attenborough.WORKS}
    for i in items:
        i["programme"] = work[i["id"]]
    items.sort(key=lambda i: (years.get(i["programme"], 9999), i["programme"], i.get("show") or "", media_hub._ep_key(i)))
    n = next((k for k, e in enumerate(items) if not e["watched"]), 0)
    watched = sum(1 for i in items if i["watched"])
    left = sum(max(0, (i.get("duration") or 0) - (i.get("position") or 0)) for i in items if not i["watched"])
    return {"key": key, "items": (items[n:] + items[:n])[:limit or None], "start": n,
            "progress": {"watched": watched, "total": len(items), "seconds_left": round(left)}}


@router.get("/browse")
@media_hub.one_at_a_time
def browse():
    """Every type and genre with how much is in it, for the Browse screen."""
    with _conn() as conn:
        everything = _all_videos(conn)
    kids = [i for i in everything if is_kids(i)]
    items = [i for i in everything if not is_kids(i)]  # kids' things are counted in their own area
    types: dict[str, list] = {}
    genres: dict[str, list] = {}
    families: dict[str, list] = {}
    decades: dict[int, list] = {}
    for i in items:
        types.setdefault(i["type"], []).append(i)
        for g in i.get("genres") or []:
            genres.setdefault(g, []).append(i)
        for f_ in categories.families(i.get("genres") or [], "video"):
            families.setdefault(f_, []).append(i)
        d_ = categories.decade_of(i.get("year"))
        if d_:
            decades.setdefault(d_, []).append(i)
    f = lambda d: [{"name": k, "count": len(v), "pics": [x["thumb_url"] for x in v[:4]]} for k, v in sorted(d.items(), key=lambda kv: -len(kv[1]))]
    return {"types": f(types), "genres": [g for g in f(genres) if g["name"] not in types],
            "kids": {"name": "Kids", "count": len(kids), "pics": [x["thumb_url"] for x in kids[:4]]},
            "families": f(families),
            "decades": [{"decade": d, "name": f"{d}s", "count": len(v), "pics": [x["thumb_url"] for x in v[:4]]}
                        for d, v in sorted(decades.items(), reverse=True)]}
