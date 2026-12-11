"""
MediaLab music: albums and artists built from the music on your drives.

Reads every tag the files carry (artist, album artist, album, track, disc, year, genre, embedded cover)
and the folder names when tags are missing. Albums then get filled in from the internet where something
is missing: release year, genres and cover art from MusicBrainz and the Cover Art Archive (both free,
no account or key). Covers already in the album folder or inside the files are always used first.
Online lookup can be switched off in Settings; edits you make yourself are never overwritten.

Adds /api/music.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import media_hub
from media_hub import _conn, _now, CACHE_DIR
import music_sources

log = logging.getLogger("medialab.music")
router = APIRouter(prefix="/api/music", tags=["music"])

COVERS = CACHE_DIR / "covers"
COVER_NAMES = ("cover", "folder", "front", "albumart", "album", "albumartlarge", "albumartsmall", "artwork", "scan", "jacket")
PNG_MAGIC = b"\x89PNG"
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
VARIOUS = "Various Artists"

SCHEMA = """
CREATE TABLE IF NOT EXISTS music_albums (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    album_key TEXT NOT NULL UNIQUE,     -- normalised "album artist|album"
    album TEXT NOT NULL,
    album_artist TEXT NOT NULL,
    year INTEGER,
    release_date TEXT,
    genres TEXT NOT NULL DEFAULT '[]',
    track_count INTEGER NOT NULL DEFAULT 0,
    disc_count INTEGER NOT NULL DEFAULT 1,
    duration REAL,
    folder TEXT,                        -- source_id:folder of the first track, for folder covers
    mb_release_id TEXT,
    mb_group_id TEXT,
    cover_file TEXT,                    -- file name in hub_cache/covers, or a path on the drive
    cover_source TEXT,                  -- folder | embedded | online | none
    lookup_state TEXT NOT NULL DEFAULT 'pending',  -- pending | found | not_found | error | skipped
    lookup_note TEXT,
    looked_up_at TEXT,
    cover_from TEXT,                    -- which online source the cover came from
    user_locked INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS music_albums_artist ON music_albums(album_artist);
CREATE TABLE IF NOT EXISTS hub_settings (key TEXT PRIMARY KEY, value TEXT);
"""


def ensure_schema() -> None:
    with _conn() as conn:
        conn.executescript(SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(media_items)")}
        if "album_id" not in cols:
            conn.execute("ALTER TABLE media_items ADD COLUMN album_id INTEGER")
        acols = {r["name"] for r in conn.execute("PRAGMA table_info(music_albums)")}
        if "cover_from" not in acols:
            conn.execute("ALTER TABLE music_albums ADD COLUMN cover_from TEXT")


def setting(key: str, default: str) -> str:
    with _conn() as conn:
        r = conn.execute("SELECT value FROM hub_settings WHERE key = ?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(key: str, value: str) -> None:
    with _conn() as conn:
        conn.execute("INSERT INTO hub_settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, value))


def online_enabled() -> bool:
    return setting("music_online", "1") == "1"


# ---------------------------------------------------------------- grouping tracks into albums

def norm(s: str | None) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\s*[\(\[](?:disc|cd|disk)\s*\d+[\)\]]", "", s)
    s = re.sub(r"^the\s+|&", lambda m: "" if m.group().startswith("the") else "and", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def sort_name(name: str) -> str:
    return re.sub(r"(?i)^(the|a|an)\s+", "", name or "").lower()


def _album_folder(rel: str) -> str:
    parent = PurePosixPath(rel).parent
    if re.fullmatch(r"(?i)(?:cd|disc|disk)\s*\d+", parent.name or ""):
        parent = parent.parent
    return str(parent)


def rebuild_albums() -> dict[str, int]:
    """Group music tracks into albums. Runs after every scan; cheap enough for 100 GB of music."""
    ensure_schema()
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, source_id, rel_path, title, artist, album, album_artist, track, disc, year, genres, duration, has_art "
            "FROM media_items WHERE kind = 'audio' AND type = 'Music' AND missing = 0")]
        # 1) a folder + album name is one album, even when every track has a different artist (compilations)
        groups: dict[tuple, list[dict]] = defaultdict(list)
        for r in rows:
            if not (r.get("album") or "").strip():
                continue
            groups[(r["source_id"], _album_folder(r["rel_path"] or ""), norm(r["album"]))].append(r)
        # 2) then the same album artist + album across folders or drives is one album (CD1/CD2 folders, two copies)
        albums: dict[str, dict[str, Any]] = {}
        for (sid, folder, _), tracks in groups.items():
            aa = Counter((t.get("album_artist") or t.get("artist") or "").strip() for t in tracks)
            top, n = aa.most_common(1)[0]
            if not top or (len(aa) > 2 and n / len(tracks) < 0.5):
                top = VARIOUS
            album_name = Counter(t["album"].strip() for t in tracks).most_common(1)[0][0]
            key = f"{norm(top)}|{norm(album_name)}"
            a = albums.setdefault(key, {"album": album_name, "album_artist": top, "tracks": [], "folder": f"{sid}:{folder}"})
            a["tracks"].extend(tracks)
        seen_ids: set[int] = set()
        now = _now()
        for key, a in albums.items():
            tracks = a["tracks"]
            years = Counter(t["year"] for t in tracks if t.get("year"))
            genres = Counter(g for t in tracks for g in json.loads(t.get("genres") or "[]"))
            discs = {t.get("disc") or 1 for t in tracks}
            vals = {"album": a["album"], "album_artist": a["album_artist"],
                    "year": years.most_common(1)[0][0] if years else None,
                    "genres": json.dumps([g for g, _ in genres.most_common(4)]),
                    "track_count": len(tracks), "disc_count": max(len(discs), max(discs)),
                    "duration": sum(t.get("duration") or 0 for t in tracks) or None,
                    "folder": a["folder"], "updated_at": now}
            row = conn.execute("SELECT * FROM music_albums WHERE album_key = ?", (key,)).fetchone()
            if row:
                if row["user_locked"]:
                    for k in ("album", "album_artist", "year", "genres"):
                        vals.pop(k)
                else:  # keep what the internet filled in when the files say nothing
                    if not vals["year"] and row["year"]:
                        vals.pop("year")
                    if vals["genres"] == "[]" and row["genres"] != "[]":
                        vals.pop("genres")
                conn.execute(f"UPDATE music_albums SET {', '.join(k + ' = ?' for k in vals)} WHERE id = ?",
                             (*vals.values(), row["id"]))
                album_id = row["id"]
            else:
                vals.update(album_key=key, added_at=now)
                cur = conn.execute(f"INSERT INTO music_albums ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})",
                                   tuple(vals.values()))
                album_id = cur.lastrowid
            seen_ids.add(album_id)
            conn.executemany("UPDATE media_items SET album_id = ? WHERE id = ?", [(album_id, t["id"]) for t in tracks])
        loose = [r["id"] for r in rows if not (r.get("album") or "").strip()]
        conn.executemany("UPDATE media_items SET album_id = NULL WHERE id = ?", [(i,) for i in loose])
        gone = [r["id"] for r in conn.execute("SELECT id FROM music_albums") if r["id"] not in seen_ids]
        for gid in gone:  # albums whose drive is unplugged stay listed until their tracks are removed
            if not conn.execute("SELECT 1 FROM media_items WHERE album_id = ? LIMIT 1", (gid,)).fetchone():
                conn.execute("DELETE FROM music_albums WHERE id = ?", (gid,))
    for album_id in seen_ids:
        _local_cover(album_id)
    kick_lookups()
    return {"albums": len(seen_ids), "loose_tracks": len(loose)}


# ---------------------------------------------------------------- covers

def _source_root(source_id: int) -> Path | None:
    with _conn() as conn:
        r = conn.execute("SELECT path FROM media_sources WHERE id = ?", (source_id,)).fetchone()
    return Path(r["path"]) if r else None


def _local_cover(album_id: int) -> None:
    """Folder image first (cover.jpg, folder.jpg …), then a cover embedded in a track."""
    with _conn() as conn:
        a = conn.execute("SELECT * FROM music_albums WHERE id = ?", (album_id,)).fetchone()
        if not a or (a["cover_source"] in ("folder", "embedded", "user") and _cover_path(dict(a))):
            return
    sid, _, folder = (a["folder"] or "").partition(":")
    root = _source_root(int(sid)) if sid.isdigit() else None
    if root and root.is_dir():
        d = root / folder
        try:
            imgs = [p for p in d.iterdir() if p.suffix.lower() in IMAGE_EXTS and p.is_file()] if d.is_dir() else []
        except OSError:
            imgs = []
        pick = next((p for name in COVER_NAMES for p in imgs if p.stem.lower().startswith(name)), None)
        if not pick and len(imgs) == 1:
            pick = imgs[0]
        if pick:
            _set_cover(album_id, str(pick), "folder")
            return
    with _conn() as conn:
        t = conn.execute("SELECT id FROM media_items WHERE album_id = ? AND has_art = 1 ORDER BY disc, track LIMIT 1",
                         (album_id,)).fetchone()
    if t:
        out = COVERS / f"album-{album_id}.jpg"
        if _extract_embedded(t["id"], out):
            _set_cover(album_id, out.name, "embedded")
            return
    with _conn() as conn:
        conn.execute("UPDATE music_albums SET cover_source = COALESCE(NULLIF(cover_source, 'none'), 'none') "
                     "WHERE id = ? AND cover_file IS NULL", (album_id,))


def _extract_embedded(item_id: int, out: Path) -> bool:
    ff = shutil.which("ffmpeg")
    if not ff:
        return False
    try:
        _, src = media_hub._item_path(item_id)
    except HTTPException:
        return False
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run([ff, "-v", "error", "-y", "-i", str(src), "-an", "-frames:v", "1", "-vf", "scale='min(600,iw)':-2", str(out)],
                       capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return False
    ok = out.is_file() and out.stat().st_size > 0
    if not ok:
        out.unlink(missing_ok=True)
    return ok


def _set_cover(album_id: int, file: str, source: str) -> None:
    with _conn() as conn:
        conn.execute("UPDATE music_albums SET cover_file = ?, cover_source = ? WHERE id = ?", (file, source, album_id))


def _cover_path(a: dict[str, Any]) -> Path | None:
    f = a.get("cover_file")
    if not f:
        return None
    p = Path(f) if a.get("cover_source") == "folder" else COVERS / f
    return p if p.is_file() else None


# ---------------------------------------------------------------- online lookup (MusicBrainz + Cover Art Archive)

LOOKUP = {"running": False, "done": 0, "found": 0, "last_error": None, "current": None, "errors": {}}
_lookup_lock = threading.Lock()


def source_keys() -> dict[str, str]:
    return {k: setting(k, "") for k in ("discogs_token", "lastfm_key", "acoustid_key")}


def enabled_sources() -> list[str]:
    """Sources to ask, in order. Ones that need a key are skipped until you add it."""
    try:
        order = json.loads(setting("music_sources", "") or "[]")
    except ValueError:
        order = []
    order = [s for s in order if s in music_sources.SOURCES] or ["musicbrainz", "itunes", "deezer", "discogs", "lastfm"]
    keys = source_keys()
    off = set(json.loads(setting("music_sources_off", "[]") or "[]"))
    return [s for s in order if s not in off
            and (not music_sources.SOURCES[s]["needs"] or keys.get(music_sources.SOURCES[s]["needs"]))]


def _missing(a: dict[str, Any]) -> list[str]:
    m = []
    if not _cover_path(a):
        m.append("cover")
    if not a.get("year"):
        m.append("year")
    if a.get("genres") in (None, "", "[]"):
        m.append("genres")
    return m


def apply_candidate(album_id: int, c: dict[str, Any], cover: bool = True, info: bool = True, by_user: bool = False) -> list[str]:
    """Use a candidate's cover and/or details. Only fills gaps unless you chose it yourself."""
    with _conn() as conn:
        a = dict(conn.execute("SELECT * FROM music_albums WHERE id = ?", (album_id,)).fetchone())
    c = music_sources.details(dict(c)) if info else c
    up: dict[str, Any] = {}
    got = []
    if info:
        if c.get("year") and (by_user or (not a["year"] and not a["user_locked"])):
            up["year"] = c["year"]; got.append("year")
        if c.get("date") and len(str(c["date"])) >= 4 and (by_user or not a.get("release_date")):
            up["release_date"] = str(c["date"])
        if c.get("genres") and (by_user or (a["genres"] in ("[]", None) and not a["user_locked"])):
            up["genres"] = json.dumps(c["genres"][:4]); got.append("genres")
        if c["source"] == "musicbrainz":
            up.update(mb_release_id=c["id"], mb_group_id=c.get("group_id"))
    if cover and (by_user or not _cover_path(a)):
        img = music_sources.fetch_cover(c)
        if img:
            COVERS.mkdir(parents=True, exist_ok=True)
            name = f"album-{album_id}-{c['source']}.jpg"
            (COVERS / name).write_bytes(img)
            up.update(cover_file=name, cover_source="user" if by_user else "online", cover_from=c["source"])
            got.append("cover")
    if up:
        up["updated_at"] = _now()
        with _conn() as conn:
            conn.execute(f"UPDATE music_albums SET {', '.join(k + ' = ?' for k in up)} WHERE id = ?", (*up.values(), album_id))
    return got


def lookup_album(album_id: int, force: bool = False) -> str:
    """Fill what's missing (cover, year, genres), trying each source in turn until nothing is missing."""
    with _conn() as conn:
        row = conn.execute("SELECT * FROM music_albums WHERE id = ?", (album_id,)).fetchone()
    if not row:
        return "missing"
    a = dict(row)
    if not force and not _missing(a):
        _mark(album_id, "skipped", "Nothing missing")
        return "skipped"
    LOOKUP["current"] = f"{a['album_artist']} – {a['album']}"
    keys, filled, errors, tried = source_keys(), [], {}, []
    try:
        for src in enabled_sources():
            need = _missing(a)
            if not need and not force:
                break
            tried.append(src)
            cands, errs = music_sources.candidates(a["album_artist"], a["album"], keys, [src], a.get("track_count"),
                                                   want_cover=False)
            errors.update(errs)
            for c in cands[:2]:
                if c["score"] < 70:
                    continue
                got = apply_candidate(album_id, c, cover="cover" in need, info=bool({"year", "genres"} & set(need)) or force)
                filled += got
                with _conn() as conn:
                    a = dict(conn.execute("SELECT * FROM music_albums WHERE id = ?", (album_id,)).fetchone())
                if got:
                    break
            force = False
        still = _missing(a)
        if errors and not filled and len(errors) == len(tried):
            LOOKUP["last_error"] = "; ".join(f"{k}: {v}" for k, v in errors.items())
            LOOKUP["errors"] = errors
            _mark(album_id, "error", LOOKUP["last_error"][:300])
            return "error"
        if filled:
            LOOKUP["found"] += 1
            _mark(album_id, "found", ("Still missing: " + ", ".join(still)) if still else None)
            return "found"
        _mark(album_id, "not_found", "No match online" + (f" (missing {', '.join(still)})" if still else ""))
        return "not_found"
    finally:
        LOOKUP["done"] += 1
        LOOKUP["current"] = None


def _mark(album_id: int, state: str, note: str | None) -> None:
    with _conn() as conn:
        conn.execute("UPDATE music_albums SET lookup_state = ?, lookup_note = ?, looked_up_at = ? WHERE id = ?",
                     (state, note, _now(), album_id))


def _lookup_worker() -> None:
    errors_in_a_row = 0
    try:
        while online_enabled():
            with _conn() as conn:
                r = conn.execute("SELECT id FROM music_albums WHERE lookup_state = 'pending' ORDER BY added_at DESC LIMIT 1").fetchone()
            if not r:
                break
            result = lookup_album(r["id"])
            errors_in_a_row = errors_in_a_row + 1 if result == "error" else 0
            if errors_in_a_row >= 5:  # offline or blocked: try again later rather than hammering
                LOOKUP["last_error"] = (LOOKUP["last_error"] or "") + " (paused; will retry in an hour)"
                break
    finally:
        LOOKUP["running"] = False


def kick_lookups() -> None:
    if not online_enabled():
        return
    with _lookup_lock:
        if LOOKUP["running"]:
            return
        LOOKUP["running"] = True
    threading.Thread(target=_lookup_worker, name="medialab-music-lookup", daemon=True).start()


def _retry_loop() -> None:
    while True:
        time.sleep(3600)
        try:
            with _conn() as conn:  # errors (no internet at the time) get another go each hour
                conn.execute("UPDATE music_albums SET lookup_state = 'pending' WHERE lookup_state = 'error'")
            kick_lookups()
        except Exception:
            log.exception("Music lookup retry failed")


_started = False


def start_background() -> None:
    global _started
    if _started:
        return
    _started = True
    ensure_schema()
    media_hub.AFTER_SCAN.append(rebuild_albums)
    threading.Thread(target=_retry_loop, name="medialab-music-retry", daemon=True).start()
    def _first() -> None:
        try:
            media_hub.tidy_music()
        except Exception:
            log.exception("Tidying music failed")
        rebuild_albums()
    threading.Thread(target=_first, name="medialab-music-rebuild", daemon=True).start()


# ---------------------------------------------------------------- API

def _album_out(a: Any) -> dict[str, Any]:
    d = dict(a)
    d["genres"] = json.loads(d.get("genres") or "[]")
    d["cover_url"] = (f"/api/music/cover/{d['id']}?v=" + re.sub(r"\W", "", str(d.get("cover_file") or ""))) if d.get("cover_file") else None
    d["musicbrainz_url"] = f"https://musicbrainz.org/release/{d['mb_release_id']}" if d.get("mb_release_id") else None
    return d


@router.get("/status")
def status():
    with _conn() as conn:
        c = {r["lookup_state"]: r["n"] for r in conn.execute(
            "SELECT lookup_state, COUNT(*) n FROM music_albums GROUP BY lookup_state")}
        tot = conn.execute("SELECT COUNT(*) n, SUM(cover_file IS NOT NULL) covers FROM music_albums").fetchone()
        artists = conn.execute("SELECT COUNT(DISTINCT album_artist) FROM music_albums").fetchone()[0]
        loose = conn.execute("SELECT COUNT(*) FROM media_items WHERE kind='audio' AND type='Music' AND album_id IS NULL").fetchone()[0]
        missing = conn.execute("SELECT COUNT(*) FROM music_albums WHERE cover_file IS NULL OR year IS NULL OR genres = '[]'").fetchone()[0]
    return {"albums": tot["n"], "with_cover": tot["covers"] or 0, "artists": artists, "loose_tracks": loose,
            "missing_something": missing, "lookup": c, "online": online_enabled(), "worker": dict(LOOKUP),
            "identify": dict(IDENT), "sources": enabled_sources()}


@router.get("/albums")
def albums(q: str = "", artist: str = "", genre: str = "", sort: str = "recent", decade: int | None = None,
           limit: int = 120, offset: int = 0):
    where, args = ["1=1"], []
    import categories
    if q:
        # "90s", "1970s jazz", "electronic", "genre:soul": decades, genres and genre families are searchable too
        words = re.sub(r"(?i)\b(?:genre|decade|year)\s*:", " ", q).split()
        dec = next((categories.decade_from_text(w) for w in words if categories.decade_from_text(w)), None)
        if dec:
            where.append("year BETWEEN ? AND ?"); args += [dec, dec + 9]
            words = [w for w in words if not categories.decade_from_text(w)]
        rest = " ".join(words).strip()
        if rest:
            names = [g for g in categories.members(rest, "audio")]
            canon = categories.canon([rest], "audio")
            names += [g for g in canon if g not in names]
            gcond = " OR ".join("genres LIKE ?" for _ in names)
            where.append("(album LIKE ? OR album_artist LIKE ? OR genres LIKE ? OR " + gcond +
                         " OR id IN (SELECT album_id FROM media_items WHERE album_id IS NOT NULL AND (title LIKE ? OR artist LIKE ?)))")
            args += [f"%{rest}%"] * 3 + [f'%"{g}"%' for g in names] + [f"%{rest}%"] * 2
    if artist:
        where.append("(album_artist = ? OR id IN (SELECT album_id FROM media_items WHERE artist = ? AND album_id IS NOT NULL))")
        args += [artist, artist]
    if genre:  # a family ("Electronic") also finds every genre in it
        names = categories.members(genre, "audio")
        where.append("(" + " OR ".join("genres LIKE ?" for _ in names) + ")")
        args += [f'%"{g}"%' for g in names]
    if decade:
        where.append("year BETWEEN ? AND ?")
        args += [decade, decade + 9]
    order = {"recent": "added_at DESC, id DESC", "title": "album COLLATE NOCASE",
             "artist": "ltrim(replace(lower(album_artist), 'the ', '')), year, album COLLATE NOCASE",
             "year": "year IS NULL, year DESC, album COLLATE NOCASE", "oldest": "year IS NULL, year, album COLLATE NOCASE"}.get(sort, "added_at DESC")
    with _conn() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM music_albums WHERE {' AND '.join(where)}", args).fetchone()[0]
        rows = conn.execute(f"SELECT * FROM music_albums WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ? OFFSET ?",
                            (*args, max(1, min(limit, 500)), max(0, offset))).fetchall()
    return {"total": total, "albums": [_album_out(r) for r in rows]}


@router.get("/albums/{album_id}")
def album(album_id: int):
    with _conn() as conn:
        a = conn.execute("SELECT * FROM music_albums WHERE id = ?", (album_id,)).fetchone()
        if not a:
            raise HTTPException(status_code=404, detail="Album not found.")
        tracks = [dict(r) for r in conn.execute(
            "SELECT id, title, artist, track, disc, duration, browser_ok, original_title, rel_path, source_id FROM media_items "
            "WHERE album_id = ? ORDER BY COALESCE(disc, 1), track IS NULL, track, title", (album_id,))]
        others = [_album_out(r) for r in conn.execute(
            "SELECT * FROM music_albums WHERE album_artist = ? AND id != ? AND album_artist != ? ORDER BY year",
            (a["album_artist"], album_id, VARIOUS))]
    for t in tracks:
        t["stream_url"] = f"/api/hub/stream/{t['id']}"
    return {"album": _album_out(a), "tracks": tracks, "more_by_artist": others}


class AlbumPatch(BaseModel):
    album: str | None = Field(default=None, max_length=300)
    album_artist: str | None = Field(default=None, max_length=300)
    year: int | None = Field(default=None, ge=1000, le=2100)
    genres: list[str] | None = None
    mb_release_id: str | None = Field(default=None, max_length=80)


@router.patch("/albums/{album_id}")
def patch_album(album_id: int, body: AlbumPatch):
    """Your corrections. Locks the album (and its tracks' album/artist) so scans keep them."""
    fields = body.model_dump(exclude_unset=True)
    mb = fields.pop("mb_release_id", None)
    if mb is not None:
        m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", mb)
        if not m:
            raise HTTPException(status_code=422, detail="That is not a MusicBrainz release link.")
        fields.update(mb_release_id=m.group(), mb_group_id=None, cover_file=None, cover_source=None, lookup_state="pending")
    if "genres" in fields:
        fields["genres"] = json.dumps([g.strip() for g in fields["genres"] if g.strip()][:6])
    if not fields:
        return album(album_id)
    if set(fields) & {"album", "album_artist", "year", "genres"}:
        fields["user_locked"] = 1
    with _conn() as conn:
        a = conn.execute("SELECT * FROM music_albums WHERE id = ?", (album_id,)).fetchone()
        if not a:
            raise HTTPException(status_code=404, detail="Album not found.")
        if "album" in fields or "album_artist" in fields:
            new_key = f"{norm(fields.get('album_artist', a['album_artist']))}|{norm(fields.get('album', a['album']))}"
            clash = conn.execute("SELECT id FROM music_albums WHERE album_key = ? AND id != ?", (new_key, album_id)).fetchone()
            if clash:
                raise HTTPException(status_code=409, detail="You already have an album with that name and artist.")
            fields["album_key"] = new_key
            item_vals = {"album": fields.get("album", a["album"]), "album_artist": fields.get("album_artist", a["album_artist"])}
            conn.execute("UPDATE media_items SET album = ?, album_artist = ?, user_locked = 1 WHERE album_id = ?",
                         (item_vals["album"], item_vals["album_artist"], album_id))
        if "year" in fields:
            conn.execute("UPDATE media_items SET year = ?, user_locked = 1 WHERE album_id = ?", (fields["year"], album_id))
        fields["updated_at"] = _now()
        conn.execute(f"UPDATE music_albums SET {', '.join(k + ' = ?' for k in fields)} WHERE id = ?",
                     (*fields.values(), album_id))
    if mb:  # you pinned the exact MusicBrainz release: take its cover and dates
        rid = fields["mb_release_id"]
        def _pin() -> None:
            try:
                rel = music_sources._get("musicbrainz", f"{music_sources.URLS['musicbrainz']}/release/{rid}?inc=release-groups&fmt=json")
                grp = (rel.get("release-group") or {}).get("id")
                c = {"source": "musicbrainz", "id": rid, "group_id": grp, "title": rel.get("title"), "date": rel.get("date"),
                     "year": music_sources._year(rel.get("date")), "genres": [],
                     "cover_url": f"{music_sources.URLS['coverart']}/release/{rid}/front-1200",
                     "cover_fallback": f"{music_sources.URLS['coverart']}/release-group/{grp}/front-1200" if grp else None}
                apply_candidate(album_id, c, cover=True, info=True, by_user=True)
                _mark(album_id, "found", None)
            except Exception as e:
                _mark(album_id, "error", str(e)[:200])
        threading.Thread(target=_pin, daemon=True).start()
    return album(album_id)


@router.post("/albums/{album_id}/lookup")
def relookup(album_id: int):
    """Look this album up online again now (e.g. after fixing its name)."""
    if not online_enabled():
        raise HTTPException(status_code=409, detail="Online lookup is switched off in Settings.")
    with _conn() as conn:
        conn.execute("UPDATE music_albums SET lookup_state = 'pending' WHERE id = ?", (album_id,))
    result = lookup_album(album_id, force=True)
    return {"result": result, **album(album_id)}


@router.get("/artists")
def artists(q: str = "", limit: int = 500, offset: int = 0):
    """Album artists plus anyone with loose tracks, A–Z ignoring "The"."""
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT name, SUM(albums) albums, SUM(tracks) tracks, MAX(cover_album) cover_album FROM (
                 SELECT album_artist name, COUNT(*) albums, SUM(track_count) tracks,
                        MAX(CASE WHEN cover_file IS NOT NULL THEN id END) cover_album
                 FROM music_albums GROUP BY album_artist
                 UNION ALL
                 SELECT artist name, 0, COUNT(*), NULL FROM media_items
                 WHERE kind = 'audio' AND type = 'Music' AND album_id IS NULL AND artist IS NOT NULL GROUP BY artist
               ) GROUP BY lower(name)""")]
    if q:
        rows = [r for r in rows if q.lower() in (r["name"] or "").lower()]
    rows.sort(key=lambda r: (r["name"] == VARIOUS, sort_name(r["name"] or "")))
    try:
        with _conn() as conn:
            photos = {r["name_key"]: r["photo_file"] for r in conn.execute("SELECT name_key, photo_file FROM music_artists WHERE photo_file IS NOT NULL")}
    except Exception:
        photos = {}
    for r in rows:
        r["cover_url"] = f"/api/music/cover/{r['cover_album']}" if r["cover_album"] else None
        pf = photos.get((r["name"] or "").strip().lower())
        r["photo_url"] = f"/api/music/artist-photo/{urllib.parse.quote(r['name'])}?v={pf}" if pf else None
        r["letter"] = (sort_name(r["name"] or "#")[:1] or "#").upper()
        if not r["letter"].isalpha():
            r["letter"] = "#"
    return {"total": len(rows), "artists": rows[offset:offset + max(1, min(limit, 2000))]}


@router.get("/artists/{name}")
def artist(name: str):
    res = albums(artist=name, sort="oldest", limit=500)
    with _conn() as conn:
        loose = [dict(r) | {"stream_url": f"/api/hub/stream/{r['id']}"} for r in conn.execute(
            "SELECT id, title, artist, duration FROM media_items WHERE kind='audio' AND type='Music' AND album_id IS NULL "
            "AND artist = ? ORDER BY title", (name,))]
        appears = [_album_out(r) for r in conn.execute(
            "SELECT * FROM music_albums WHERE album_artist != ? AND id IN "
            "(SELECT album_id FROM media_items WHERE artist = ? AND album_id IS NOT NULL)", (name, name))]
    own = [a for a in res["albums"] if a["album_artist"] == name]
    return {"name": name, "albums": own, "appears_on": appears, "tracks": loose}


@router.get("/genres")
def genres():
    with _conn() as conn:
        c = Counter(g for r in conn.execute("SELECT genres FROM music_albums") for g in json.loads(r["genres"] or "[]"))
        decades = Counter((r["year"] // 10) * 10 for r in conn.execute("SELECT year FROM music_albums WHERE year IS NOT NULL"))
    import categories
    fams: dict[str, dict[str, Any]] = {}
    for g, n in c.most_common():
        f = categories.family(g, "audio") or "Other"
        e = fams.setdefault(f, {"name": f, "count": 0, "genres": []})
        e["count"] += n; e["genres"].append(g)
    return {"genres": [{"name": g, "count": n} for g, n in c.most_common()],
            "families": sorted(fams.values(), key=lambda x: -x["count"]),
            "decades": [{"decade": d, "count": n} for d, n in sorted(decades.items(), reverse=True)]}


@router.get("/tracks")
def loose_tracks(limit: int = 500):
    with _conn() as conn:
        rows = [dict(r) | {"stream_url": f"/api/hub/stream/{r['id']}"} for r in conn.execute(
            "SELECT id, title, artist, duration, original_title FROM media_items WHERE kind='audio' AND type='Music' "
            "AND album_id IS NULL ORDER BY artist, title LIMIT ?", (max(1, min(limit, 5000)),))]
    return {"tracks": rows}


@router.get("/cover/{album_id}")
def cover(album_id: int):
    with _conn() as conn:
        a = conn.execute("SELECT * FROM music_albums WHERE id = ?", (album_id,)).fetchone()
    p = _cover_path(dict(a)) if a else None
    if not p:
        raise HTTPException(status_code=404, detail="No cover for this album yet.")
    return FileResponse(p, headers={"Cache-Control": "private, max-age=86400"})


class MusicSettings(BaseModel):
    online: bool


@router.post("/settings")
def save_settings(body: MusicSettings):
    set_setting("music_online", "1" if body.online else "0")
    if body.online:
        with _conn() as conn:
            conn.execute("UPDATE music_albums SET lookup_state = 'pending' WHERE lookup_state IN ('error')")
        kick_lookups()
    return status()


@router.post("/rebuild")
def rebuild():
    """Regroup albums now and look up anything missing."""
    res = rebuild_albums()
    return res | status()


@router.post("/lookup-all")
def lookup_all(retry_not_found: bool = False):
    states = ("error", "not_found") if retry_not_found else ("error",)
    with _conn() as conn:
        conn.execute(f"UPDATE music_albums SET lookup_state = 'pending' WHERE lookup_state IN ({','.join('?' * len(states))})", states)
    kick_lookups()
    return status()


# ---------------------------------------------------------------- artwork picker, sources, fill missing, identify

@router.get("/albums/{album_id}/candidates")
def album_candidates(album_id: int, q_album: str = "", q_artist: str = ""):
    """Covers and details from every source you have on, best match first, for you to pick from."""
    with _conn() as conn:
        a = conn.execute("SELECT * FROM music_albums WHERE id = ?", (album_id,)).fetchone()
    if not a:
        raise HTTPException(status_code=404, detail="Album not found.")
    cands, errors = music_sources.candidates(q_artist or a["album_artist"], q_album or a["album"], source_keys(),
                                             enabled_sources(), a["track_count"], want_cover=True)
    labels = {k: v["label"] for k, v in music_sources.SOURCES.items()}
    for c in cands:
        c["source_label"] = labels.get(c["source"], c["source"])
    return {"candidates": cands[:30], "errors": errors, "sources": enabled_sources()}


class UseCandidate(BaseModel):
    candidate: dict[str, Any]
    cover: bool = True
    details: bool = False


@router.post("/albums/{album_id}/use")
def use_candidate(album_id: int, body: UseCandidate):
    c = body.candidate
    if c.get("source") not in music_sources.SOURCES or not (c.get("cover_url") or body.details):
        raise HTTPException(status_code=422, detail="Pick one of the suggestions.")
    try:
        got = apply_candidate(album_id, c, cover=body.cover, info=body.details, by_user=True)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"Couldn't fetch that: {e}")
    if body.details:
        with _conn() as conn:
            conn.execute("UPDATE music_albums SET user_locked = 1 WHERE id = ?", (album_id,))
    return {"applied": got, **album(album_id)}


class CoverUrl(BaseModel):
    url: str = Field(..., min_length=8, max_length=2000)


@router.post("/albums/{album_id}/cover-url")
def cover_from_url(album_id: int, body: CoverUrl):
    """Use any picture link you found yourself."""
    if not re.match(r"https?://", body.url):
        raise HTTPException(status_code=422, detail="That isn't a web link.")
    try:
        req = urllib.request.Request(body.url, headers={"User-Agent": music_sources.USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as res:
            ctype = res.headers.get("Content-Type", "")
            data = res.read(15_000_000)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"Couldn't fetch that picture: {e}")
    if not ctype.startswith("image/") and not data[:4] in (b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1", PNG_MAGIC):
        raise HTTPException(status_code=422, detail="That link isn't a picture.")
    COVERS.mkdir(parents=True, exist_ok=True)
    ext = "png" if data[:4] == PNG_MAGIC else "jpg"
    name = f"album-{album_id}-link.{ext}"
    (COVERS / name).write_bytes(data)
    _set_cover(album_id, name, "user")
    return album(album_id)


@router.get("/sources")
def get_sources():
    keys = source_keys()
    try:
        order = json.loads(setting("music_sources", "") or "[]")
    except ValueError:
        order = []
    order = [s for s in order if s in music_sources.SOURCES]
    order += [s for s in music_sources.SOURCES if s not in order]
    off = set(json.loads(setting("music_sources_off", "[]") or "[]"))
    return {"sources": [{"id": s, "label": music_sources.SOURCES[s]["label"], "on": s not in off,
                         "needs": music_sources.SOURCES[s]["needs"],
                         "ready": not music_sources.SOURCES[s]["needs"] or bool(keys.get(music_sources.SOURCES[s]["needs"]))}
                        for s in order],
            "keys": {k: (v[:3] + "…" + v[-2:] if len(v) > 6 else ("set" if v else "")) for k, v in keys.items()},
            "fpcalc": bool(music_sources.fpcalc_path()), "online": online_enabled()}


class SourcesBody(BaseModel):
    on: list[str] | None = None
    discogs_token: str | None = Field(default=None, max_length=200)
    lastfm_key: str | None = Field(default=None, max_length=200)
    acoustid_key: str | None = Field(default=None, max_length=200)


@router.post("/sources")
def save_sources(body: SourcesBody):
    """Which sources to ask, and your own keys for the optional ones (kept only in MediaLab's database)."""
    if body.on is not None:
        on = [s for s in body.on if s in music_sources.SOURCES]
        set_setting("music_sources", json.dumps(on + [s for s in music_sources.SOURCES if s not in on]))
        set_setting("music_sources_off", json.dumps([s for s in music_sources.SOURCES if s not in on]))
    for k in ("discogs_token", "lastfm_key", "acoustid_key"):
        v = getattr(body, k)
        if v is not None:
            set_setting(k, v.strip())
    return get_sources()



@router.post("/fill-missing")
def fill_missing():
    """Look again for every album still missing its cover, year or genre, across all sources you have on."""
    if not online_enabled():
        raise HTTPException(status_code=409, detail="Online lookup is switched off in Settings.")
    with _conn() as conn:
        n = conn.execute("UPDATE music_albums SET lookup_state = 'pending' WHERE "
                         "(cover_file IS NULL OR year IS NULL OR genres = '[]') AND lookup_state != 'pending'").rowcount
    kick_lookups()
    return {"queued": n, **status()}


IDENT = {"running": False, "total": 0, "done": 0, "named": 0, "error": None}


def _identify_worker(ids: list[int]) -> None:
    key = source_keys().get("acoustid_key")
    try:
        for i in ids:
            try:
                r, p = media_hub._item_path(i)
                best = music_sources.acoustid_identify(p, key)
                if best:
                    with _conn() as conn:
                        conn.execute("UPDATE media_items SET title = ?, artist = COALESCE(?, artist), album = COALESCE(?, album), "
                                     "album_artist = COALESCE(?, album_artist), user_locked = 1 WHERE id = ?",
                                     (best["title"], best["artist"], best["album"], best["album_artist"], i))
                        full = dict(conn.execute("SELECT * FROM media_items WHERE id = ?", (i,)).fetchone())
                        media_hub._fts_put(conn, i, full)
                    IDENT["named"] += 1
            except HTTPException:
                pass
            except (urllib.error.URLError, OSError, ValueError) as e:
                IDENT["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            IDENT["done"] += 1
        rebuild_albums()
    finally:
        IDENT["running"] = False


@router.post("/identify")
def identify(all_loose: bool = True):
    """Name songs with no tags (or not on any album) by how they sound, with AcoustID."""
    if not music_sources.fpcalc_path():
        raise HTTPException(status_code=409, detail="This needs fpcalc (Chromaprint). Download it from acoustid.org/chromaprint and put fpcalc.exe next to medialab.py.")
    if not source_keys().get("acoustid_key"):
        raise HTTPException(status_code=409, detail="Add your free AcoustID application key in Settings → Music first.")
    if IDENT["running"]:
        return dict(IDENT)
    with _conn() as conn:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM media_items WHERE kind = 'audio' AND type = 'Music' AND missing = 0 AND user_locked = 0 AND "
            "(album_id IS NULL OR artist IS NULL)")]
    IDENT.update(running=True, total=len(ids), done=0, named=0, error=None)
    threading.Thread(target=_identify_worker, args=(ids,), daemon=True).start()
    return dict(IDENT)
