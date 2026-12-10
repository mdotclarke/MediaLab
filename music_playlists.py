"""
MediaLab music: playlists.

Made for you (they update by themselves as the library grows):
  - one per genre with enough songs: Drum & Bass, Reggae, Jazz… (genre names tidied: DnB, D&B → Drum & Bass)
  - by decade: 1970s, 1980s…
  - Recently added, Most played, Not played in a while, Mellow mix, Upbeat mix, Shuffle everything
  - Similar to <artist>: your songs by artists Deezer lists as related to the ones you play most

Your own: save any of the above (keep it updating, or keep today's songs as they are), or build one from
albums and songs. Rename, reorder, take songs out, delete.

Adds /api/music/playlists and /api/music/played.
"""

from __future__ import annotations

import json
import random
import re
import threading
import urllib.error
import urllib.parse
from collections import Counter, defaultdict
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import music_sources as ms
from media_hub import _conn, _now

router = APIRouter(prefix="/api/music", tags=["music"])

SCHEMA = """
CREATE TABLE IF NOT EXISTS music_playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    rule TEXT,                       -- a made-for-you playlist id, when it keeps updating
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS music_playlist_items (
    playlist_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (playlist_id, item_id)
);
CREATE TABLE IF NOT EXISTS music_plays (
    item_id INTEGER PRIMARY KEY,
    plays INTEGER NOT NULL DEFAULT 0,
    last_played TEXT
);
CREATE TABLE IF NOT EXISTS music_related (
    artist_key TEXT PRIMARY KEY,
    related TEXT NOT NULL DEFAULT '[]',
    checked_at TEXT
);
"""

MIN_GENRE = 8      # songs a genre needs before it gets a playlist
MIN_DECADE = 10
ALIASES = {
    "dnb": "Drum & Bass", "d&b": "Drum & Bass", "d and b": "Drum & Bass", "drum and bass": "Drum & Bass",
    "drum n bass": "Drum & Bass", "drum'n'bass": "Drum & Bass", "drum & bass": "Drum & Bass", "jungle": "Drum & Bass",
    "liquid funk": "Drum & Bass", "neurofunk": "Drum & Bass",
    "roots reggae": "Reggae", "reggae": "Reggae", "dancehall": "Reggae", "dub": "Dub", "lovers rock": "Reggae", "ska": "Ska",
    "hip hop": "Hip-Hop", "hip-hop": "Hip-Hop", "rap": "Hip-Hop", "hiphop": "Hip-Hop",
    "r&b": "R&B", "rnb": "R&B", "rhythm and blues": "R&B", "soul": "Soul", "neo soul": "Soul", "funk": "Funk",
    "electronic": "Electronic", "electronica": "Electronic", "electro": "Electronic", "idm": "Electronic",
    "house": "House", "deep house": "House", "techno": "Techno", "trance": "Trance", "dubstep": "Dubstep", "garage": "UK Garage",
    "uk garage": "UK Garage", "2-step": "UK Garage", "breakbeat": "Breakbeat", "downtempo": "Downtempo", "trip hop": "Trip-Hop",
    "trip-hop": "Trip-Hop", "chillout": "Chill", "chill": "Chill", "lo-fi": "Lo-fi", "lofi": "Lo-fi", "ambient": "Ambient",
    "rock": "Rock", "classic rock": "Rock", "alternative": "Alternative", "alternative rock": "Alternative", "indie": "Indie",
    "indie rock": "Indie", "punk": "Punk", "metal": "Metal", "heavy metal": "Metal", "psychedelic rock": "Psychedelic",
    "psychedelic": "Psychedelic", "pop": "Pop", "jazz": "Jazz", "blues": "Blues", "classical": "Classical", "folk": "Folk",
    "country": "Country", "afrobeat": "Afrobeat", "afrobeats": "Afrobeats", "latin": "Latin", "world": "World", "disco": "Disco",
    "soundtrack": "Soundtrack", "film score": "Soundtrack",
}
MELLOW = {"Ambient", "Chill", "Downtempo", "Lo-fi", "Jazz", "Soul", "Folk", "Classical", "Trip-Hop", "Blues", "Dub"}
UPBEAT = {"Drum & Bass", "House", "Techno", "Disco", "Funk", "UK Garage", "Breakbeat", "Dubstep", "Afrobeats", "Afrobeat", "Trance", "Punk"}


def ensure_schema() -> None:
    with _conn() as conn:
        conn.executescript(SCHEMA)


def canon_genre(g: str) -> str:
    k = re.sub(r"\s+", " ", (g or "").strip().lower())
    return ALIASES.get(k) or ALIASES.get(k.replace("-", " ")) or (g or "").strip().title()


def _tracks(conn, where: str = "1=1", args: tuple = (), order: str = "m.artist, m.album, m.disc, m.track") -> list[dict[str, Any]]:
    rows = conn.execute(
        f"""SELECT m.id, m.title, m.artist, m.album, m.album_id, m.duration, m.genres, m.year, m.added_at, m.browser_ok,
                   a.genres AS album_genres, a.year AS album_year, a.cover_file, a.album_artist,
                   COALESCE(p.plays, 0) AS plays, p.last_played, COALESCE(s.online, 1) AS online
            FROM media_items m LEFT JOIN music_albums a ON a.id = m.album_id LEFT JOIN music_plays p ON p.item_id = m.id
                 LEFT JOIN media_sources s ON s.id = m.source_id
            WHERE m.kind = 'audio' AND m.type = 'Music' AND m.missing = 0 AND ({where}) ORDER BY {order}""", args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["online"] = bool(d["online"])  # False when the song's drive is unplugged
        gs = json.loads(d.pop("genres") or "[]") + json.loads(d.pop("album_genres") or "[]")
        d["genres"] = sorted({canon_genre(g) for g in gs if g})
        d["year"] = d.get("year") or d.pop("album_year", None)
        d.pop("album_year", None)
        d["stream_url"] = f"/api/hub/stream/{d['id']}"
        d["cover_url"] = f"/api/music/cover/{d['album_id']}" if d.get("cover_file") and d.get("album_id") else None
        out.append(d)
    return out


def _covers(tracks: list[dict[str, Any]]) -> list[str]:
    seen, out = set(), []
    for t in tracks:
        if t.get("cover_url") and t["album_id"] not in seen:
            seen.add(t["album_id"])
            out.append(t["cover_url"])
        if len(out) == 4:
            break
    return out


def made_for_you(conn) -> list[dict[str, Any]]:
    """Every made-for-you playlist and its songs."""
    allt = [t for t in _tracks(conn) if t["online"]]  # mixes only use songs that can play now
    if not allt:
        return []
    lists: list[dict[str, Any]] = []

    def add(pid, name, desc, tracks, group):
        if tracks:
            lists.append({"id": pid, "name": name, "description": desc, "group": group, "tracks": tracks})

    by_genre: dict[str, list] = defaultdict(list)
    for t in allt:
        for g in t["genres"]:
            by_genre[g].append(t)
    for g, ts in sorted(by_genre.items(), key=lambda kv: -len(kv[1])):
        if len(ts) >= MIN_GENRE:
            add(f"genre:{g}", g, f"Every {g} song you have", ts, "Genres")
    by_dec: dict[int, list] = defaultdict(list)
    for t in allt:
        if t.get("year"):
            by_dec[(int(t["year"]) // 10) * 10].append(t)
    for d, ts in sorted(by_dec.items()):
        if len(ts) >= MIN_DECADE:
            add(f"decade:{d}", f"The {d}s", f"Songs released in the {d}s", ts, "Decades")
    recent = sorted(allt, key=lambda t: t.get("added_at") or "", reverse=True)[:100]
    add("recent", "Recently added", "The newest 100 songs in your library", recent, "For you")
    played = sorted([t for t in allt if t["plays"]], key=lambda t: (-t["plays"], t.get("last_played") or ""))[:100]
    add("most-played", "Most played", "Your 100 most played songs", played, "For you")
    if played:
        cold = [t for t in allt if not t["plays"] or (t.get("last_played") or "") < _months_ago(6)]
        random.Random(_now()[:10]).shuffle(cold)  # a fresh pick each day
        add("rediscover", "Not played in a while", "Songs you haven't played for six months or more, new picks daily", cold[:80], "For you")
    mellow = [t for t in allt if MELLOW & set(t["genres"])]
    upbeat = [t for t in allt if UPBEAT & set(t["genres"])]
    add("mellow", "Mellow mix", "Ambient, chill, downtempo, jazz, soul and folk", _shuffled(mellow), "Moods")
    add("upbeat", "Upbeat mix", "Drum & bass, house, techno, disco, funk and garage", _shuffled(upbeat), "Moods")
    # similar artists: your songs by artists related to the ones you play (or have) most
    top = Counter(t.get("album_artist") or t.get("artist") for t in (played or allt) if (t.get("album_artist") or t.get("artist")))
    have = defaultdict(list)
    for t in allt:
        for who in {t.get("artist"), t.get("album_artist")}:
            if who:
                have[who.lower()].append(t)
    for artist, _ in top.most_common(6):
        r = conn.execute("SELECT related FROM music_related WHERE artist_key = ?", (artist.lower(),)).fetchone()
        rel = json.loads(r["related"]) if r else []
        ts = [t for name in rel for t in have.get(name.lower(), [])]
        if ts:
            ts = have.get(artist.lower(), [])[:15] + ts
            add(f"similar:{artist}", f"Similar to {artist}", f"{artist} and related artists in your library", _shuffled(ts, keep_first=0), "Similar artists")
    add("all", "Shuffle everything", "Your whole music library, shuffled", _shuffled(allt), "For you")
    return lists


def _months_ago(n: int) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=30 * n)).isoformat()


def _shuffled(ts: list, keep_first: int = 0) -> list:
    ts = list(ts)
    rest = ts[keep_first:]
    random.Random(_now()[:13]).shuffle(rest)  # stable for an hour, so the list doesn't jump while you browse
    return ts[:keep_first] + rest


def _summary(p: dict[str, Any]) -> dict[str, Any]:
    ts = p["tracks"]
    return {"id": p["id"], "name": p["name"], "description": p.get("description"), "group": p.get("group"),
            "count": len(ts), "duration": sum(t.get("duration") or 0 for t in ts), "covers": _covers(ts)}


def _mine(conn, pid: int) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM music_playlists WHERE id = ?", (pid,)).fetchone()
    if not r:
        return None
    p = dict(r)
    if p["rule"]:
        made = {x["id"]: x for x in made_for_you(conn)}
        tracks = made.get(p["rule"], {}).get("tracks", [])
    else:
        ids = [x["item_id"] for x in conn.execute("SELECT item_id FROM music_playlist_items WHERE playlist_id = ? ORDER BY position", (pid,))]
        pos = {i: n for n, i in enumerate(ids)}
        tracks = sorted(_tracks(conn, f"m.id IN ({','.join('?' * len(ids))})", tuple(ids)) if ids else [], key=lambda t: pos[t["id"]])
    offline = sum(1 for t in tracks if not t["online"])
    return {"id": f"mine:{pid}", "pid": pid, "offline": offline, "name": p["name"], "description": "Keeps updating" if p["rule"] else "Your playlist",
            "group": "Yours", "tracks": tracks, "keeps_updating": bool(p["rule"]), "editable": not p["rule"]}


# ---------------------------------------------------------------- similar artists (Deezer, cached, filled gently)

def refresh_related(limit: int = 6) -> None:
    with _conn() as conn:
        tops = [r["who"] for r in conn.execute(
            """SELECT COALESCE(a.album_artist, m.artist) who, COUNT(*) n FROM media_items m LEFT JOIN music_albums a ON a.id = m.album_id
               LEFT JOIN music_plays p ON p.item_id = m.id LEFT JOIN music_related r ON r.artist_key = lower(COALESCE(a.album_artist, m.artist))
               WHERE m.kind = 'audio' AND m.type = 'Music' AND COALESCE(a.album_artist, m.artist) IS NOT NULL
                 AND COALESCE(a.album_artist, m.artist) != 'Various Artists'
                 AND (r.artist_key IS NULL OR r.checked_at < datetime('now', '-30 days'))
               GROUP BY who ORDER BY SUM(COALESCE(p.plays, 0)) DESC, n DESC LIMIT ?""", (limit,))]
    for who in tops:
        try:
            s = ms._get("deezer", f"{ms.URLS['deezer']}/search/artist?" + urllib.parse.urlencode({"q": who, "limit": 3}))
            hit = next((a for a in s.get("data") or [] if ms.norm(a.get("name")) == ms.norm(who)), None)
            rel = []
            if hit:
                r = ms._get("deezer", f"{ms.URLS['deezer']}/artist/{hit['id']}/related?limit=40")
                rel = [a.get("name") for a in r.get("data") or [] if a.get("name")]
        except (urllib.error.URLError, OSError, ValueError):
            return
        with _conn() as conn:
            conn.execute("INSERT INTO music_related(artist_key, related, checked_at) VALUES(?, ?, datetime('now')) "
                         "ON CONFLICT(artist_key) DO UPDATE SET related = excluded.related, checked_at = excluded.checked_at",
                         (who.lower(), json.dumps(rel)))


# ---------------------------------------------------------------- API

@router.get("/playlists")
def playlists():
    with _conn() as conn:
        made = [_summary(p) for p in made_for_you(conn)]
        mine = [_summary(m) for m in (_mine(conn, r["id"]) for r in conn.execute("SELECT id FROM music_playlists ORDER BY name COLLATE NOCASE")) if m]
    return {"mine": mine, "made_for_you": made}


@router.get("/playlists/{pid:path}")
def playlist(pid: str):
    with _conn() as conn:
        if pid.startswith("mine:"):
            p = _mine(conn, int(pid.split(":", 1)[1]))
        else:
            p = next((x for x in made_for_you(conn) if x["id"] == pid), None)
    if not p:
        raise HTTPException(status_code=404, detail="That playlist is empty or gone.")
    return _summary(p) | {"tracks": p["tracks"], "keeps_updating": p.get("keeps_updating", True),
                          "editable": p.get("editable", False), "pid": p.get("pid"), "offline": p.get("offline", 0)}


class NewPlaylist(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    from_id: str | None = None        # a made-for-you id to save
    keep_updating: bool = True        # save the rule, or today's songs
    item_ids: list[int] | None = None
    album_id: int | None = None


@router.post("/playlists", status_code=201)
def create_playlist(body: NewPlaylist):
    now = _now()
    with _conn() as conn:
        rule = body.from_id if (body.from_id and body.keep_updating and not body.from_id.startswith("mine:")) else None
        cur = conn.execute("INSERT INTO music_playlists(name, rule, created_at, updated_at) VALUES(?, ?, ?, ?)",
                           (body.name.strip(), rule, now, now))
        pid = cur.lastrowid
        ids: list[int] = []
        if not rule:
            if body.from_id:
                src = playlist(body.from_id)
                ids = [t["id"] for t in src["tracks"]]
            ids += list(body.item_ids or [])
            if body.album_id:
                ids += [r["id"] for r in conn.execute("SELECT id FROM media_items WHERE album_id = ? ORDER BY disc, track", (body.album_id,))]
            ids = list(dict.fromkeys(ids))
            conn.executemany("INSERT INTO music_playlist_items(playlist_id, item_id, position) VALUES(?, ?, ?)",
                             [(pid, i, n) for n, i in enumerate(ids)])
    return playlist(f"mine:{pid}")


class EditPlaylist(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    item_ids: list[int] | None = None     # the full list, in order (to reorder or take songs out)


@router.patch("/playlists/mine:{pid}")
def edit_playlist(pid: int, body: EditPlaylist):
    with _conn() as conn:
        r = conn.execute("SELECT * FROM music_playlists WHERE id = ?", (pid,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Playlist not found.")
        if body.name:
            conn.execute("UPDATE music_playlists SET name = ?, updated_at = ? WHERE id = ?", (body.name.strip(), _now(), pid))
        if body.item_ids is not None:
            if r["rule"]:  # editing songs of an updating playlist turns it into a fixed one
                conn.execute("UPDATE music_playlists SET rule = NULL WHERE id = ?", (pid,))
            conn.execute("DELETE FROM music_playlist_items WHERE playlist_id = ?", (pid,))
            conn.executemany("INSERT INTO music_playlist_items(playlist_id, item_id, position) VALUES(?, ?, ?)",
                             [(pid, i, n) for n, i in enumerate(dict.fromkeys(body.item_ids))])
    return playlist(f"mine:{pid}")


class AddItems(BaseModel):
    item_ids: list[int] | None = None
    album_id: int | None = None


@router.post("/playlists/mine:{pid}/add")
def add_to_playlist(pid: int, body: AddItems):
    with _conn() as conn:
        r = conn.execute("SELECT * FROM music_playlists WHERE id = ?", (pid,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Playlist not found.")
        cur = [x["item_id"] for x in conn.execute("SELECT item_id FROM music_playlist_items WHERE playlist_id = ? ORDER BY position", (pid,))]
        if r["rule"]:
            cur = [t["id"] for t in playlist(f"mine:{pid}")["tracks"]]
            conn.execute("UPDATE music_playlists SET rule = NULL WHERE id = ?", (pid,))
        new = list(body.item_ids or [])
        if body.album_id:
            new += [x["id"] for x in conn.execute("SELECT id FROM media_items WHERE album_id = ? ORDER BY disc, track", (body.album_id,))]
        ids = list(dict.fromkeys(cur + new))
        conn.execute("DELETE FROM music_playlist_items WHERE playlist_id = ?", (pid,))
        conn.executemany("INSERT INTO music_playlist_items(playlist_id, item_id, position) VALUES(?, ?, ?)",
                         [(pid, i, n) for n, i in enumerate(ids)])
        conn.execute("UPDATE music_playlists SET updated_at = ? WHERE id = ?", (_now(), pid))
    return playlist(f"mine:{pid}")


@router.delete("/playlists/mine:{pid}")
def delete_playlist(pid: int):
    with _conn() as conn:
        conn.execute("DELETE FROM music_playlist_items WHERE playlist_id = ?", (pid,))
        conn.execute("DELETE FROM music_playlists WHERE id = ?", (pid,))
    return {"ok": True}


@router.post("/played/{item_id}")
def played(item_id: int):
    """The player calls this once a song has played for 30 seconds (or to the end)."""
    with _conn() as conn:
        conn.execute("INSERT INTO music_plays(item_id, plays, last_played) VALUES(?, 1, ?) "
                     "ON CONFLICT(item_id) DO UPDATE SET plays = plays + 1, last_played = excluded.last_played", (item_id, _now()))
    return {"ok": True}


_started = False


def start_background() -> None:
    global _started
    if _started:
        return
    _started = True
    ensure_schema()

    def loop() -> None:
        import time
        time.sleep(60)
        while True:
            try:
                refresh_related()
            except Exception:
                pass
            time.sleep(6 * 3600)
    threading.Thread(target=loop, name="medialab-related", daemon=True).start()


ensure_schema()
