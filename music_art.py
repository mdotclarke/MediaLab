"""
MediaLab music: artwork over time, and artist photos.

Artwork review
  A quiet background scout looks, a few albums at a time, for covers for albums that still have none, across
  every music source you have switched on (and TheAudioDB). It keeps the options it finds so you can work
  through them whenever you like on Library → Music → Artwork to review: pick one, skip for now, or say none
  fit. Albums it is sure about are filled in by themselves, as before.

Artist photos
  Each artist gets a photo for the Artist page: TheAudioDB's official press photo first, then Deezer, then
  Wikimedia Commons (via Wikidata, only for entries that are musicians with a MusicBrainz ID). Shown best
  first in a picker; a photo you pick yourself is never replaced.

Adds /api/music/art/... and /api/music/artist-photo/...
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

import music_hub
import music_sources as ms
from media_hub import _conn, _now

log = logging.getLogger("medialab.music_art")
router = APIRouter(prefix="/api/music", tags=["music"])
PHOTOS = music_hub.COVERS.parent / "artists"

ms.URLS.setdefault("audiodb", os.getenv("MEDIALAB_AUDIODB_URL", "https://www.theaudiodb.com/api/v1/json"))
ms.URLS.setdefault("wikidata", os.getenv("MEDIALAB_WIKIDATA_URL", "https://www.wikidata.org/w/api.php"))
ms.URLS.setdefault("commons", os.getenv("MEDIALAB_COMMONS_URL", "https://commons.wikimedia.org/wiki/Special:FilePath/"))
ms.GAP.update({"audiodb": 2.1, "wikidata": 0.5, "commons": 0.5})

SCHEMA = """
CREATE TABLE IF NOT EXISTS music_art_queue (
    album_id INTEGER PRIMARY KEY,
    state TEXT NOT NULL,              -- ready (options to look at) | none_found | skipped | none_fit | done
    candidates TEXT NOT NULL DEFAULT '[]',
    checked_at TEXT,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS music_artists (
    name_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    photo_file TEXT,
    photo_source TEXT,                -- audiodb | deezer | wikimedia | link
    picked INTEGER NOT NULL DEFAULT 0,-- you chose it: never replaced
    candidates TEXT NOT NULL DEFAULT '[]',
    bio TEXT,
    checked_at TEXT
);
"""


def ensure_schema() -> None:
    with _conn() as conn:
        conn.executescript(SCHEMA)


def audiodb_key() -> str:
    return music_hub.setting("audiodb_key", "") or "123"   # 123 is TheAudioDB's free public key


# ---------------------------------------------------------------- extra album source: TheAudioDB

def search_audiodb_albums(artist: str, album: str) -> list[dict[str, Any]]:
    if not artist or artist == "Various Artists":
        return []
    res = ms._get("audiodb", f"{ms.URLS['audiodb']}/{audiodb_key()}/searchalbum.php?" + urllib.parse.urlencode({"s": artist, "a": album}))
    out = []
    for r in (res or {}).get("album") or []:
        if not r.get("strAlbumThumb"):
            continue
        out.append({"source": "audiodb", "source_label": "TheAudioDB", "id": r.get("idAlbum"), "title": r.get("strAlbum"),
                    "artist": r.get("strArtist"), "year": ms._year(r.get("intYearReleased")), "date": r.get("intYearReleased"),
                    "genres": [g for g in [r.get("strGenre"), r.get("strStyle")] if g][:2], "track_count": None,
                    "cover_url": r["strAlbumThumb"], "thumb_url": r["strAlbumThumb"] + "/preview",
                    "link": f"https://www.theaudiodb.com/album/{r.get('idAlbum')}"})
    return out


ms.SOURCES.setdefault("audiodb", {"label": "TheAudioDB", "needs": None})
ms.PROVIDERS.setdefault("audiodb", lambda artist, album, keys: search_audiodb_albums(artist, album))


def album_options(album_id: int) -> list[dict[str, Any]]:
    with _conn() as conn:
        a = conn.execute("SELECT * FROM music_albums WHERE id = ?", (album_id,)).fetchone()
    if not a:
        return []
    srcs = music_hub.enabled_sources()
    if "audiodb" not in srcs:
        srcs = srcs + ["audiodb"]
    cands, _ = ms.candidates(a["album_artist"], a["album"], music_hub.source_keys(), srcs, a["track_count"], want_cover=True)
    labels = {k: v["label"] for k, v in ms.SOURCES.items()}
    for c in cands:
        c.setdefault("source_label", labels.get(c["source"], c["source"]))
    return cands[:24]


# ---------------------------------------------------------------- the scout (runs gently, forever)

SCOUT = {"running": False, "checked": 0, "last": None, "error": None}
BATCH = int(os.getenv("MEDIALAB_ART_SCOUT_BATCH", "12"))      # albums per round
EVERY = int(os.getenv("MEDIALAB_ART_SCOUT_MINUTES", "20")) * 60


def scout_round() -> int:
    if not music_hub.online_enabled():
        return 0
    with _conn() as conn:
        rows = [r["id"] for r in conn.execute(
            """SELECT a.id FROM music_albums a LEFT JOIN music_art_queue q ON q.album_id = a.id
               WHERE a.cover_file IS NULL AND (q.album_id IS NULL
                     OR (q.state = 'none_found' AND q.checked_at < datetime('now', '-14 days'))
                     OR (q.state = 'skipped' AND q.decided_at < datetime('now', '-30 days')))
               ORDER BY a.added_at DESC LIMIT ?""", (BATCH,))]
    n = 0
    for aid in rows:
        try:
            opts = album_options(aid)
        except Exception as e:  # offline: try again next round
            SCOUT["error"] = f"{type(e).__name__}: {str(e)[:120]}"
            break
        with _conn() as conn:
            conn.execute("INSERT INTO music_art_queue(album_id, state, candidates, checked_at) VALUES(?, ?, ?, datetime('now')) "
                         "ON CONFLICT(album_id) DO UPDATE SET state = excluded.state, candidates = excluded.candidates, checked_at = excluded.checked_at",
                         (aid, "ready" if opts else "none_found", json.dumps(opts)))
        n += 1
        SCOUT["checked"] += 1
    # artists without a photo, a few at a time
    with _conn() as conn:
        names = [r["album_artist"] for r in conn.execute(
            """SELECT DISTINCT a.album_artist FROM music_albums a LEFT JOIN music_artists m ON m.name_key = lower(a.album_artist)
               WHERE a.album_artist != 'Various Artists' AND (m.name_key IS NULL OR (m.photo_file IS NULL AND m.checked_at < datetime('now', '-14 days')))
               LIMIT ?""", (BATCH,))]
    for name in names:
        try:
            find_artist_photo(name, auto=True)
        except Exception as e:
            SCOUT["error"] = f"{type(e).__name__}: {str(e)[:120]}"
            break
    SCOUT["last"] = _now()
    return n


def _scout_loop() -> None:
    time.sleep(30)
    while True:
        try:
            SCOUT["running"] = True
            scout_round()
        except Exception:
            log.exception("Artwork scout round failed")
        finally:
            SCOUT["running"] = False
        time.sleep(EVERY)


# ---------------------------------------------------------------- artist photos

def _key(name: str) -> str:
    return (name or "").strip().lower()


def artist_photo_options(name: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    want = ms.norm(name)
    try:  # TheAudioDB: official press photos
        r = ms._get("audiodb", f"{ms.URLS['audiodb']}/{audiodb_key()}/search.php?" + urllib.parse.urlencode({"s": name}))
        for a in (r or {}).get("artists") or []:
            if ms.norm(a.get("strArtist")) != want:
                continue
            for field, label in (("strArtistThumb", "press photo"), ("strArtistWideThumb", "wide photo"), ("strArtistFanart", "fan art")):
                if a.get(field):
                    out.append({"source": "audiodb", "label": f"TheAudioDB {label}", "url": a[field], "thumb": a[field] + "/preview",
                                "bio": (a.get("strBiographyEN") or "")[:1200], "exact": True})
    except (urllib.error.URLError, OSError, ValueError):
        pass
    try:  # Deezer
        r = ms._get("deezer", f"{ms.URLS['deezer']}/search/artist?" + urllib.parse.urlencode({"q": name, "limit": 5}))
        for a in (r or {}).get("data") or []:
            pic = a.get("picture_xl") or a.get("picture_big")
            if not pic or "/artist//" in pic:   # Deezer's blank placeholder
                continue
            out.append({"source": "deezer", "label": f"Deezer ({a.get('nb_fan', 0):,} fans)", "url": pic, "thumb": a.get("picture_medium") or pic,
                        "exact": ms.norm(a.get("name")) == want, "fans": a.get("nb_fan") or 0})
    except (urllib.error.URLError, OSError, ValueError):
        pass
    try:  # Wikimedia Commons, through Wikidata entries that are musicians (have a MusicBrainz artist ID)
        r = ms._get("wikidata", ms.URLS["wikidata"] + "?" + urllib.parse.urlencode(
            {"action": "wbsearchentities", "search": name, "language": "en", "type": "item", "limit": 5, "format": "json"}))
        ids = [e["id"] for e in (r or {}).get("search") or []][:5]
        if ids:
            ents = ms._get("wikidata", ms.URLS["wikidata"] + "?" + urllib.parse.urlencode(
                {"action": "wbgetentities", "ids": "|".join(ids), "props": "claims|labels", "languages": "en", "format": "json"}))
            for eid in ids:
                e = (ents.get("entities") or {}).get(eid) or {}
                cl = e.get("claims") or {}
                if "P434" not in cl or "P18" not in cl:
                    continue
                label = ((e.get("labels") or {}).get("en") or {}).get("value")
                for c in cl["P18"][:2]:
                    f = (((c.get("mainsnak") or {}).get("datavalue") or {}).get("value"))
                    if f:
                        base = ms.URLS["commons"] + urllib.parse.quote(f.replace(" ", "_"))
                        out.append({"source": "wikimedia", "label": "Wikimedia Commons", "url": base + "?width=1000",
                                    "thumb": base + "?width=300", "exact": ms.norm(label) == want,
                                    "link": f"https://www.wikidata.org/wiki/{eid}"})
    except (urllib.error.URLError, OSError, ValueError):
        pass
    rank = {"audiodb": 0, "deezer": 1, "wikimedia": 2}
    out.sort(key=lambda c: (not c.get("exact"), rank.get(c["source"], 9), -(c.get("fans") or 0)))
    return out[:16]


def _save_photo(name: str, opt: dict[str, Any], picked: bool) -> None:
    data = ms.download(opt["url"])
    if len(data) < 500:
        raise ValueError("That picture is empty.")
    PHOTOS.mkdir(parents=True, exist_ok=True)
    fname = re.sub(r"[^a-z0-9]+", "-", _key(name)).strip("-")[:60] + f"-{opt['source']}.jpg"
    (PHOTOS / fname).write_bytes(data)
    with _conn() as conn:
        conn.execute("""INSERT INTO music_artists(name_key, name, photo_file, photo_source, picked, checked_at)
                        VALUES(?, ?, ?, ?, ?, datetime('now'))
                        ON CONFLICT(name_key) DO UPDATE SET photo_file = excluded.photo_file, photo_source = excluded.photo_source,
                        picked = excluded.picked, checked_at = excluded.checked_at""",
                     (_key(name), name, fname, opt["source"], 1 if picked else 0))


def find_artist_photo(name: str, auto: bool = False) -> list[dict[str, Any]]:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM music_artists WHERE name_key = ?", (_key(name),)).fetchone()
    opts = artist_photo_options(name)
    bio = next((o.get("bio") for o in opts if o.get("bio")), None)
    with _conn() as conn:
        conn.execute("""INSERT INTO music_artists(name_key, name, candidates, bio, checked_at) VALUES(?, ?, ?, ?, datetime('now'))
                        ON CONFLICT(name_key) DO UPDATE SET candidates = excluded.candidates, bio = COALESCE(excluded.bio, bio),
                        checked_at = excluded.checked_at""", (_key(name), name, json.dumps(opts), bio))
    if auto and not (row and (row["picked"] or row["photo_file"])):
        best = next((o for o in opts if o.get("exact") and o["source"] in ("audiodb", "deezer")), None)
        if best:
            try:
                _save_photo(name, best, picked=False)
            except (urllib.error.URLError, OSError, ValueError):
                pass
    return opts


# ---------------------------------------------------------------- API

@router.get("/art/queue")
def art_queue(limit: int = 30):
    """Albums still without a cover that have options waiting for you, newest first."""
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT a.*, q.state AS q_state, q.candidates AS q_candidates, q.checked_at AS q_checked FROM music_art_queue q
               JOIN music_albums a ON a.id = q.album_id
               WHERE q.state = 'ready' AND a.cover_file IS NULL ORDER BY a.added_at DESC LIMIT ?""", (max(1, min(limit, 200)),))]
        counts = {r["state"]: r["n"] for r in conn.execute(
            "SELECT q.state, COUNT(*) n FROM music_art_queue q JOIN music_albums a ON a.id = q.album_id "
            "WHERE a.cover_file IS NULL GROUP BY q.state")}
        no_cover = conn.execute("SELECT COUNT(*) FROM music_albums WHERE cover_file IS NULL").fetchone()[0]
    items = []
    for r in rows:
        c = json.loads(r.pop("q_candidates") or "[]")
        items.append({"album": music_hub._album_out(r), "candidates": c})
    return {"items": items, "counts": counts, "no_cover": no_cover,
            "not_checked_yet": max(0, no_cover - sum(counts.values())), "scout": dict(SCOUT)}


class Decide(BaseModel):
    action: str                     # use | skip | none_fit
    candidate: dict[str, Any] | None = None
    details: bool = False


@router.post("/art/queue/{album_id}")
def decide(album_id: int, body: Decide):
    if body.action == "use":
        if not body.candidate:
            raise HTTPException(status_code=422, detail="Pick a cover.")
        music_hub.use_candidate(album_id, music_hub.UseCandidate(candidate=body.candidate, cover=True, details=body.details))
        state = "done"
    elif body.action in ("skip", "none_fit"):
        state = "skipped" if body.action == "skip" else "none_fit"
    else:
        raise HTTPException(status_code=422, detail="Unknown choice.")
    with _conn() as conn:
        conn.execute("UPDATE music_art_queue SET state = ?, decided_at = datetime('now') WHERE album_id = ?", (state, album_id))
    return {"ok": True, "state": state}


@router.post("/art/scout")
def scout_now():
    """Look for options for the next few albums right away instead of waiting."""
    if SCOUT["running"]:
        return dict(SCOUT)
    def run() -> None:
        SCOUT["running"] = True
        try:
            scout_round()
        finally:
            SCOUT["running"] = False
    threading.Thread(target=run, daemon=True).start()
    return dict(SCOUT) | {"running": True}


@router.get("/artist-photo/{name}")
def artist_photo(name: str):
    with _conn() as conn:
        r = conn.execute("SELECT photo_file FROM music_artists WHERE name_key = ?", (_key(name),)).fetchone()
    p = PHOTOS / r["photo_file"] if r and r["photo_file"] else None
    if not p or not p.is_file():
        raise HTTPException(status_code=404, detail="No photo yet.")
    return FileResponse(p, headers={"Cache-Control": "private, max-age=86400"})


@router.get("/artist-info/{name}")
def artist_info(name: str):
    with _conn() as conn:
        r = conn.execute("SELECT * FROM music_artists WHERE name_key = ?", (_key(name),)).fetchone()
    if not r:
        return {"name": name, "photo_url": None, "bio": None, "picked": False}
    return {"name": r["name"], "photo_url": f"/api/music/artist-photo/{urllib.parse.quote(name)}?v={r['photo_file']}" if r["photo_file"] else None,
            "photo_source": r["photo_source"], "bio": r["bio"], "picked": bool(r["picked"])}


@router.get("/artist-photo-options/{name}")
def artist_photo_choices(name: str, refresh: bool = True):
    with _conn() as conn:
        r = conn.execute("SELECT candidates FROM music_artists WHERE name_key = ?", (_key(name),)).fetchone()
    opts = find_artist_photo(name) if refresh or not r else json.loads(r["candidates"] or "[]")
    return {"options": opts}


class PickPhoto(BaseModel):
    option: dict[str, Any] | None = None
    url: str | None = None


@router.post("/artist-photo/{name}")
def pick_artist_photo(name: str, body: PickPhoto):
    opt = body.option or ({"source": "link", "url": body.url} if body.url else None)
    if not opt or not re.match(r"https?://", opt.get("url") or ""):
        raise HTTPException(status_code=422, detail="Pick a photo or paste a picture link.")
    try:
        _save_photo(name, opt, picked=True)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"Couldn't fetch that picture: {e}")
    return artist_info(name)


_started = False


def start_background() -> None:
    global _started
    if _started:
        return
    _started = True
    ensure_schema()
    threading.Thread(target=_scout_loop, name="medialab-art-scout", daemon=True).start()


ensure_schema()
