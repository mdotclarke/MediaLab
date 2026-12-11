"""MediaLab hub: drives and folders scanned into one catalogue you can search and browse.

What it adds to the server (all under /api/hub):

  sources    drives or folders you have added; a drive is remembered by its volume
             serial, so it is still recognised when Windows gives it a new letter
  drives     drives that are plugged in now and not added yet ("Add this drive?")
  scan       walks a source, reads each file with ffprobe, and catalogues it
  items      search and browse: by words, type, genre, show, artist, source
  facets     the counts behind the type and genre filters
  rules      "everything under this folder is Nature documentary"
  stream     plays a scanned file (with seeking); thumb: a poster frame or album cover

The catalogue lives in app.db.

Nothing is copied or moved, and nothing goes online: genres come from your folder
names, file names and embedded tags.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import unicodedata
import shutil
import sqlite3
import string
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

import core

log = logging.getLogger("medialab.hub")
router = APIRouter(prefix="/api/hub", tags=["hub"])

CACHE_DIR = Path(os.getenv("MEDIALAB_CACHE_DIR", core.BASE_DIR / "hub_cache")).resolve()
DETECT_EVERY_SECONDS = float(os.getenv("MEDIALAB_DRIVE_POLL", "30"))

VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".wmv", ".flv", ".ts", ".m2ts",
              ".mts", ".mpg", ".mpeg", ".vob", ".3gp", ".ogv", ".divx"}
AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".wma", ".alac", ".aiff", ".aif"}
SKIP_DIRS = {"$recycle.bin", "system volume information", "windows", "program files",
             "program files (x86)", "programdata", "appdata", "node_modules", ".git", "hub_cache",
             "found.000", "recovery", "$windows.~bt", "msocache"}
BROWSER_VIDEO = {"h264", "vp8", "vp9", "av1"}
BROWSER_AUDIO = {"aac", "mp3", "opus", "vorbis", "flac", "pcm_s16le", "pcm_s24le", "alac"}

TYPES = ["Film", "TV series", "Documentary", "Web video", "Music", "Podcast", "Home video", "Other video"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _conn() -> sqlite3.Connection:
    return core.watcher._connect()


# The big reads behind the Library and TV pages (categories, shelves, grouped lists) take about 50 ms each on their own.
# A page asks for ten or twenty of them at once, and when they run side by side the threads keep waiting on Python's
# lock for every database row, so each one takes seconds. Running them one at a time is several times faster overall.
_READ_GATE = threading.RLock()


def one_at_a_time(fn):
    @functools.wraps(fn)
    def run(*a, **k):
        with _READ_GATE:
            return fn(*a, **k)
    return run


# ---------------------------------------------------------------- schema

SCHEMA = """
CREATE TABLE IF NOT EXISTS media_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL,
    path TEXT NOT NULL,
    volume_serial TEXT,
    online INTEGER NOT NULL DEFAULT 1,
    auto_scan INTEGER NOT NULL DEFAULT 1,
    added_at TEXT NOT NULL,
    last_scan_at TEXT,
    item_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS media_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER,                 -- the drive or folder it was found in
    external_id INTEGER UNIQUE,   -- reserved for items from other sources
    rel_path TEXT,                     -- path inside the source
    kind TEXT NOT NULL,                -- video | audio
    size INTEGER, mtime REAL,
    duration REAL, width INTEGER, height INTEGER, vcodec TEXT, acodec TEXT,
    browser_ok INTEGER NOT NULL DEFAULT 1,
    title TEXT NOT NULL,
    type TEXT NOT NULL,
    genres TEXT NOT NULL DEFAULT '[]', -- JSON list
    show TEXT, season INTEGER, episode INTEGER, year INTEGER,
    artist TEXT, album TEXT, track INTEGER,
    collection TEXT,
    tags TEXT NOT NULL DEFAULT '[]',
    user_locked INTEGER NOT NULL DEFAULT 0,  -- you edited type/genres: scans leave them alone
    missing INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    UNIQUE(source_id, rel_path)
);
CREATE INDEX IF NOT EXISTS media_items_type ON media_items(type);
CREATE INDEX IF NOT EXISTS media_items_show ON media_items(show);
CREATE TABLE IF NOT EXISTS catalog_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER,
    path_prefix TEXT NOT NULL,         -- folder inside the source, '/'-separated
    type TEXT,
    genres TEXT NOT NULL DEFAULT '[]',
    collection TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hub_channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    filter TEXT NOT NULL,              -- JSON: {q,type,genre,show,artist,collection}
    created_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS media_fts USING fts5(
    title, show, artist, album, genres, tags, collection, path,
    tokenize='unicode61 remove_diacritics 2'
);
"""


def ensure_schema() -> None:
    with _conn() as conn:
        conn.executescript(SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(media_items)")}
        if "original_title" not in cols:  # the name as found on disk, before cleaning
            conn.execute("ALTER TABLE media_items ADD COLUMN original_title TEXT")
        for col, decl in (("album_artist", "TEXT"), ("disc", "INTEGER"), ("has_art", "INTEGER NOT NULL DEFAULT 0")):
            if col not in cols:  # music: album artist and disc from the tags, and whether a cover is embedded
                conn.execute(f"ALTER TABLE media_items ADD COLUMN {col} {decl}")
        conn.execute("CREATE INDEX IF NOT EXISTS media_items_album ON media_items(album_artist, album)")


def _fts_put(conn: sqlite3.Connection, item_id: int, it: dict[str, Any]) -> None:
    try:  # category words (type, decade, genre family, 4K...) go in with the tags, so they can be searched for
        import categories
        extra = categories.search_words(it)
    except Exception:
        extra = ""
    conn.execute("DELETE FROM media_fts WHERE rowid = ?", (item_id,))
    conn.execute(
        "INSERT INTO media_fts(rowid, title, show, artist, album, genres, tags, collection, path) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (item_id, it.get("title") or "", it.get("show") or "", it.get("artist") or "", it.get("album") or "",
         " ".join(json.loads(it.get("genres") or "[]")), " ".join(json.loads(it.get("tags") or "[]") + ([extra] if extra else [])),
         it.get("collection") or "", (it.get("rel_path") or "").replace("/", " ").replace("_", " ")))


def _fts_drop(conn: sqlite3.Connection, item_id: int) -> None:
    conn.execute("DELETE FROM media_fts WHERE rowid = ?", (item_id,))


# ---------------------------------------------------------------- cataloguing
# This part is in media_names.py. Everything in it is imported back here.
from media_names import (  # noqa: E402,F401
    DOC_WORDS,
    FILM_WORDS,
    GENERIC_FOLDERS,
    GENRE_WORDS,
    HOME_WORDS,
    JUNK,
    MUSIC_VIDEO_WORDS,
    PODCAST_WORDS,
    TV_WORDS,
    _BRACKET,
    _BRANDS,
    _CATEGORY_FOLDERS,
    _EPISODE_PART,
    _EP_ONLY,
    _EXTRA_FOLDERS,
    _FILLER,
    _FORMAT_WORD,
    _IMDB,
    _JUNK_TOKEN,
    _LEAD_GROUP,
    _LEAD_RELEASER,
    _MUSIC_JUNK,
    _SEASON_FOLDER,
    _SEASON_TOKEN,
    _SITE,
    _SXXEYY,
    _TRAILER,
    _TRAIL_FILLER,
    _TRAIL_FORMAT,
    _TRAIL_GROUP,
    _TRAIL_RELEASER,
    _WORD_CACHE,
    _YEAR,
    _YT_ID,
    _any,
    _apply_rules,
    _has,
    _initials,
    _meaningful_folder,
    _norm,
    _season_prefix,
    _strip_symbols,
    classify,
    clean_music_name,
    clean_title,
    genres_from_text,
    one_artist,
    season_of,
    split_artist_album,
    tidy_online_title,
    tidy_show,
)


# ---------------------------------------------------------------- probing

def _ffprobe() -> str | None:
    return shutil.which("ffprobe")


def probe(path: Path) -> dict[str, Any]:
    exe = _ffprobe()
    if not exe:
        return {}
    try:
        res = subprocess.run(
            [exe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(res.stdout or "{}")
    except Exception:
        return {}
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    tags = {k.lower(): str(val) for k, val in (fmt.get("tags") or {}).items()}
    try:
        duration = float(fmt.get("duration") or 0) or None
    except ValueError:
        duration = None
    pix = (v or {}).get("pix_fmt") or ""
    vcodec = (v or {}).get("codec_name")
    acodec = (a or {}).get("codec_name")
    ok = True
    if v:  # 10-bit H.264 is the one H.264 flavour browsers refuse
        ok = vcodec in BROWSER_VIDEO and not (vcodec == "h264" and "10" in pix)
    if a:
        ok = ok and acodec in BROWSER_AUDIO
    for s_ in streams:  # tags can sit on the audio stream (Ogg, Opus) rather than the container
        for k, val in ((s_.get("tags") or {}).items() if s_.get("codec_type") == "audio" else ()):
            tags.setdefault(k.lower(), str(val))
    has_art = any((s_.get("disposition") or {}).get("attached_pic") for s_ in streams)
    return {"duration": duration, "width": (v or {}).get("width"), "height": (v or {}).get("height"),
            "vcodec": vcodec, "acodec": acodec, "tags": tags, "browser_ok": ok, "has_art": has_art}


# ---------------------------------------------------------------- drives

def _windows_drives() -> list[dict[str, Any]]:
    import ctypes
    k32 = ctypes.windll.kernel32
    mask = k32.GetLogicalDrives()
    sysdrive = (os.environ.get("SystemDrive") or "C:").upper()[0]
    out = []
    for i, letter in enumerate(string.ascii_uppercase):
        if not mask & (1 << i) or letter in ("A", "B"):
            continue
        root = f"{letter}:\\"
        dtype = k32.GetDriveTypeW(root)
        if dtype not in (2, 3):  # removable or fixed (USB hard drives report as fixed)
            continue
        name_buf = ctypes.create_unicode_buffer(261)
        serial = ctypes.c_ulong(0)
        if not k32.GetVolumeInformationW(root, name_buf, 261, ctypes.byref(serial), None, None, None, 0):
            continue
        out.append({"path": root, "label": name_buf.value or f"Drive {letter}",
                    "serial": f"{serial.value:08X}", "system": letter == sysdrive,
                    "removable": dtype == 2})
    return out


def _posix_drives() -> list[dict[str, Any]]:
    out = []
    roots = [Path("/Volumes"), Path("/media"), Path("/run/media"), Path("/mnt")]
    for base in roots:
        if not base.is_dir():
            continue
        for p in base.iterdir():
            kids = [p] if p.is_mount() else [q for q in p.iterdir() if q.is_dir() and q.is_mount()] if p.is_dir() else []
            for q in kids:
                try:
                    st = os.stat(q)
                except OSError:
                    continue
                if q.name in ("Macintosh HD", "project-files", "user-data"):
                    continue
                out.append({"path": str(q), "label": q.name, "serial": f"dev{st.st_dev}",
                            "system": False, "removable": True})
    return out


def list_drives() -> list[dict[str, Any]]:
    try:
        return _windows_drives() if sys.platform == "win32" else _posix_drives()
    except Exception:
        log.exception("Could not list drives")
        return []


# ---------------------------------------------------------------- scanning

PLAYING = {"at": 0.0}  # last time a video or photo was sent to someone watching; background disk work waits for it


def watching(seconds: float = 15) -> bool:
    return time.time() - PLAYING["at"] < seconds


def wait_while_watching(max_wait: float = 600) -> None:
    """Background jobs call this between steps, so a USB drive serves the person watching first."""
    end = time.time() + max_wait
    while watching() and time.time() < end:
        time.sleep(1)


SKIP_FILE: list = []  # fn(path, root) -> True for files another section owns (phone videos belong to Photos)
class _BusyCount:
    """Like threading.Event, but it counts: two jobs that each set() it need two clear()s, so one job
    finishing can't let a scan start while the other is still moving files."""

    def __init__(self) -> None:
        self._n = 0
        self._lock = threading.Lock()

    def set(self) -> None:
        with self._lock:
            self._n += 1

    def clear(self) -> None:
        with self._lock:
            self._n = max(0, self._n - 1)

    def is_set(self) -> bool:
        return self._n > 0


ORGANISING = _BusyCount()  # set while Tidy-up is moving files; scans wait for it
FILE_MOVES = threading.Lock()  # one job moves files at a time: Tidy-up or its Undo
SCAN: dict[str, Any] = {"running": False, "source_id": None, "label": None, "seen": 0, "added": 0,
                        "updated": 0, "removed": 0, "current": "", "started_at": None, "finished_at": None,
                        "error": None, "queue": []}
_SCAN_LOCK = threading.Lock()


class WalkCheck:
    """Notes whether a walk of a drive really saw every folder.

    os.walk stops quietly when a drive is unplugged part-way, so a scan must never treat
    "not seen" as "gone" unless the walk finished, nothing failed and the drive is still there."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.errors = 0
        self.first_error = ""

    def onerror(self, exc: OSError) -> None:
        self.errors += 1
        if not self.first_error:
            self.first_error = f"{getattr(exc, 'filename', '') or ''}: {exc.strerror or exc}"

    def complete(self, stopped: bool = False) -> bool:
        if stopped or self.errors:
            return False
        try:
            return self.root.is_dir()
        except OSError:
            return False


def removal_plan(known: int, gone: int, complete: bool) -> str:
    """What to do with files a scan didn't see: 'keep' (walk unfinished), 'hide' (too many at once:
    mark them missing so they come back with everything attached if the files turn up), or 'delete'."""
    if not gone or not complete:
        return "keep"
    if gone > 20 and gone > known * 0.2:
        return "hide"
    return "delete"


def _walk(root: Path, check: WalkCheck | None = None):
    for dirpath, dirnames, filenames in os.walk(root, onerror=(check.onerror if check else (lambda e: None))):
        dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIRS and not d.startswith(".")]
        for f in filenames:
            ext = os.path.splitext(f)[1].lower()
            if ext in VIDEO_EXTS or ext in AUDIO_EXTS:
                yield Path(dirpath) / f, ("video" if ext in VIDEO_EXTS else "audio")


def _canon_genres(genres: Any, kind: str) -> list[str]:
    try:  # one spelling per genre, junk tags dropped (categories.py)
        import categories
        return categories.canon(genres or [], kind)
    except Exception:
        return list(genres or [])


def _upsert_item(conn: sqlite3.Connection, source_id: int | None, rel: str, kind: str, size: int | None,
                 mtime: float | None, meta: dict[str, Any], info: dict[str, Any],
                 external_id: int | None = None) -> str:
    row = (conn.execute("SELECT * FROM media_items WHERE external_id = ?", (external_id,)).fetchone()
           if external_id is not None else
           conn.execute("SELECT * FROM media_items WHERE source_id = ? AND rel_path = ?", (source_id, rel)).fetchone())
    vals = {
        "source_id": source_id, "external_id": external_id, "rel_path": rel, "kind": kind,
        "size": size, "mtime": mtime, "duration": meta.get("duration"), "width": meta.get("width"),
        "height": meta.get("height"), "vcodec": meta.get("vcodec"), "acodec": meta.get("acodec"),
        "browser_ok": 1 if meta.get("browser_ok", True) else 0,
        "title": info.get("title") or rel, "type": info.get("type") or "Other video",
        "genres": json.dumps(_canon_genres(info.get("genres"), kind)), "show": info.get("show"),
        "season": info.get("season"), "episode": info.get("episode"), "year": info.get("year"),
        "artist": info.get("artist"), "album": info.get("album"), "track": info.get("track"),
        "album_artist": info.get("album_artist"), "disc": info.get("disc"), "has_art": 1 if meta.get("has_art") else 0,
        "collection": info.get("collection"), "tags": json.dumps(info.get("tags") or []), "missing": 0,
        "original_title": info.get("original_title") or (rel.rsplit("/", 1)[-1] if rel else None),
    }
    if row:
        if row["user_locked"]:
            for k in ("title", "type", "genres", "show", "season", "episode", "year", "collection",
                      "artist", "album", "album_artist", "track", "disc"):
                vals.pop(k, None)
        sets = ", ".join(f"{k} = ?" for k in vals)
        conn.execute(f"UPDATE media_items SET {sets} WHERE id = ?", (*vals.values(), row["id"]))
        item_id, what = int(row["id"]), "updated"
    else:
        vals["added_at"] = _now()
        cols = ", ".join(vals)
        cur = conn.execute(f"INSERT INTO media_items ({cols}) VALUES ({', '.join('?' * len(vals))})",
                           tuple(vals.values()))
        item_id, what = int(cur.lastrowid), "added"
    full = dict(conn.execute("SELECT * FROM media_items WHERE id = ?", (item_id,)).fetchone())
    _fts_put(conn, item_id, full)
    return what


SHOW_ART: dict[str, str] = {}  # show name -> poster URL (filled by video_meta)
ITEM_ART: dict[int, str] = {}  # item id -> poster URL (films)
AFTER_SCAN: list[Any] = []


def _show_key(name: str) -> str:
    n = re.sub(r"\s*[\[\(\{].*$", "", name.lower())
    n = re.sub(r"^the\s+", "", n.replace("&", "and"))
    n = re.sub(r"\b(?:19|20)\d{2}\b", "", n)
    return re.sub(r"[^a-z0-9]+", "", n)


_SERIES_SPLIT = re.compile(r"\s+[-–—|]\s+|:\s+")
_SERIES_NUM = re.compile(r"(?i)^(.{4,}?)\s+(?:(?:ep|episode|part|pt|no|e|#)\.?\s*)?(\d{1,3})(?:\s*(?:of|/)\s*\d{1,3})?(?:\s+[-–:]?\s*(.*))?$")
_NOT_SERIES = {"documentary", "documentaries", "full documentary", "bbc", "bbc documentary", "pbs", "nova", "episode",
               "part", "official video", "trailer", "national geographic", "natgeo", "4k", "hd", "full episode"}


def _series_guess(title: str) -> tuple[str, str, int | None] | None:
    """'Wildlife on One - Hunters of the Night' -> ('Wildlife on One', 'Hunters of the Night', None);
    'Wildlife on One 05 The Sound of Silence' -> ('Wildlife on One', 'The Sound of Silence', 5)."""
    t = (title or "").strip()
    parts = _SERIES_SPLIT.split(t, maxsplit=1)
    if len(parts) == 2 and len(parts[0]) >= 3 and parts[1].strip():
        head, rest = parts[0].strip(), parts[1].strip()
        n = None
        m = re.match(r"(?i)^(?:(?:ep|episode|part|pt|no|#)\.?\s*)?0*(\d{1,3})(?:\s*[-–:.]\s*|\s+)(.+)$", rest)
        if m:
            n, rest = int(m.group(1)), m.group(2)
        hm = re.match(r"(?i)^(.+?)\s+(?:(?:ep|episode|part|pt|no|#)\.?\s*)?0*(\d{1,3})$", head)
        if hm and len(hm.group(1)) >= 3 and not re.fullmatch(r"(?:19|20)\d{2}", hm.group(2)):
            head, n = hm.group(1), int(hm.group(2))
        return head, rest, n
    m = _SERIES_NUM.match(t)
    if m and not re.fullmatch(r"(?:19|20)\d{2}", m.group(2)):
        return m.group(1).strip(), (m.group(3) or "").strip(), int(m.group(2))
    return None


def _find_series(conn: sqlite3.Connection) -> int:
    """Documentary and TV episodes with no show yet ("Wildlife on One - Hunters of the Night.mp4") become one
    show when three or more share a series name, or sit together in a folder of their own."""
    rows = [dict(r) for r in conn.execute(
        "SELECT id, rel_path, title, type, year FROM media_items WHERE missing = 0 AND kind = 'video' AND show IS NULL "
        "AND user_locked = 0 AND external_id IS NULL AND type IN ('Documentary', 'TV series', 'Other video', 'Film', 'Home video')")]
    if not rows:
        return 0
    known = {_show_key(r[0]): r[0] for r in conn.execute("SELECT DISTINCT show FROM media_items WHERE show IS NOT NULL")}
    guesses: dict[str, list] = {}
    for r in rows:
        if r["type"] in ("Film", "Home video"):
            continue
        g = _series_guess(r["title"] or "")
        if g and g[0].strip().lower() not in _NOT_SERIES and _show_key(g[0]):
            guesses.setdefault(_show_key(g[0]), []).append((r, g))
    changed, done = 0, set()
    for key, lst in guesses.items():
        if len(lst) < 3 and key not in known:
            continue
        names = Counter(g[0] for _, g in lst)
        show = known.get(key) or max(names, key=lambda n: (names[n], n != n.lower(), -len(n)))
        show = tidy_show(show) or show
        for r, (_, rest, n) in lst:
            upd = {"show": show, "title": clean_title(rest) if rest else (f"Episode {n}" if n is not None else r["title"])}
            if n is not None:
                upd["episode"] = n
            if r["type"] == "Other video":
                upd["type"] = "TV series"
            conn.execute(f"UPDATE media_items SET {', '.join(k + ' = ?' for k in upd)} WHERE id = ?", (*upd.values(), r["id"]))
            done.add(r["id"])
            changed += 1
    known = {_show_key(r[0]): r[0] for r in conn.execute("SELECT DISTINCT show FROM media_items WHERE show IS NOT NULL")}
    # a folder of its own: "Documentaries/Wildlife on One/Hunters of the Night.mp4"
    by_folder: dict[str, list] = {}
    for r in rows:
        if r["id"] in done:
            continue
        parts = (r["rel_path"] or "").split("/")[:-1]
        if len(parts) >= 1:
            by_folder.setdefault("/".join(parts), []).append(r)
    for folder, lst in by_folder.items():
        parts = folder.split("/")
        name = parts[-1]
        low = name.lower().strip()
        if low in _EXTRA_FOLDERS and len(parts) >= 2 and _meaningful_folder(parts[-2]):
            name, low = parts[-2], parts[-2].lower().strip()   # "Louis Theroux/Specials" belongs to Louis Theroux
        numbered = sum(1 for r in lst if re.match(r"^\s*(?:ep|episode|part)?\.?\s*\d{1,3}\b", r["title"] or "", re.I))
        collection = bool(re.search(r"(?i)complete|collection|cartoons|episodes|box\s*set|series", name))
        lst = [r for r in lst if r["type"] not in ("Film", "Home video") or collection or numbered * 2 >= len(lst)]
        if len(lst) < 3 or not _meaningful_folder(name) or low in _NOT_SERIES or season_of(name) is not None:
            continue
        if all(r["type"] == "Other video" for r in lst) and not collection and numbered * 2 < len(lst) \
                and _show_key(tidy_show(name) or "") not in known:
            continue  # a folder of odd clips is not a series
        show = tidy_show(name)
        if not show:
            continue
        show = known.get(_show_key(show), show)
        for r in lst:
            title = r["title"] or ""
            title = re.sub(r"(?i)^" + re.escape(show) + r"\s*[-–:]*\s*", "", title).strip() or title
            em = re.match(r"(?i)^(?:(?:ep|episode|part|pt)\.?\s*)?0*(\d{1,3})(?:\s*[-–:.]\s*|\s+)(.+)$", title)
            upd = {"show": show, "title": em.group(2) if em else title}
            if em:
                upd["episode"] = int(em.group(1))
            if r["type"] in ("Film", "Other video", "Home video"):
                upd["type"] = "TV series"
            conn.execute(f"UPDATE media_items SET {', '.join(k + ' = ?' for k in upd)} WHERE id = ?", (*upd.values(), r["id"]))
            changed += 1
    return changed


def tidy_shows() -> int:
    """One name per show: "The Simpsons", "the.simpsons" and "The Simpsons [" become the most used spelling.
    Episodes that only had a "Season 9" folder take the show of the folder above, or of their neighbours."""
    changed = 0
    with _conn() as conn:
        rows = conn.execute("SELECT id, show, rel_path, source_id, season, episode, user_locked FROM media_items "
                            "WHERE missing = 0 AND kind = 'video'").fetchall()
        # names that are really season folders
        for r in rows:
            if r["show"] and not r["user_locked"] and tidy_show(r["show"]) != r["show"]:
                new = tidy_show(r["show"])
                if new is None and season_of(r["show"]) is None and r["show"].strip().lower() not in _CATEGORY_FOLDERS \
                        and r["show"].strip().lower() not in GENERIC_FOLDERS:
                    continue  # a real show called "24" stays
                conn.execute("UPDATE media_items SET show = ? WHERE id = ?", (new, r["id"]))
                changed += 1
        # episodes the scanner couldn't place when it first saw them: try again with today's rules
        for r in conn.execute("SELECT id, rel_path, type, show FROM media_items WHERE missing = 0 AND kind = 'video' "
                              "AND (show IS NULL OR episode IS NULL) AND user_locked = 0 AND external_id IS NULL").fetchall():
            info = classify(r["rel_path"] or "", "video", {})
            if r["show"]:  # has a show but no episode number: take the numbers if the name now gives them ("[1.01]")
                if info.get("episode") is not None and info.get("show") and _show_key(tidy_show(info["show"]) or "") == _show_key(r["show"]):
                    conn.execute("UPDATE media_items SET season = ?, episode = ?, title = ? WHERE id = ?",
                                 (info.get("season"), info["episode"], info.get("title"), r["id"]))
                    changed += 1
                continue
            if info.get("show") and tidy_show(info["show"]):
                upd = {k: info.get(k) for k in ("show", "season", "episode", "title", "type")}
                upd["show"] = tidy_show(info["show"])
                upd["genres"] = json.dumps(info.get("genres") or [])
                conn.execute(f"UPDATE media_items SET {', '.join(k + ' = ?' for k in upd)} WHERE id = ?", (*upd.values(), r["id"]))
                changed += 1
        # episodes in "Show/Season 9/Title.m4v" with no S09E05 in the name: show from the folder above, season from the folder
        for r in conn.execute("SELECT id, show, rel_path, season, genres FROM media_items "
                              "WHERE missing = 0 AND kind = 'video' AND user_locked = 0").fetchall():
            parts = (r["rel_path"] or "").replace("\\", "/").split("/")
            folders, stem = parts[:-1], os.path.splitext(parts[-1])[0]
            sf = next((i for i in range(len(folders) - 1, 0, -1) if season_of(folders[i]) is not None
                       and _meaningful_folder(folders[i - 1])), None)
            upd: dict[str, Any] = {}
            if sf is not None:
                if not r["show"]:
                    show = tidy_show(folders[sf - 1])
                    if show:
                        upd["show"] = show
                        upd["type"] = "TV series"
                if r["season"] is None and (r["show"] or upd.get("show")):
                    upd["season"] = season_of(folders[sf])
            if sf is not None or _SXXEYY.search(stem):
                # genres that only come from an episode's title ("Treehouse of Horror") don't belong to the show
                gs = json.loads(r["genres"] or "[]")
                from_title = set(genres_from_text(stem.lower().replace("_", " ").replace(".", " "))) - \
                    set(genres_from_text(" / ".join(folders).lower().replace("_", " ")))
                keep = [g for g in gs if g not in from_title]
                if keep != gs:
                    upd["genres"] = json.dumps(keep)
            if upd:
                conn.execute(f"UPDATE media_items SET {', '.join(k + ' = ?' for k in upd)} WHERE id = ?", (*upd.values(), r["id"]))
                changed += 1
        rows = conn.execute("SELECT id, show, rel_path, source_id, season, episode, user_locked FROM media_items "
                            "WHERE missing = 0 AND kind = 'video'").fetchall()
        # show-less episodes: use what the rest of their folder tree is called
        by_tree: dict[tuple, dict[str, int]] = {}
        def trees(r):
            parts = (r["rel_path"] or "").replace("\\", "/").split("/")[:-1]
            return [(r["source_id"], "/".join(parts[:i])) for i in range(len(parts), 0, -1)]
        for r in rows:
            if r["show"]:
                for t in trees(r)[:2]:
                    by_tree.setdefault(t, {}).setdefault(r["show"], 0)
                    by_tree[t][r["show"]] += 1
        for r in rows:
            if r["show"] or r["user_locked"] or r["season"] is None and r["episode"] is None:
                continue
            for t in trees(r)[:2]:
                names = by_tree.get(t)
                if names:
                    best = max(names, key=names.get)
                    conn.execute("UPDATE media_items SET show = ? WHERE id = ?", (best, r["id"]))
                    changed += 1
                    break
        changed += _find_series(conn)
        for (acr,) in conn.execute("SELECT DISTINCT show FROM media_items WHERE show IS NOT NULL AND kind = 'video'").fetchall():
            if not re.fullmatch(r"[A-Z]{2,6}", acr or ""):
                continue
            for (rel,) in conn.execute("SELECT rel_path FROM media_items WHERE show = ? LIMIT 1", (acr,)).fetchall():
                full = next((tidy_show(f) for f in reversed(rel.split("/")[:-1]) if acr.lower() in _initials(tidy_show(f))), None)
                if full:
                    changed += conn.execute("UPDATE media_items SET show = ? WHERE show = ? AND user_locked = 0", (full, acr)).rowcount
        # titles that kept an IMDB rating or half a bracket from an earlier scan
        for r in conn.execute("SELECT id, title FROM media_items WHERE missing = 0 AND kind = 'video' AND user_locked = 0 "
                              "AND (title LIKE '%db %' OR title LIKE '% [' OR title LIKE '% (')").fetchall():
            t = re.sub(r"\s*[\[\(\{]\s*$", "", _IMDB.sub("", r["title"] or "")).strip(" -._")
            if t and t != r["title"]:
                conn.execute("UPDATE media_items SET title = ? WHERE id = ?", (t, r["id"]))
                changed += 1
        # one spelling per show
        counts: dict[str, dict[str, int]] = {}
        for r in conn.execute("SELECT show, COUNT(*) n FROM media_items WHERE missing = 0 AND show IS NOT NULL AND kind = 'video' GROUP BY show"):
            counts.setdefault(_show_key(r["show"]), {})[r["show"]] = r["n"]
        for key, names in counts.items():
            if len(names) < 2 or not key:
                continue
            best = max(names, key=lambda n: (names[n], n != n.lower(), -len(n)))
            for n in names:
                if n != best:
                    cur = conn.execute("UPDATE media_items SET show = ? WHERE show = ? AND user_locked = 0", (best, n))
                    changed += cur.rowcount
        if changed:  # keep search in step with the new names
            for r in conn.execute("SELECT * FROM media_items WHERE missing = 0 AND kind = 'video' AND show IS NOT NULL"):
                _fts_put(conn, r["id"], dict(r))
    return changed

def tidy_music() -> dict[str, int]:
    """Music scanned before the folder rules got smarter: a top folder holding lots of albums ("MUSIC TO GO TO")
    is a collection, not an artist, and album names lose FLAC, [PMEDIA], bitrates and emoji. Tags and your own
    edits are left alone."""
    fixed = 0
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, source_id, rel_path, artist, album, album_artist, year FROM media_items "
            "WHERE kind = 'audio' AND type = 'Music' AND missing = 0 AND user_locked = 0")]
        # folders that hold several album folders are collections
        kids: dict[tuple, set] = defaultdict(set)
        for r in rows:
            parts = (r["rel_path"] or "").split("/")[:-1]
            parts = [p for p in parts if not re.fullmatch(r"(?i)(?:cd|disc|disk)\s*\d+", p.strip())]
            for i in range(len(parts) - 1):
                kids[(r["source_id"], "/".join(parts[: i + 1]))].add(parts[i + 1])
        # ...but an artist folder with many albums is not: a collection's albums name several artists
        # ("Bonobo - Migration", "Khruangbin - Mordechai") or sit in artist folders of their own
        has_kids = {path for (_, path) in kids}
        collections = set()
        for (sid, path), sub_ in kids.items():
            if len(sub_) < 6:
                continue
            name = path.rsplit("/", 1)[-1].lower()
            named = {(split_artist_album(c)[0] or "").lower() for c in sub_} - {"", name}
            nested = sum(1 for c in sub_ if f"{path}/{c}" in has_kids)
            if len(named) >= 3 or nested * 2 >= len(sub_):
                collections.add((sid, name))
        for r in rows:
            parts = [p for p in (r["rel_path"] or "").split("/")[:-1]
                     if not re.fullmatch(r"(?i)(?:cd|disc|disk)\s*\d+", p.strip())]
            folder = parts[-1] if parts else ""
            new = {}
            aa = (r["album_artist"] or "").strip()
            _ny = lambda t: clean_music_name(re.sub(r"\s*[\(\[](?:19|20)\d{2}[\)\]]", "", t)).lower()
            from_folder = bool(folder) and bool(r["album"]) and _ny(r["album"])[:20] in _ny(folder)
            named, rest = split_artist_album(folder)
            if aa and (r["source_id"], aa.lower()) in collections:
                if named:
                    new["album_artist"] = named
                    if (r["artist"] or "").strip().lower() == aa.lower():
                        new["artist"] = named
                elif (r["artist"] or "").strip() and r["artist"].strip().lower() != aa.lower():
                    new["album_artist"] = r["artist"].strip()
                else:
                    new["album_artist"] = "Unknown artist"
                    if (r["artist"] or "").strip().lower() == aa.lower():
                        new["artist"] = None
            album = r["album"] or ""
            if named and from_folder and album.lower().startswith(named.lower()):  # "Artist - Album FLAC" album names
                album = re.sub(r"^.+?\s+[-–]\s+", "", album, count=1)
            if not r["year"]:
                fy = re.search(r"[\(\[]((?:19|20)\d{2})[\)\]]", folder)
                if fy and from_folder:
                    new["year"] = int(fy.group(1))
            clean = clean_music_name(re.sub(r"\s*[\(\[](?:19|20)\d{2}[\)\]]", "", album)) if album else album
            if clean != (r["album"] or ""):
                new["album"] = clean
            if new:
                conn.execute(f"UPDATE media_items SET {', '.join(k + ' = ?' for k in new)} WHERE id = ?",
                             (*new.values(), r["id"]))
                _fts_put(conn, r["id"], dict(conn.execute("SELECT * FROM media_items WHERE id = ?", (r["id"],)).fetchone()))
                fixed += 1
    if fixed:
        log.info("Tidied %d music tracks", fixed)
    return {"fixed": fixed}


AFTER_SCAN.append(tidy_shows)
AFTER_SCAN.append(tidy_music)  # callbacks run after every scan, e.g. music_hub.rebuild_albums


def scan_source(source_id: int, full: bool = False) -> None:
    while ORGANISING.is_set():  # never scan a drive while files on it are being renamed
        time.sleep(2)
    with _conn() as conn:
        src = conn.execute("SELECT * FROM media_sources WHERE id = ?", (source_id,)).fetchone()
    if not src:
        return
    root = Path(src["path"])
    SCAN.update(running=True, source_id=source_id, label=src["label"], seen=0, added=0, updated=0, removed=0,
                current="", started_at=_now(), finished_at=None, error=None)
    if not root.is_dir():
        with _conn() as conn:
            conn.execute("UPDATE media_sources SET online = 0 WHERE id = ?", (source_id,))
        SCAN.update(running=False, error=f"{root} is not available", finished_at=_now())
        return
    try:
        with _conn() as conn:
            rows = conn.execute("SELECT rel_path, size, mtime, missing FROM media_items WHERE source_id = ?",
                                (source_id,)).fetchall()
        known = {r["rel_path"]: (r["size"], r["mtime"]) for r in rows}
        was_missing = {r["rel_path"] for r in rows if r["missing"]}
        seen: set[str] = set()
        batch = 0
        last_commit = time.time()
        check = WalkCheck(root)
        stopped = False
        conn = _conn()
        try:
            for path, kind in _walk(root, check):
                if core.STOP.is_set():
                    stopped = True
                    break
                if kind == "video" and SKIP_FILE and any(f(path, root) for f in SKIP_FILE):
                    continue  # left out here, and taken off the library if it was there before
                rel = path.relative_to(root).as_posix()
                seen.add(rel)
                SCAN["seen"] += 1
                SCAN["current"] = rel
                try:
                    st = path.stat()
                except OSError:
                    continue
                if not full and known.get(rel) == (st.st_size, st.st_mtime):
                    continue
                meta = probe(path)
                info = classify(rel, kind, meta.get("tags") or {})
                _apply_rules(conn, source_id, rel, info)
                what = _upsert_item(conn, source_id, rel, kind, st.st_size, st.st_mtime, meta, info)
                SCAN[what] += 1
                batch += 1
                if batch >= 50 or time.time() - last_commit > 1.5:
                    conn.commit()   # keep the write lock short: Photos and the rest write too
                    batch = 0
                    last_commit = time.time()
            back = [r for r in was_missing if r in seen]
            if back:   # files that were missing are here again, with their progress and edits
                conn.executemany("UPDATE media_items SET missing = 0 WHERE source_id = ? AND rel_path = ?",
                                 [(source_id, r) for r in back])
            gone = [r for r in known if r not in seen]
            plan = removal_plan(len(known), len(gone), check.complete(stopped))
            if plan == "keep" and gone:
                log.warning("Scan of %s didn't finish (%s); keeping %d items it didn't reach", root,
                            "stopped" if stopped else check.first_error or "drive went away", len(gone))
                SCAN["error"] = f"The scan of {root} didn't finish, so nothing was taken off the library."
            elif plan == "hide":
                log.warning("Scan of %s: %d of %d items not found; marked missing, not removed", root, len(gone), len(known))
                conn.executemany("UPDATE media_items SET missing = 1 WHERE source_id = ? AND rel_path = ?",
                                 [(source_id, r) for r in gone])
            elif plan == "delete":
                for rel in gone:
                    row = conn.execute("SELECT id FROM media_items WHERE source_id = ? AND rel_path = ?",
                                       (source_id, rel)).fetchone()
                    if row:
                        _fts_drop(conn, row["id"])
                        conn.execute("DELETE FROM media_items WHERE id = ?", (row["id"],))
            SCAN["removed"] = len(gone) if plan in ("hide", "delete") else 0
            n = conn.execute("SELECT COUNT(*) FROM media_items WHERE source_id = ? AND missing = 0", (source_id,)).fetchone()[0]
            if check.complete(stopped):
                conn.execute("UPDATE media_sources SET last_scan_at = ?, online = 1, item_count = ? WHERE id = ?",
                             (_now(), n, source_id))
            else:
                conn.execute("UPDATE media_sources SET online = ? WHERE id = ?",
                             (1 if root.is_dir() else 0, source_id))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        log.exception("Scan of source %s failed", source_id)
        SCAN["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        for fn in AFTER_SCAN:
            try:
                fn()
            except Exception:
                log.exception("After-scan step failed")
        SCAN.update(running=False, current="", finished_at=_now())


def sync_kino_downloads() -> int:
    """Nothing to bring in from other sources in this edition."""
    return 0


def _scan_worker() -> None:
    while True:
        with _SCAN_LOCK:
            if not SCAN["queue"]:
                SCAN["worker"] = False
                return
            sid, full = SCAN["queue"].pop(0)
        scan_source(sid, full)


def queue_scan(source_id: int, full: bool = False) -> None:
    with _SCAN_LOCK:
        if (source_id, full) not in SCAN["queue"] and not (SCAN["running"] and SCAN["source_id"] == source_id):
            SCAN["queue"].append((source_id, full))
        if not SCAN.get("worker"):
            SCAN["worker"] = True
            threading.Thread(target=_scan_worker, name="medialab-scan", daemon=True).start()


# ---------------------------------------------------------------- drive watcher

DRIVES: dict[str, Any] = {"attached": [], "checked_at": None}


def _detect_once() -> None:
    drives = list_drives()
    DRIVES.update(attached=drives, checked_at=_now())
    by_serial = {d["serial"]: d for d in drives}
    with _conn() as conn:
        sources = [dict(r) for r in conn.execute("SELECT * FROM media_sources")]
    for s in sources:
        if s["volume_serial"]:
            d = by_serial.get(s["volume_serial"])
            if d:
                # Same drive, maybe a new letter: keep the folder inside it.
                old = Path(s["path"])
                rel = old.relative_to(old.anchor) if old.anchor and old.is_absolute() else Path()
                new_path = str(Path(d["path"]) / rel)
                came_back = not s["online"] or new_path != s["path"]
                if came_back:
                    with _conn() as conn:
                        conn.execute("UPDATE media_sources SET path = ?, online = 1 WHERE id = ?", (new_path, s["id"]))
                    if s["auto_scan"]:
                        log.info("Drive %s is back at %s; rescanning", s["label"], new_path)
                        queue_scan(s["id"])
            elif s["online"]:
                with _conn() as conn:
                    conn.execute("UPDATE media_sources SET online = 0 WHERE id = ?", (s["id"],))
        else:
            online = Path(s["path"]).is_dir()
            if online != bool(s["online"]):
                with _conn() as conn:
                    conn.execute("UPDATE media_sources SET online = ? WHERE id = ?", (1 if online else 0, s["id"]))
                if online and s["auto_scan"]:
                    queue_scan(s["id"])


def _detector_loop() -> None:
    time.sleep(3)
    try:
        sync_kino_downloads()
    except Exception:
        log.exception("Could not catalogue other sources")
    last_kino = time.monotonic()
    while not core.STOP.is_set():
        try:
            _detect_once()
            if time.monotonic() - last_kino > 300:
                sync_kino_downloads()
                last_kino = time.monotonic()
        except Exception:
            log.exception("Drive check failed")
        core.STOP.wait(DETECT_EVERY_SECONDS)


_detector_started = False


def start_background() -> None:
    global _detector_started
    if _detector_started or os.getenv("MEDIALAB_NO_DRIVE_WATCH") == "1":
        return
    _detector_started = True
    threading.Thread(target=_detector_loop, name="medialab-drives", daemon=True).start()
    try:  # items catalogued before titles were cleaned: re-read their names once, keeping your own edits
        with _conn() as conn:
            stale = [r[0] for r in conn.execute(
                "SELECT DISTINCT source_id FROM media_items WHERE source_id IS NOT NULL "
                "AND original_title IS NULL AND user_locked = 0")]
        for sid in stale:
            queue_scan(sid, True)
    except sqlite3.Error:
        pass


# ---------------------------------------------------------------- API: sources and drives

class AddSourceRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=1000)
    label: str | None = Field(default=None, max_length=120)
    scan: bool = True


@router.get("/sources")
def get_sources():
    with _conn() as conn:
        sources = [dict(r) for r in conn.execute("SELECT * FROM media_sources ORDER BY label")]
    known = {s["volume_serial"] for s in sources if s["volume_serial"]}
    known_paths = {os.path.normcase(s["path"]) for s in sources}
    new_drives = [d for d in DRIVES["attached"]
                  if d["serial"] not in known and os.path.normcase(d["path"]) not in known_paths and not d["system"]]
    return {"sources": sources, "new_drives": new_drives, "drives_checked_at": DRIVES["checked_at"],
            "scan": {k: v for k, v in SCAN.items() if k != "queue"} | {"queued": len(SCAN["queue"])},
            "ffprobe": bool(_ffprobe())}


@router.post("/sources", status_code=201)
def add_source(payload: AddSourceRequest):
    p = Path(payload.path.strip().strip('"')).expanduser()
    if not p.is_dir():
        raise HTTPException(status_code=400, detail=f"{p} is not a folder this computer can see.")
    p = p.resolve()
    serial = None
    for d in list_drives():
        root = d["path"]
        same = (p.anchor.upper() == root.upper()) if sys.platform == "win32" else \
            (str(p) == root or str(p).startswith(root.rstrip("/") + "/"))
        if same:
            serial = d["serial"]
            break
    label = (payload.label or "").strip() or p.name or str(p)
    with _conn() as conn:
        dup = conn.execute("SELECT id FROM media_sources WHERE path = ?", (str(p),)).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail="That folder is already a source.")
        cur = conn.execute("INSERT INTO media_sources (label, path, volume_serial, online, added_at) "
                           "VALUES (?, ?, ?, 1, ?)", (label, str(p), serial, _now()))
        sid = int(cur.lastrowid)
    if payload.scan:
        queue_scan(sid)
    return {"id": sid, "label": label, "path": str(p), "volume_serial": serial}


class UpdateSourceRequest(BaseModel):
    label: str | None = Field(default=None, max_length=120)
    auto_scan: bool | None = None


@router.patch("/sources/{source_id}")
def update_source(source_id: int, payload: UpdateSourceRequest):
    with _conn() as conn:
        if payload.label:
            conn.execute("UPDATE media_sources SET label = ? WHERE id = ?", (payload.label.strip(), source_id))
        if payload.auto_scan is not None:
            conn.execute("UPDATE media_sources SET auto_scan = ? WHERE id = ?", (1 if payload.auto_scan else 0, source_id))
    return {"ok": True}


@router.delete("/sources/{source_id}")
def delete_source(source_id: int):
    """Forget a source and its catalogue entries. The files themselves are never touched."""
    with _conn() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM media_items WHERE source_id = ?", (source_id,))]
        for i in ids:
            _fts_drop(conn, i)
        conn.execute("DELETE FROM media_items WHERE source_id = ?", (source_id,))
        conn.execute("DELETE FROM catalog_rules WHERE source_id = ?", (source_id,))
        conn.execute("DELETE FROM media_sources WHERE id = ?", (source_id,))
    return {"removed_items": len(ids)}


@router.post("/sources/{source_id}/scan")
def rescan_source(source_id: int, full: bool = False):
    queue_scan(source_id, full)
    return {"queued": True}



# ---------------------------------------------------------------- API: browse and search

def _item_out(r: sqlite3.Row | dict) -> dict[str, Any]:
    d = dict(r)
    d["genres"] = json.loads(d.get("genres") or "[]")
    d["tags"] = json.loads(d.get("tags") or "[]")
    d["stream_url"] = (f"/api/media/{d['external_id']}" if d.get("external_id")
                       else f"/api/hub/stream/{d['id']}")
    d["thumb_url"] = f"/api/hub/thumb/{d['id']}"
    d["poster_url"] = ITEM_ART.get(d["id"])
    d["online"] = bool(d.pop("source_online", 1) if "source_online" in d else 1)
    return d


def _fts_query(q: str) -> str:
    q = re.sub(r"(?i)\b(?:genre|decade|year|type|kind|in)\s*:", " ", q)  # "genre:jazz decade:90s" -> "jazz 90s"
    words = re.findall(r"[\w'-]+", q.lower())
    return " ".join(f'"{w}"*' for w in words[:8])


def _filter_sql(q: str = "", type: str = "", genre: str = "", show: str = "", artist: str = "",
                collection: str = "", source: int | None = None, kind: str = "",
                online_only: bool = False, decade: int | None = None, kids: str = "",
                person: str = "") -> tuple[str, list[Any]]:
    where, params = ["m.missing = 0"], []
    if person:  # everything by one person, whatever the files are called (attenborough.py)
        where.append("m.id IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(_person_ids(person)))
    if q.strip():
        fq = _fts_query(q)
        if fq:
            where.append("m.id IN (SELECT rowid FROM media_fts WHERE media_fts MATCH ?)")
            params.append(fq)
    if type:
        where.append("m.type = ?"); params.append(type)
    if genre:  # a family name ("Electronic", "Nature & science") also finds every genre in it
        try:
            import categories
            names = categories.members(genre, kind or None)
        except Exception:
            names = [genre]
        where.append(f"EXISTS (SELECT 1 FROM json_each(m.genres) WHERE value IN ({','.join('?' * len(names))}))")
        params.extend(names)
    if decade:
        where.append("m.year BETWEEN ? AND ?"); params.extend([decade, decade + 9])
    if kids in ("only", "no"):  # kids' things live in their own area: "no" leaves them out, "only" shows just them
        where.append(("" if kids == "only" else "NOT ") + KIDS_SQL)
    if show:
        where.append("m.show = ?"); params.append(show)
    if artist:
        where.append("m.artist = ?"); params.append(artist)
    if collection:
        where.append("m.collection = ?"); params.append(collection)
    if source is not None:
        where.append("m.source_id = ?"); params.append(source)
    if kind:
        where.append("m.kind = ?"); params.append(kind)
    if online_only:
        where.append("(m.source_id IS NULL OR s.online = 1)")
    return " AND ".join(where), params


KIDS_SQL = "EXISTS (SELECT 1 FROM json_each(m.genres) WHERE value = 'Kids')"


def _person_ids(person: str) -> list[int]:
    import attenborough
    if person.strip().lower() not in (attenborough.PERSON.lower(), "attenborough"):
        return []
    with _conn() as conn:
        return attenborough.item_ids(conn)


@router.get("/attenborough")
def attenborough_report():
    """What the David Attenborough channel plays, per programme, and his programmes not in the library."""
    import attenborough
    with _conn() as conn:
        return attenborough.report(conn)

SORTS = {
    "recent": "m.added_at DESC, m.id DESC",
    "title": "m.title COLLATE NOCASE",
    "show": "m.show COLLATE NOCASE, m.season, m.episode, m.title COLLATE NOCASE",
    "album": "m.artist COLLATE NOCASE, m.album COLLATE NOCASE, m.track, m.title COLLATE NOCASE",
    "longest": "m.duration DESC",
    "year": "m.year DESC, m.title COLLATE NOCASE",
}


@router.get("/items")
@one_at_a_time
def list_items(q: str = Query(default="", max_length=200), type: str = "", genre: str = "", show: str = "",
               artist: str = "", collection: str = "", source: int | None = None, kind: str = "",
               online_only: bool = False, sort: str = "recent",
               limit: int = Query(default=60, ge=1, le=500), offset: int = Query(default=0, ge=0),
               group: bool = False, decade: int | None = None, kids: str = "", person: str = ""):
    clause, params = _filter_sql(q, type, genre, show, artist, collection, source, kind, online_only, decade, kids,
                                 person=person)
    if group and not show:
        with _conn() as conn:
            entries = _grouped_query(conn, clause, params, sort)
        return {"total": len(entries), "items": entries[offset:offset + limit]}
    order = SORTS.get(sort, SORTS["recent"])
    with _conn() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM media_items m LEFT JOIN media_sources s ON s.id = m.source_id "
                             f"WHERE {clause}", params).fetchone()[0]
        rows = conn.execute(
            f"""SELECT m.*, s.label AS source_label, COALESCE(s.online, 1) AS source_online
                FROM media_items m LEFT JOIN media_sources s ON s.id = m.source_id
                WHERE {clause} ORDER BY {order} LIMIT ? OFFSET ?""", params + [limit, offset]).fetchall()
    return {"total": total, "items": [_item_out(r) for r in rows]}


@router.get("/facets")
@one_at_a_time
def facets(q: str = Query(default="", max_length=200), type: str = "", genre: str = "", kind: str = "",
           decade: int | None = None, kids: str = "", person: str = ""):
    clause, params = _filter_sql(q, type, genre, kind=kind, decade=decade, kids=kids, person=person)
    base = f"FROM media_items m LEFT JOIN media_sources s ON s.id = m.source_id WHERE {clause}"
    with _conn() as conn:
        types = [dict(r) for r in conn.execute(f"SELECT m.type AS name, COUNT(*) AS n {base} GROUP BY m.type ORDER BY n DESC", params)]
        genres = [dict(r) for r in conn.execute(
            f"SELECT j.value AS name, COUNT(*) AS n {base.replace('WHERE', ', json_each(m.genres) j WHERE', 1)} "
            f"GROUP BY j.value ORDER BY n DESC", params)]
        shows = [dict(r) for r in conn.execute(
            f"SELECT m.show AS name, COUNT(*) AS n {base} AND m.show IS NOT NULL GROUP BY m.show ORDER BY n DESC LIMIT 40", params)]
        artists = [dict(r) for r in conn.execute(
            f"SELECT m.artist AS name, COUNT(*) AS n {base} AND m.artist IS NOT NULL GROUP BY m.artist ORDER BY n DESC LIMIT 40", params)]
        total = conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
        decades = [dict(r) for r in conn.execute(
            f"SELECT (m.year / 10) * 10 AS decade, COUNT(*) AS n {base} AND m.year BETWEEN 1880 AND 2100 "
            f"GROUP BY decade ORDER BY decade DESC", params)]
    families: list[dict[str, Any]] = []
    try:  # genres grouped into families (categories.py), biggest first
        import categories
        fam: dict[str, dict[str, Any]] = {}
        for g in genres:
            f = categories.family(g["name"], kind or "video") or "Other"
            e = fam.setdefault(f, {"name": f, "n": 0, "genres": []})
            e["n"] += g["n"]; e["genres"].append(g["name"])
        families = sorted(fam.values(), key=lambda x: -x["n"])
    except Exception:
        pass
    return {"total": total, "types": types, "genres": genres, "shows": shows, "artists": artists,
            "decades": [d | {"name": f"{d['decade']}s"} for d in decades], "families": families,
            "all_types": TYPES, "all_genres": sorted(GENRE_WORDS)}


# ---------------------------------------------------------------- grouping
# The library shows one card per show (or album) instead of one per
# episode. A show is grouped when it has two or more items in view, or season numbers.

def _rows(conn, sql: str, params=()) -> list:
    return conn.execute(sql, params).fetchall()


def _sel(clause: str) -> str:
    return (f"SELECT m.*, s.label AS source_label, COALESCE(s.online, 1) AS source_online "
            f"FROM media_items m LEFT JOIN media_sources s ON s.id = m.source_id WHERE {clause}")


def _ep_key(it: dict) -> tuple:
    return (it.get("season") if it.get("season") is not None else 9999,
            it.get("episode") if it.get("episode") is not None else 99999,
            it.get("year") or 9999, (it.get("title") or "").lower(), it.get("added_at") or "")


def _group(items: list[dict]) -> list[dict]:
    """Collapse episodes into show cards and songs into album cards; keep order of first appearance."""
    shows: dict[str, list[dict]] = {}
    albums: dict[int, list[dict]] = {}
    for it in items:
        if it["kind"] == "audio" and it.get("album_id"):
            albums.setdefault(it["album_id"], []).append(it)
        elif it.get("show"):
            shows.setdefault(it["show"], []).append(it)
    out, done = [], set()
    for it in items:
        if it["kind"] == "audio" and it.get("album_id"):
            key = ("a", it["album_id"])
            if key in done:
                continue
            done.add(key)
            grp = albums[it["album_id"]]
            artists = {g.get("album_artist") or g.get("artist") for g in grp} - {None}
            out.append({"group": "album", "id": f"album:{it['album_id']}", "album_id": it["album_id"],
                        "title": it.get("album") or it["title"],
                        "artist": (artists.pop() if len(artists) == 1 else "Various Artists") if artists else "",
                        "count": len(grp), "year": it.get("year"), "type": it["type"],
                        "added_at": max(g.get("added_at") or "" for g in grp),
                        "duration": sum(g.get("duration") or 0 for g in grp),
                        "thumb_url": f"/api/music/cover/{it['album_id']}"})
            continue
        grp = shows.get(it.get("show") or "")
        if grp and (len(grp) > 1 or any(g.get("season") is not None for g in grp)):
            key = ("s", it["show"])
            if key in done:
                continue
            done.add(key)
            eps = sorted(grp, key=_ep_key)
            seasons = sorted({g["season"] for g in grp if g.get("season") is not None})
            genres: dict[str, int] = {}
            for g in grp:
                for x in g.get("genres") or []:
                    genres[x] = genres.get(x, 0) + 1
            newest = max(grp, key=lambda g: g.get("added_at") or "")
            channel = all(g.get("external_id") for g in grp) and not seasons
            out.append({"group": "show", "id": "show:" + it["show"], "title": it["show"], "count": len(grp),
                        "seasons": seasons, "channel": channel, "type": newest["type"],
                        "types": sorted({g["type"] for g in grp}),
                        "genres": [k for k in sorted(genres, key=lambda k: -genres[k]) if genres[k] * 2.5 >= len(grp)][:3],
                        "year": min((g["year"] for g in grp if g.get("year")), default=None),
                        "added_at": newest.get("added_at") or "",
                        "duration": sum(g.get("duration") or 0 for g in grp),
                        "online": any(g.get("online") for g in grp),
                        "first_id": eps[0]["id"], "thumb_url": eps[0]["thumb_url"], "poster_url": SHOW_ART.get(it["show"])})
            continue
        d = dict(it); d["group"] = "item"
        out.append(d)
    return out


def _mix_key(e):
    """A different order every day, the same all day: so the home panels show a fresh handful each day."""
    import hashlib, datetime
    seed = f"{datetime.date.today().isoformat()}|{e.get('title') or ''}|{e.get('id') or ''}"
    return hashlib.md5(seed.encode()).hexdigest()


GROUP_SORTS = {
    "mix": (_mix_key, False),
    "recent": (lambda e: e.get("added_at") or "", True),
    "title": (lambda e: (e.get("title") or "").lower(), False),
    "show": (lambda e: (e.get("title") or "").lower(), False),
    "album": (lambda e: ((e.get("artist") or "").lower(), (e.get("title") or "").lower()), False),
    "year": (lambda e: e.get("year") or 0, True),
    "longest": (lambda e: e.get("duration") or 0, True),
}


def _grouped_query(conn, clause: str, params: list, sort: str) -> list[dict]:
    rows = [_item_out(r) for r in _rows(conn, _sel(clause) + f" ORDER BY {SORTS.get(sort, SORTS['recent'])}", params)]
    entries = _group(rows)
    key, rev = GROUP_SORTS.get(sort, GROUP_SORTS["recent"])
    entries.sort(key=key, reverse=rev)
    return entries


@router.get("/categories")
@one_at_a_time
def categories(kind: str = "", kids: str = ""):
    """The library's categories (types) with title counts, a few pictures, and their top genres."""
    kf = kind if kind in ("video", "audio") else ""
    out = []
    with _conn() as conn:
        clause, params = _filter_sql(kind=kf, kids=kids)
        rows = [_item_out(r) for r in _rows(conn, _sel(clause) + " ORDER BY m.added_at DESC, m.id DESC", params)]
    by_type: dict[str, list[dict]] = {}
    for r in rows:
        by_type.setdefault(r["type"], []).append(r)
    for t, items in by_type.items():
        entries = _group(items)
        genres: dict[str, int] = {}
        for it in items:
            for g in it.get("genres") or []:
                genres[g] = genres.get(g, 0) + 1
        out.append({"name": t, "items": len(items), "titles": len(entries),
                    "shows": sum(1 for e in entries if e["group"] == "show"),
                    "albums": sum(1 for e in entries if e["group"] == "album"),
                    "pictures": [e["thumb_url"] for e in entries[:4]],
                    "genres": [{"name": g, "n": n} for g, n in sorted(genres.items(), key=lambda x: -x[1])[:5]]})
    out.sort(key=lambda c: -c["items"])
    genres_all: dict[str, int] = {}
    for r in rows:
        for g in r.get("genres") or []:
            genres_all[g] = genres_all.get(g, 0) + 1
    return {"categories": out, "genres": [{"name": g, "n": n} for g, n in sorted(genres_all.items(), key=lambda x: -x[1])]}


@router.get("/show")
def show_detail(name: str = Query(..., max_length=200), kind: str = ""):
    """One show: its seasons and episodes in order."""
    clause, params = _filter_sql(show=name, kind=kind if kind in ("video", "audio") else "")
    with _conn() as conn:
        items = [_item_out(r) for r in _rows(conn, _sel(clause), params)]
    if not items:
        raise HTTPException(status_code=404, detail="That show isn't in the library.")
    items.sort(key=_ep_key)
    seasons: dict[Any, list[dict]] = {}
    for it in items:
        seasons.setdefault(it.get("season"), []).append(it)
    entry = _group(items)[0] if len(items) > 1 or items[0].get("season") is not None else None
    return {"show": name, "count": len(items),
            "summary": entry or {"title": name, "count": 1, "genres": items[0].get("genres") or [], "type": items[0]["type"],
                                 "channel": bool(items[0].get("external_id")), "duration": items[0].get("duration") or 0},
            "seasons": [{"season": k, "items": v} for k, v in sorted(seasons.items(), key=lambda kv: (kv[0] is None, kv[0] or 0))]}


@router.get("/shelves")
@one_at_a_time
def shelves(kind: str = "", group: bool = False, kids: str = ""):
    """The rows for the browse page: continue, recent, then one row per type and top genres."""
    out = []
    if group:
        return {"shelves": _grouped_shelves(kind, kids)}
    with _conn() as conn:
        def row(title: str, sql: str, params: list[Any], link: dict[str, str]) -> None:
            items = [_item_out(r) for r in _rows(conn, sql, params)]
            if items:
                out.append({"title": title, "items": items, "link": link})
        sel = ("SELECT m.*, s.label AS source_label, COALESCE(s.online, 1) AS source_online "
               "FROM media_items m LEFT JOIN media_sources s ON s.id = m.source_id WHERE m.missing = 0 ")
        kf = "AND m.kind = ? " if kind in ("video", "audio") else ""
        kp = [kind] if kf else []
        sel += kf
        row("Recently added", sel + "ORDER BY m.added_at DESC, m.id DESC LIMIT 24", kp, {"sort": "recent"})
        for t in conn.execute("SELECT type, COUNT(*) n FROM media_items m WHERE missing = 0 " + kf + "GROUP BY type ORDER BY n DESC", kp):
            row(t["type"], sel + "AND m.type = ? ORDER BY m.added_at DESC LIMIT 24", kp + [t["type"]], {"type": t["type"]})
        for g in conn.execute("SELECT j.value AS g, COUNT(*) n FROM media_items m, json_each(m.genres) j "
                              "WHERE m.missing = 0 " + kf + "GROUP BY j.value ORDER BY n DESC LIMIT 6", kp):
            row(g["g"], sel + "AND EXISTS (SELECT 1 FROM json_each(m.genres) WHERE value = ?) "
                "ORDER BY m.added_at DESC LIMIT 24", kp + [g["g"]], {"genre": g["g"]})
    return {"shelves": out}



def _grouped_shelves(kind: str, kids: str = "") -> list[dict]:
    """Recently added, then one row per category, each with shows and albums collapsed."""
    kf = kind if kind in ("video", "audio") else ""
    clause, params = _filter_sql(kind=kf, kids=kids)
    with _conn() as conn:
        entries = _grouped_query(conn, clause, params, "recent")
    out = []
    if entries:
        out.append({"title": "Recently added", "items": entries[:30], "link": {"sort": "recent"}})
    order: dict[str, int] = {}
    for e in entries:
        order[e["type"]] = order.get(e["type"], 0) + (e.get("count") or 1)
    for t in sorted(order, key=lambda k: -order[k]):
        row = [e for e in entries if e["type"] == t][:30]
        out.append({"title": t, "items": row, "link": {"type": t}})
    return out


@router.get("/items/{item_id}")
def get_item(item_id: int):
    with _conn() as conn:
        r = conn.execute("""SELECT m.*, s.label AS source_label, COALESCE(s.online, 1) AS source_online
                            FROM media_items m LEFT JOIN media_sources s ON s.id = m.source_id
                            WHERE m.id = ?""", (item_id,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Item not found.")
    return {"item": _item_out(r)}


@router.get("/by-download/{download_id}")
def item_for_download(download_id: int):
    """The library item for an item from another source, cataloguing it first if it is new."""
    with _conn() as conn:
        r = conn.execute("SELECT id FROM media_items WHERE external_id = ?", (download_id,)).fetchone()
    if not r:
        sync_kino_downloads()
        with _conn() as conn:
            r = conn.execute("SELECT id FROM media_items WHERE external_id = ?", (download_id,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="That download isn't in the library yet.")
    return get_item(r["id"])


class UpdateItemRequest(BaseModel):
    title: str | None = Field(default=None, max_length=300)
    type: str | None = None
    genres: list[str] | None = None
    show: str | None = Field(default=None, max_length=200)
    collection: str | None = Field(default=None, max_length=120)
    year: int | None = None


@router.patch("/items/{item_id}")
def update_item(item_id: int, payload: UpdateItemRequest):
    fields: dict[str, Any] = {}
    for k in ("title", "type", "show", "collection", "year"):
        v = getattr(payload, k)
        if v is not None:
            fields[k] = v.strip() if isinstance(v, str) else v
            if fields[k] == "":
                fields[k] = None
    if payload.genres is not None:
        fields["genres"] = json.dumps([g.strip() for g in payload.genres if g.strip()][:8])
    if not fields:
        raise HTTPException(status_code=400, detail="Nothing to change.")
    fields["user_locked"] = 1
    with _conn() as conn:
        if not conn.execute("SELECT 1 FROM media_items WHERE id = ?", (item_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Item not found.")
        conn.execute(f"UPDATE media_items SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                     (*fields.values(), item_id))
        row = conn.execute("SELECT * FROM media_items WHERE id = ?", (item_id,)).fetchone()
        _fts_put(conn, item_id, dict(row))
    return {"item": _item_out(row)}


class ShowKidsRequest(BaseModel):
    show: str = Field(..., min_length=1, max_length=200)
    kids: bool = True


@router.post("/show/kids")
def mark_show_kids(payload: ShowKidsRequest):
    """Mark a whole show as for kids, or not: adds or removes the Kids genre on every
    episode, so it joins the Kids shelf and the Kids TV mixes. Locked like any edit, so a rescan keeps it."""
    n = 0
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM media_items WHERE show = ? AND missing = 0", (payload.show,)).fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="That show isn't in the library.")
        for r in rows:
            g = [x for x in json.loads(r["genres"] or "[]") if x != "Kids"]
            if payload.kids:
                g = ["Kids"] + g
            g = g[:8]
            if g == json.loads(r["genres"] or "[]"):
                continue
            conn.execute("UPDATE media_items SET genres = ?, user_locked = 1 WHERE id = ?", (json.dumps(g), r["id"]))
            _fts_put(conn, r["id"], dict(conn.execute("SELECT * FROM media_items WHERE id = ?", (r["id"],)).fetchone()))
            n += 1
    return {"ok": True, "show": payload.show, "kids": payload.kids, "items_updated": n}


class RuleRequest(BaseModel):
    source_id: int | None = None
    path_prefix: str = Field(..., max_length=1000)
    type: str | None = None
    genres: list[str] = []
    collection: str | None = None
    apply_now: bool = True


@router.get("/rules")
def get_rules():
    with _conn() as conn:
        return {"rules": [dict(r) | {"genres": json.loads(r["genres"] or "[]")}
                          for r in conn.execute("SELECT * FROM catalog_rules ORDER BY path_prefix")]}


@router.post("/rules", status_code=201)
def add_rule(payload: RuleRequest):
    prefix = payload.path_prefix.replace("\\", "/").strip("/")
    with _conn() as conn:
        cur = conn.execute("INSERT INTO catalog_rules (source_id, path_prefix, type, genres, collection, created_at) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           (payload.source_id, prefix, payload.type or None, json.dumps(payload.genres),
                            payload.collection or None, _now()))
        rid = int(cur.lastrowid)
        changed = 0
        if payload.apply_now:
            like = prefix.lower() + "/%"
            rows = conn.execute("SELECT * FROM media_items WHERE user_locked = 0 AND source_id IS ? "
                                "AND (lower(rel_path) = ? OR lower(rel_path) LIKE ?)",
                                (payload.source_id, prefix.lower(), like)).fetchall()
            for r in rows:
                info = {"type": r["type"], "genres": json.loads(r["genres"] or "[]"), "collection": r["collection"]}
                _apply_rules(conn, payload.source_id, r["rel_path"], info)
                conn.execute("UPDATE media_items SET type = ?, genres = ?, collection = ? WHERE id = ?",
                             (info["type"], json.dumps(info["genres"]), info.get("collection"), r["id"]))
                _fts_put(conn, r["id"], dict(conn.execute("SELECT * FROM media_items WHERE id = ?", (r["id"],)).fetchone()))
                changed += 1
    return {"id": rid, "applied_to": changed}


@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: int):
    with _conn() as conn:
        conn.execute("DELETE FROM catalog_rules WHERE id = ?", (rule_id,))
    return {"ok": True}


# ---------------------------------------------------------------- API: files

def _item_path(item_id: int) -> tuple[dict[str, Any], Path]:
    with _conn() as conn:
        r = conn.execute("SELECT m.*, s.path AS source_path FROM media_items m "
                         "LEFT JOIN media_sources s ON s.id = m.source_id WHERE m.id = ?", (item_id,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Item not found.")
    r = dict(r)
    if r.get("external_id"):
        p = core._media_or_404(r["external_id"], "file_path")
        return r, p
    root = Path(r["source_path"] or "")
    p = (root / r["rel_path"]).resolve()
    try:
        ok = p.is_file() and p.is_relative_to(root.resolve())
    except OSError:
        ok = False
    if not ok:
        raise HTTPException(status_code=404, detail="That drive or file is not available right now.")
    return r, p


@router.get("/stream/{item_id}")
def stream_item(item_id: int, request: Request):
    _, p = _item_path(item_id)
    return core._ranged_file_response(p, request.headers.get("range"))


# Thumbnails are made with ffmpeg the first time they are asked for. A page can ask for a hundred at once, so only two
# are made at a time (the others wait without holding up the rest of the server), and a video that gives no picture
# is not tried again for a day.
_THUMB_GATE: "asyncio.Semaphore | None" = None
THUMB_RETRY_AFTER = 24 * 3600


def _thumb_cached(cached: Path):
    if cached.is_file() and cached.stat().st_size > 0:
        return FileResponse(cached, headers={"Cache-Control": "private, max-age=86400"})
    return None


@router.get("/thumb/{item_id}")
async def thumb(item_id: int):
    global _THUMB_GATE
    cached = CACHE_DIR / "thumbs" / f"{item_id}.jpg"
    hit = _thumb_cached(cached)
    if hit:
        return hit
    miss = cached.with_suffix(".none")
    if miss.is_file() and time.time() - miss.stat().st_mtime < THUMB_RETRY_AFTER:
        raise HTTPException(status_code=404, detail="No thumbnail for this item.")
    if _THUMB_GATE is None:
        _THUMB_GATE = asyncio.Semaphore(2)
    async with _THUMB_GATE:
        hit = _thumb_cached(cached)   # made while this one waited
        if hit:
            return hit
        return await run_in_threadpool(_make_thumb, item_id, cached, miss)


def _make_thumb(item_id: int, cached: Path, miss: Path):
    r, p = _item_path(item_id)
    if r.get("external_id"):
        try:
            tp = core._media_or_404(r["external_id"], "thumb_path")
            return FileResponse(tp, headers={"Cache-Control": "private, max-age=86400"})
        except HTTPException:
            pass
    ff = shutil.which("ffmpeg")
    if not ff:
        raise HTTPException(status_code=404, detail="No thumbnail (ffmpeg not installed).")
    cached.parent.mkdir(parents=True, exist_ok=True)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if r["kind"] == "audio":
        cmd = [ff, "-v", "error", "-y", "-i", str(p), "-an", "-frames:v", "1", "-vf", "scale=320:-2", str(cached)]
    else:
        at = max(5.0, (r.get("duration") or 60) * 0.12)
        cmd = [ff, "-v", "error", "-y", "-ss", f"{at:.1f}", "-i", str(p), "-frames:v", "1",
               "-vf", "scale=320:-2", "-q:v", "4", str(cached)]
    try:
        subprocess.run(cmd, capture_output=True, timeout=30, creationflags=flags)
    except Exception:
        pass
    hit = _thumb_cached(cached)
    if hit:
        miss.unlink(missing_ok=True)
        return hit
    cached.unlink(missing_ok=True)
    try:
        miss.touch()
    except OSError:
        pass
    raise HTTPException(status_code=404, detail="No thumbnail for this item.")


# ---------------------------------------------------------------- saved channels (selections) from the catalogue

class HubChannelRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    q: str = ""
    type: str = ""
    genre: str = ""
    show: str = ""
    artist: str = ""
    collection: str = ""
    person: str = ""


@router.get("/channels")
def get_hub_channels():
    with _conn() as conn:
        return {"channels": [dict(r) | {"filter": json.loads(r["filter"])}
                             for r in conn.execute("SELECT * FROM hub_channels ORDER BY name")]}


@router.post("/channels", status_code=201)
def add_hub_channel(payload: HubChannelRequest):
    flt = {k: getattr(payload, k) for k in ("q", "type", "genre", "show", "artist", "collection", "person")
           if getattr(payload, k)}
    with _conn() as conn:
        conn.execute("INSERT INTO hub_channels (name, filter, created_at) VALUES (?, ?, ?) "
                     "ON CONFLICT(name) DO UPDATE SET filter = excluded.filter",
                     (payload.name.strip(), json.dumps(flt), _now()))
    return {"ok": True}


@router.delete("/channels/{channel_id}")
def delete_hub_channel(channel_id: int):
    with _conn() as conn:
        conn.execute("DELETE FROM hub_channels WHERE id = ?", (channel_id,))
    return {"ok": True}


