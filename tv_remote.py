"""
The phone as a remote for the TV.

The TV page (/tv) checks in here and waits for commands; phones (/remote) see what the TV is playing and send
commands: play, pause, seek, skip, stop, jump to or remove something in the queue, and queue things to play
now, next or at the end of what's playing.

  GET  /api/tv/remote/tv/{tv_id}/commands?after=N   the TV waits here (up to 25 s) for commands after number N
  POST /api/tv/remote/tv/{tv_id}/state              the TV says what it's playing (open: playback state only)
  POST /api/tv/remote/tv/{tv_id}/bye                the page is closing (open)

Players are the TV view (/tv, kind "tv", with a queue) and any other MediaLab page playing something:
Library and Music (kind "page", through /app/remote-client.js). A page has no queue of its own, so a phone queueing
something there hands it over to the TV view, starting with what was playing, where it was.
Streams from screens that aren't connected (an old tab, the TV's own player) are noticed too, from their requests,
so the phone can say what's playing there and how to connect it.
  GET  /api/tv/remote/state                         phones: the TVs showing MediaLab now, and what each is playing
  POST /api/tv/remote/command                       phones: a command for a TV (needs the PIN on phones, like any change)

Nothing is stored: TVs and their queues live in memory, and a TV that stops checking in drops off after a minute.
Commands older than 30 seconds are never run, so a TV that comes back later doesn't replay them.

"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field

import tv_hub

router = APIRouter(prefix="/api/tv/remote", tags=["tv-remote"])

TV_ID = r"^[A-Za-z0-9_-]{6,40}$"
ONLINE_FOR = 40.0      # seconds since a TV last checked in for it to count as on
FORGET_AFTER = 600.0   # seconds before a TV that went away is forgotten
CMD_TTL = 30.0         # a command not picked up within this is dropped
WAIT = 25.0            # how long the TV's request waits for a command
MAX_QUEUE = 500

_tvs: dict[str, dict[str, Any]] = {}
_STARTED = time.time()
_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None


def _name_from(ua: str) -> str:
    ua = ua or ""
    for rx, name in ((r"(?i)tizen|samsung", "Samsung TV"), (r"(?i)web0s|webos|netcast", "LG TV"), (r"(?i)bravia", "Sony TV"),
                     (r"(?i)android tv|googletv|aft[bmst]", "Android TV"), (r"(?i)vidaa", "Hisense TV"), (r"(?i)philipstv", "Philips TV")):
        if re.search(rx, ua):
            return name
    if re.search(r"(?i)windows", ua):
        return "TV view on a computer"
    return "TV"


def _tv(tv_id: str, ua: str = "", ip: str = "") -> dict[str, Any]:
    with _lock:
        tv = _tvs.get(tv_id)
        if tv is None:
            tv = _tvs[tv_id] = {"id": tv_id, "name": _name_from(ua), "seen": 0.0, "waiting": 0, "seq": 0, "cmds": [],
                                "event": None, "state": {"mode": None}, "state_at": 0.0, "kind": "tv", "ip": ip}
        if ip:
            tv["ip"] = ip
        now = time.time()
        tv["seen"] = now
        for k in [k for k, t in _tvs.items() if now - t["seen"] > FORGET_AFTER and not t["waiting"]]:
            del _tvs[k]
        return tv


def _online(tv: dict[str, Any]) -> bool:
    if tv["kind"] == "page" and not tv["state"].get("mode"):
        return False   # Library and Music count only while something is loaded there
    return tv["waiting"] > 0 or time.time() - tv["seen"] < ONLINE_FOR


def _order(t: dict[str, Any]):
    return (not t["state"].get("mode"), t["kind"] != "tv", -t["seen"])


def _ip(request: Request) -> str:
    return request.client.host if request.client else ""


# ---------------------------------------------------------------- streams seen, from any screen

_STREAM = re.compile(r"^/api/(?:hub/(?:stream|play)/(\d+)|media/(\d+))$")
_streams: dict[str, dict[str, Any]] = {}
STREAM_FRESH = 120.0
_titles: dict[tuple, dict[str, Any]] = {}


_pages: dict[str, dict[str, Any]] = {}   # per address: the last MediaLab page it opened, and when it last reached the remote
_PAGE = re.compile(r"^/(?:$|tv$|remote$|library(?:/[a-z]+)?$|settings$)")


def note_request(request: Request) -> None:
    """Called for every request (medialab.py): which page each screen has open, and whether that page talks to the remote."""
    path, ip = request.url.path, _ip(request) or "?"
    if path.startswith("/api/tv/remote/tv/"):
        _pages.setdefault(ip, {})["remote_at"] = time.time()
    elif request.method == "GET" and _PAGE.match(path):
        p = _pages.setdefault(ip, {})
        p.update(page=path + (("?" + request.url.query) if request.url.query else ""), page_at=time.time(),
                 ua=(request.headers.get("user-agent") or "")[:160])


def note_stream(request: Request) -> None:
    """Called for every media request (medialab.py's playing middleware): who is streaming what."""
    m = _STREAM.match(request.url.path)
    if not m:
        return
    ip = _ip(request) or "?"
    _streams[ip] = {"ip": ip, "name": _name_from(request.headers.get("user-agent", "")), "at": time.time(),
                    "item": int(m.group(1)) if m.group(1) else None, "download": int(m.group(2)) if m.group(2) else None}


def _lookup(item: int | None, download: int | None) -> dict[str, Any] | None:
    """A library item by its id or its id in another source, as one queue entry (cached)."""
    key = (item, download)
    if key in _titles:
        return _titles[key]
    try:
        with tv_hub._conn() as conn:
            if item is None and download is not None:
                r = conn.execute("SELECT id FROM media_items WHERE external_id = ? ORDER BY id LIMIT 1", (download,)).fetchone()
                item = r["id"] if r else None
        e = _entries([item])[0] if item is not None else None
    except Exception:
        e = None
    if e:
        it = e.get("item") or {}
        e = {"id": e["id"], "kind": e["kind"], "title": it.get("title") or e.get("title") or "",
             "sub": " · ".join(str(x) for x in (it.get("show"), _ep(it)) if x) if it else e.get("sub", ""),
             "pic": it.get("thumb_url") or e.get("cover"), "duration": it.get("duration")}
    if len(_titles) > 500:
        _titles.clear()
    _titles[key] = e
    return e


def _ep(it: dict[str, Any]) -> str:
    s, e = it.get("season"), it.get("episode")
    return f"S{s} E{e}" if s is not None and e is not None else (f"Episode {e}" if e is not None else "")


def _wake(tv: dict[str, Any]) -> None:
    ev, loop = tv.get("event"), _loop
    if ev is not None and loop is not None:
        try:
            loop.call_soon_threadsafe(ev.set)
        except RuntimeError:
            pass


def _push(tv: dict[str, Any], cmd: dict[str, Any]) -> int:
    with _lock:
        tv["seq"] += 1
        cmd = dict(cmd, seq=tv["seq"], at=time.time())
        now = time.time()
        tv["cmds"] = [c for c in tv["cmds"] if now - c["at"] < CMD_TTL][-40:] + [cmd]
    _wake(tv)
    return cmd["seq"]


def _pending(tv: dict[str, Any], after: int) -> list[dict[str, Any]]:
    now = time.time()
    with _lock:
        return [{k: v for k, v in c.items() if k != "at"} for c in tv["cmds"] if c["seq"] > after and now - c["at"] < CMD_TTL]


# ---------------------------------------------------------------- the TV's side

@router.get("/tv/{tv_id}/commands")
async def wait_for_commands(request: Request, tv_id: str = Path(..., pattern=TV_ID), after: int = Query(-1, ge=-1)):
    """after=-1: just check in and learn the current number. Otherwise wait for commands numbered above `after`."""
    global _loop
    _loop = asyncio.get_running_loop()
    tv = _tv(tv_id, request.headers.get("user-agent", ""), _ip(request))
    if after < 0 or after > tv["seq"]:   # first check-in, or MediaLab restarted since: start from now
        return {"seq": tv["seq"], "cmds": []}
    ev = asyncio.Event()
    tv["event"] = ev           # set before looking, so a command sent in between still wakes us
    cmds = _pending(tv, after)
    if not cmds:
        tv["waiting"] += 1
        try:
            await asyncio.wait_for(ev.wait(), WAIT)
        except asyncio.TimeoutError:
            pass
        finally:
            tv["waiting"] -= 1
            tv["seen"] = time.time()
        cmds = _pending(tv, after)
    return {"seq": tv["seq"], "cmds": cmds}


class QueueEntry(BaseModel):
    id: int | None = None
    title: str = Field("", max_length=300)
    sub: str = Field("", max_length=300)
    pic: str | None = Field(None, max_length=300)


class TvState(BaseModel):
    page: str | None = Field(None, max_length=40)   # set by pages other than /tv: "Library", "Music"
    item_id: int | None = None                       # pages: what's loaded, from its address
    download_id: int | None = None
    title: str = Field("", max_length=300)          # pages: the page's own name for it, when it isn't a library item
    mode: Literal["video", "audio"] | None = None
    queue: list[QueueEntry] = Field(default_factory=list, max_length=MAX_QUEUE)
    index: int = 0
    position: float = 0
    duration: float = 0
    paused: bool = False
    slideshow: bool = False
    volume: float = Field(1.0, ge=0, le=1)   # the player's own volume (0 to 1), on top of the TV set's volume
    muted: bool = False


@router.post("/tv/{tv_id}/state")
def report_state(body: TvState, request: Request, tv_id: str = Path(..., pattern=TV_ID)):
    tv = _tv(tv_id, request.headers.get("user-agent", ""), _ip(request))
    st = body.model_dump()
    if st["page"]:
        tv["kind"] = "page"
        if st["mode"]:
            e = _lookup(st["item_id"], st["download_id"]) if (st["item_id"] or st["download_id"]) else None
            if e:
                st["queue"] = [{k: e[k] for k in ("id", "title", "sub", "pic")}]
                st["item_id"], st["mode"] = e["id"], e["kind"]
                if not st["duration"] and e.get("duration"):
                    st["duration"] = e["duration"]
            else:
                st["queue"] = [{"id": None, "title": st["title"] or "Playing", "sub": "", "pic": None}]
            st["index"] = 0
    if not st["mode"]:
        st.update(queue=[], index=0, position=0, duration=0, paused=False)
    tv["state"], tv["state_at"] = st, time.time()
    return {"ok": True}


@router.post("/tv/{tv_id}/bye")
def bye(tv_id: str = Path(..., pattern=TV_ID)):
    with _lock:
        tv = _tvs.pop(tv_id, None)
    if tv:
        _wake(tv)
    return {"ok": True}


# ---------------------------------------------------------------- the phone's side

@router.get("/state")
def state():
    """The TVs showing MediaLab now, the one used most recently first."""
    now = time.time()
    with _lock:
        tvs = sorted((t for t in _tvs.values() if _online(t)), key=_order)
        out = [{"id": t["id"], "name": t["name"] + (f" · {t['state']['page']}" if t["state"].get("page") else ""), "kind": t["kind"],
                "state": t["state"], "age": round(now - t["state_at"], 1) if t["state_at"] else None}
               for t in tvs]
        playing_ips = {t["ip"] for t in tvs if t["state"].get("mode")}
        seen = [dict(s) for s in _streams.values() if now - s["at"] < STREAM_FRESH and s["ip"] not in playing_ips]
    elsewhere = []
    for s in sorted(seen, key=lambda s: -s["at"]):
        e = _lookup(s["item"], s["download"])
        pg = _pages.get(s["ip"]) or {}
        elsewhere.append({"name": s["name"], "ip": s["ip"], "ago": round(now - s["at"]),
                          "title": e["title"] if e else "something", "pic": e["pic"] if e else None,
                          "page": pg.get("page"), "page_ago": round(now - pg["page_at"]) if pg.get("page_at") else None,
                          "remote_ago": round(now - pg["remote_at"]) if pg.get("remote_at") else None,
                          "since_start": round(now - _STARTED), "ua": pg.get("ua")})
    return {"tvs": out, "elsewhere": elsewhere}


class Command(BaseModel):
    action: Literal["pp", "play", "pause", "seek", "rw", "ff", "next", "prev", "stop", "jump", "remove", "move", "queue",
                    "clear", "shuffle",   # clear / shuffle: what's after the current one
                    "volume", "mute"]     # volume: to = 0..1 (the player's volume, up to the TV set's own); mute: on/off
    tv_id: str | None = Field(None, pattern=TV_ID)
    to: float | None = Field(None, ge=0)          # seek: the second to go to; move: the new place in the queue
    index: int | None = Field(None, ge=0)         # jump / remove / move: the place in the queue
    # queue: what to play, one of these
    item_ids: list[int] | None = Field(None, max_length=MAX_QUEUE)
    mix: str | None = Field(None, max_length=200)
    playlist: str | None = Field(None, max_length=200)
    album: int | None = None
    artist: str | None = Field(None, max_length=300)   # every song by them: albums oldest first, then loose songs
    shuffle: bool = False
    start: int = Field(0, ge=0)                   # queue + now: which one to start with
    where: Literal["now", "next", "end"] = "end"
    label: str = Field("", max_length=120)       # e.g. the mix's name, shown under the title on the TV


def _cover_urls(conn, album_ids: set[int]) -> dict[int, str]:
    if not album_ids:
        return {}
    q = ",".join("?" * len(album_ids))
    out = {}
    for r in conn.execute(f"SELECT id, cover_file FROM music_albums WHERE id IN ({q})", list(album_ids)):
        if r["cover_file"]:
            out[r["id"]] = f"/api/music/cover/{r['id']}?v=" + re.sub(r"\W", "", str(r["cover_file"]))
    return out


def _entries(ids: list[int]) -> list[dict[str, Any]]:
    """Library items by id, in the order given, as the TV's queue wants them: videos with where you stopped,
    songs with their album cover. Things on an unplugged drive are left out."""
    ids = [i for i in dict.fromkeys(ids)][:MAX_QUEUE]
    if not ids:
        return []
    with tv_hub._conn() as conn:
        q = ",".join("?" * len(ids))
        found = {r["id"]: r for r in tv_hub._items(conn, f"m.missing = 0 AND m.id IN ({q})", ids, "m.id")}
        items = tv_hub._on([found[i] for i in ids if i in found])
        tv_hub._with_progress(conn, [i for i in items if i.get("kind") == "video"])
        try:
            covers = _cover_urls(conn, {i["album_id"] for i in items if i.get("kind") == "audio" and i.get("album_id")})
        except Exception:
            covers = {}
    out = []
    for it in items:
        if it.get("kind") == "audio":
            out.append({"id": it["id"], "kind": "audio", "title": it.get("title") or "",
                        "sub": " · ".join(x for x in (it.get("artist"), it.get("album")) if x),
                        "url": it["stream_url"], "cover": covers.get(it.get("album_id"))})
        else:
            out.append({"id": it["id"], "kind": "video", "item": it})
    return out


def _what(body: Command) -> list[dict[str, Any]]:
    if body.mix:
        d = tv_hub.mix(key=body.mix, limit=MAX_QUEUE)
        return [{"id": i["id"], "kind": "video", "item": i} for i in d["items"]]
    if body.playlist:
        import music_playlists
        p = music_playlists.playlist(body.playlist)
        return _entries([t["id"] for t in p["tracks"] if t.get("online") is not False])
    if body.album is not None:
        import music_hub
        return _entries([t["id"] for t in music_hub.album(body.album)["tracks"]])
    if body.artist:
        with tv_hub._conn() as conn:
            ids = [r[0] for r in conn.execute(
                """SELECT m.id FROM media_items m LEFT JOIN music_albums a ON a.id = m.album_id
                   WHERE m.kind = 'audio' AND m.missing = 0 AND (a.album_artist = ? OR (m.album_id IS NULL AND m.artist = ?))
                   ORDER BY m.album_id IS NULL, a.year, a.id, COALESCE(m.disc, 1), m.track IS NULL, m.track, m.title""",
                (body.artist, body.artist))]
        return _entries(ids)
    return _entries(body.item_ids or [])


def _pick_tv(tv_id: str | None) -> dict[str, Any]:
    with _lock:
        if tv_id:
            tv = _tvs.get(tv_id)
        else:
            live = sorted((t for t in _tvs.values() if _online(t)), key=_order)
            tv = live[0] if live else None
    if not tv or not _online(tv):
        raise HTTPException(status_code=409, detail="The TV isn't showing MediaLab. Open MediaLab on the TV first.")
    return tv


@router.post("/command")
def command(body: Command):
    tv = _pick_tv(body.tv_id)
    st = tv["state"]
    cmd: dict[str, Any] = {"action": body.action}
    if body.action in ("jump", "remove", "move"):
        if tv["kind"] == "page":
            raise HTTPException(status_code=409, detail="That screen has no queue. Add something to it to start one.")
        if body.index is None:
            raise HTTPException(status_code=400, detail="Say which one in the queue.")
        cmd["index"] = body.index
        if body.action == "move":
            if body.to is None:
                raise HTTPException(status_code=400, detail="Say where to move it.")
            cmd["to"] = int(body.to)
    elif body.action == "volume":
        if body.to is None:
            raise HTTPException(status_code=400, detail="Say how loud (0 to 1).")
        cmd["to"] = max(0.0, min(1.0, float(body.to)))
    elif body.action == "seek":
        if body.to is None:
            raise HTTPException(status_code=400, detail="Say where to go.")
        cmd["to"] = body.to
    elif body.action in ("clear", "shuffle"):
        if tv["kind"] == "page" or not st.get("mode"):
            raise HTTPException(status_code=409, detail="There is no queue on the TV to change.")
    elif body.action == "queue":
        entries = _what(body)
        if body.shuffle and len(entries) > 1:
            import random
            random.shuffle(entries)
            body.start = 0
        if not entries:
            raise HTTPException(status_code=404, detail="Nothing there can play right now (its drive may be unplugged).")
        kinds = {e["kind"] for e in entries}
        if len(kinds) > 1:
            raise HTTPException(status_code=400, detail="Queue videos or music, not both at once.")
        kind = kinds.pop()
        where = body.where if st.get("mode") else "now"
        if where != "now" and st.get("mode") != kind:
            what = "music" if st.get("mode") == "audio" else "a video"
            raise HTTPException(status_code=409, detail=f"The TV is playing {what}. Use Play now to switch.")
        start = min(body.start, len(entries) - 1)
        if tv["kind"] == "page":
            # Library and Music have no queue: hand over to the TV view, keeping what's on, where it was
            cur = _entries([st["item_id"]]) if where != "now" and st.get("item_id") else []
            if cur:
                if cur[0]["kind"] == "video":
                    cur[0]["item"]["position"], cur[0]["item"]["watched"] = float(st.get("position") or 0), False
                entries, start, where = cur + entries, 0, "now"
            cmd["handover"] = True
            where = "now"
        cmd.update(kind=kind, where=where, items=entries, start=start, label=body.label)
    elif not st.get("mode") and not st.get("slideshow"):
        raise HTTPException(status_code=409, detail="Nothing is playing on the TV.")
    seq = _push(tv, cmd)
    n = len(cmd.get("items") or [])
    return {"ok": True, "seq": seq, "tv": tv["name"], "count": n, "where": cmd.get("where")}
