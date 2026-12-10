"""MediaLab: Photos.

Finds the photos on your library drives and keeps them in a section of their own (they never appear among
films, shows or music). Each photo's date taken, camera, size and GPS position are read from its EXIF data;
when a photo has none, the date comes from the file name (IMG_20230101_120000, PXL_…, WhatsApp IMG-20230101-WA…,
"2023-01-01 12.00.00"), and only then from the file's own date. The timeline is grouped by year, month and
event (photos taken close together).

Curating: mark favourites, hide photos, tag them (people, places, anything), and leave whole folders out.
Slideshows are saved selections (favourites only, certain years, tags, folders in or out, cameras) played
shuffled or in order, on any screen including the TV.

No extra packages are needed. EXIF is read directly from JPEG/TIFF files; Pillow is used when installed
(also for HEIC with pillow-heif); thumbnails are made by Pillow or by ffmpeg, or the original is sent.

Endpoints under /api/photos.
"""
from __future__ import annotations

import json
import logging
import asyncio
import os
import random
import re
import shutil
import struct
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

import media_hub

log = logging.getLogger("medialab.photos")
DISK_JOB = threading.Lock()   # one background job reads the drives at a time: thumbnails, video details or a move
_LOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
router = APIRouter(prefix="/api/photos", tags=["photos"])

PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif", ".tif", ".tiff", ".bmp", ".dng", ".avif"}
WEB_OK = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"}
THUMBS = media_hub.CACHE_DIR / "photo_thumbs"
MIN_BYTES = 30_000          # icons, album art and web scraps are smaller than any real photo
EVENT_GAP = timedelta(hours=4)
NOT_PHOTO_DIRS = {"covers", "artwork", "scans", "album art", "thumbnails", ".thumbnails", "thumbs", "cache", "icons",
                  "assets", "screenshots_tmp", "hub_cache", "posters", "fanart", "metadata", ".medialab"}
CAMERA_DIRS = {"dcim", "camera", "camera roll", "100apple", "101apple", "100andro", "100media", "photos", "pictures",
               "my pictures", "images", "img", "phone", "iphone", "android", "whatsapp images", "sent", "export", "exports"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS photo_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id INTEGER NOT NULL,
  rel_path TEXT NOT NULL,
  size INTEGER, mtime REAL,
  taken_at TEXT,                  -- local time the photo was taken, 'YYYY-MM-DD HH:MM:SS'
  date_source TEXT,               -- exif | name | file
  width INTEGER, height INTEGER, orientation INTEGER,
  make TEXT, model TEXT, lat REAL, lon REAL,
  folder TEXT,
  favourite INTEGER NOT NULL DEFAULT 0,
  hidden INTEGER NOT NULL DEFAULT 0,
  tags TEXT NOT NULL DEFAULT '[]',
  missing INTEGER NOT NULL DEFAULT 0,
  added_at TEXT NOT NULL,
  UNIQUE(source_id, rel_path)
);
CREATE INDEX IF NOT EXISTS photo_items_taken ON photo_items(taken_at);
CREATE TABLE IF NOT EXISTS photo_folder_override (source_id INTEGER NOT NULL, folder TEXT NOT NULL, is_photo INTEGER NOT NULL, PRIMARY KEY (source_id, folder));
CREATE TABLE IF NOT EXISTS photo_excluded_folders (source_id INTEGER NOT NULL, folder TEXT NOT NULL, PRIMARY KEY (source_id, folder));
CREATE TABLE IF NOT EXISTS photo_sources (   -- folders you chose for photos (any drive), apart from the library's
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  label TEXT NOT NULL,
  path TEXT NOT NULL UNIQUE,
  added_at TEXT NOT NULL,
  last_scan_at TEXT
);
-- Every place photos come from. Library drives keep their id; chosen photo folders use -id.
CREATE VIEW IF NOT EXISTS photo_roots AS
  SELECT id, label, path, online, 0 AS chosen FROM media_sources
  UNION ALL SELECT -id, label, path, 1, 1 FROM photo_sources;
CREATE TABLE IF NOT EXISTS photo_uploads (     -- files sent from a phone, so the same one isn't saved twice
  sha256 TEXT PRIMARY KEY,
  path TEXT NOT NULL,
  size INTEGER NOT NULL,
  uploaded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS photo_shows (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  rules TEXT NOT NULL,            -- JSON: see ShowRules
  created_at TEXT NOT NULL
);
"""

SCAN: dict[str, Any] = {"running": False, "seen": 0, "added": 0, "updated": 0, "removed": 0, "current": "", "finished_at": None, "error": None}
_lock = threading.Lock()


def _conn():
    return media_hub._conn()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_NEW_COLS = {"is_photo": "INTEGER", "score": "INTEGER", "why": "TEXT", "override": "INTEGER", "near_media": "INTEGER",
             "kind": "TEXT NOT NULL DEFAULT 'photo'", "duration": "REAL", "vcodec": "TEXT", "acodec": "TEXT", "hdr": "INTEGER",
             "smooth": "TEXT"}   # path of the 1080p copy for smooth playback ('-' = couldn't be made)


def ensure_schema() -> None:
    with _conn() as conn:
        conn.executescript(SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_items)")}
        for c, t in _NEW_COLS.items():
            if c not in cols:
                conn.execute(f"ALTER TABLE photo_items ADD COLUMN {c} {t}")
        if not conn.execute("SELECT 1 FROM photo_shows LIMIT 1").fetchone():
            for name, rules in (("All photos", {}), ("Favourites", {"favourites": True}),
                                ("This day in past years", {"on_this_day": True})):
                conn.execute("INSERT INTO photo_shows(name, rules, created_at) VALUES(?, ?, ?)", (name, json.dumps(rules), _now()))


# ---------------------------------------------------------------- reading EXIF without extra packages

_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}


def _ifd(data: bytes, off: int, end: str, base: int) -> dict[int, Any]:
    out: dict[int, Any] = {}
    try:
        n = struct.unpack_from(end + "H", data, base + off)[0]
    except struct.error:
        return out
    for i in range(min(n, 400)):
        p = base + off + 2 + i * 12
        try:
            tag, typ, cnt = struct.unpack_from(end + "HHI", data, p)
        except struct.error:
            break
        size = _TYPE_SIZE.get(typ, 1) * cnt
        vp = p + 8 if size <= 4 else base + struct.unpack_from(end + "I", data, p + 8)[0]
        try:
            if typ == 2:
                val: Any = data[vp:vp + cnt].split(b"\0", 1)[0].decode("utf-8", "replace").strip()
            elif typ == 3:
                val = struct.unpack_from(end + "H" * cnt, data, vp) if cnt <= 8 else None
            elif typ in (4, 9):
                val = struct.unpack_from(end + ("I" if typ == 4 else "i") * cnt, data, vp) if cnt <= 8 else None
            elif typ in (5, 10):
                if cnt > 8:
                    val = None
                else:
                    raw = struct.unpack_from(end + ("II" if typ == 5 else "ii") * cnt, data, vp)
                    val = tuple(raw[k] / raw[k + 1] if raw[k + 1] else 0 for k in range(0, len(raw), 2))
            else:
                val = None
        except struct.error:
            val = None
        if isinstance(val, tuple) and len(val) == 1:
            val = val[0]
        out[tag] = val
    return out


def _tiff(data: bytes, base: int) -> dict[str, Any]:
    end = "<" if data[base:base + 2] == b"II" else ">"
    first = struct.unpack_from(end + "I", data, base + 4)[0]
    ifd0 = _ifd(data, first, end, base)
    exif = _ifd(data, ifd0[0x8769], end, base) if isinstance(ifd0.get(0x8769), int) else {}
    gps = _ifd(data, ifd0[0x8825], end, base) if isinstance(ifd0.get(0x8825), int) else {}
    out: dict[str, Any] = {"make": ifd0.get(0x010F), "model": ifd0.get(0x0110), "orientation": ifd0.get(0x0112),
                           "taken": exif.get(0x9003) or exif.get(0x9004) or ifd0.get(0x0132),
                           "width": exif.get(0xA002), "height": exif.get(0xA003)}
    try:
        lat, lon = gps.get(2), gps.get(4)
        if isinstance(lat, tuple) and isinstance(lon, tuple) and len(lat) == 3 and len(lon) == 3:
            la = lat[0] + lat[1] / 60 + lat[2] / 3600
            lo = lon[0] + lon[1] / 60 + lon[2] / 3600
            if str(gps.get(1) or "N").upper().startswith("S"):
                la = -la
            if str(gps.get(3) or "E").upper().startswith("W"):
                lo = -lo
            if (la, lo) != (0, 0) and abs(la) <= 90 and abs(lo) <= 180:
                out["lat"], out["lon"] = round(la, 6), round(lo, 6)
    except (TypeError, ZeroDivisionError):
        pass
    return out


def read_meta(path: Path) -> dict[str, Any]:
    """Date taken, camera, size, orientation and GPS from a photo, as far as the file says."""
    ext = path.suffix.lower()
    out: dict[str, Any] = {}
    try:
        with open(path, "rb") as f:
            head = f.read(256 * 1024)
    except OSError:
        return out
    try:
        if head[:2] == b"\xff\xd8":                      # JPEG: walk the markers
            i = 2
            while i + 4 < len(head):
                if head[i] != 0xFF:
                    break
                marker = head[i + 1]
                seg = struct.unpack(">H", head[i + 2:i + 4])[0]
                if marker == 0xE1 and head[i + 4:i + 10] == b"Exif\0\0" and "taken" not in out:
                    out.update({k: v for k, v in _tiff(head, i + 10).items() if v is not None})
                elif marker in (0xC0, 0xC1, 0xC2) and not out.get("width"):
                    out["height"], out["width"] = struct.unpack(">HH", head[i + 5:i + 9])
                if marker == 0xDA:
                    break
                i += 2 + seg
        elif head[:4] in (b"II*\0", b"MM\0*"):           # TIFF and most raw files (DNG)
            out.update({k: v for k, v in _tiff(head, 0).items() if v is not None})
        elif head[:8] == b"\x89PNG\r\n\x1a\n":
            out["width"], out["height"] = struct.unpack(">II", head[16:24])
        elif ext in (".heic", ".heif", ".avif"):
            k = head.find(b"Exif\0\0")
            if k >= 0:
                out.update({k2: v for k2, v in _tiff(head, k + 6).items() if v is not None})
    except Exception:
        pass
    if "taken" not in out:
        try:  # Pillow, when it's there, reads more formats (pillow-heif adds HEIC)
            from PIL import Image  # type: ignore
            try:
                import pillow_heif  # type: ignore
                pillow_heif.register_heif_opener()
            except Exception:
                pass
            with Image.open(path) as im:
                out.setdefault("width", im.width)
                out.setdefault("height", im.height)
                ex = im.getexif()
                t = ex.get(0x9003) or ex.get_ifd(0x8769).get(0x9003) or ex.get(0x0132)
                if t:
                    out["taken"] = str(t)
                out.setdefault("make", ex.get(0x010F))
                out.setdefault("model", ex.get(0x0110))
        except Exception:
            pass
    return out


_NAME_DATES = [
    re.compile(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})[_\-. ]?(\d{2})(\d{2})(\d{2})\d{0,3}(?!\d)"),         # IMG_20230101_120000, PXL_20230101_120000123
    re.compile(r"(?<!\d)((?:19|20)\d{2})-(\d{2})-(\d{2})[ _T](\d{2})[.\-:](\d{2})[.\-:](\d{2})"),    # 2023-01-01 12.00.00
    re.compile(r"(?<!\d)((?:19|20)\d{2})[-_]?(\d{2})[-_]?(\d{2})(?!\d)"),                             # IMG-20230101-WA0001, 2023-01-01
]


def _parse_exif_date(s: Any) -> str | None:
    m = re.match(r"\s*((?:19|20)\d{2})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})", str(s or ""))
    if not m or m.group(2) == "00":
        return None
    try:
        return datetime(*map(int, m.groups())).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def date_from_name(name: str) -> str | None:
    for pat in _NAME_DATES:
        m = pat.search(name)
        if m:
            g = [int(x) for x in m.groups()] + [12, 0, 0][len(m.groups()) - 3:]
            try:
                d = datetime(*g[:6])
            except ValueError:
                continue
            if datetime(1990, 1, 1) <= d <= datetime.now() + timedelta(days=2):
                return d.strftime("%Y-%m-%d %H:%M:%S")
    return None


# ---------------------------------------------------------------- is it a photo?

_JUNK_NAME = re.compile(r"(?i)(?:^|[\s._\-\[(])(?:poster|fanart|fan-art|backdrop|banner|clearart|clearlogo|logo|discart|cdart|albumart|"
                        r"albumartsmall|extrafanart|keyart|characterart|thumb|thumbnail|screencap|sample|booklet|inlay|tracklist|"
                        r"season\d*-poster|season-all)(?:$|[\s._\-\d\])])")
_JUNK_WHOLE = re.compile(r"(?i)^(?:cover|covers|folder|front|back|art|artwork|disc|cd|label|tray|icon|preview|proof|scene|landscape|"
                         r"matrix|spine|screen|nfo|thumbs?)(?:[\s._\-]?(?:\d+|front|back|art|small|large|big|hq))*$")
_RELEASE = re.compile(r"(?i)\b(?:480p|576p|720p|1080p|2160p|4k|uhd|x26[45]|h\.?26[45]|hevc|xvid|divx|web-?dl|web-?rip|webrip|"
                      r"blu-?ray|bdrip|brrip|dvdrip|hdtv|hdrip|remux|flac|mp3|320kbps|"
                      r"v0|discography|ost|soundtrack|season\s*\d+|s\d{2}e?\d*|complete)\b|\[[^\]]{2,30}\]")
_SCREENSHOT = re.compile(r"(?i)^(?:screenshot|screen shot|screen_shot|captura|bildschirmfoto|snip|capture)")
_CAMERA_NAME = re.compile(r"(?i)^(?:img|pxl|dsc|dscn|dscf|dsc_|_dsc|p\d{7}|gopr|dji|mvimg|photo|pano|burst|wp_|cimg|sam_|imag)[_-]?\d")


def judge(p: dict[str, Any]) -> tuple[int, str]:
    """A score for 'this is one of your photos': above 0 it shows. Returns (score, the main reasons)."""
    score, why = 0, []
    rel = p.get("rel_path") or ""
    if p.get("kind") == "video":
        score, why = 3, ["+ a video from a phone or camera"]
        if _RELEASE.search(rel):
            score -= 6; why.append("− in a downloaded-release folder")
        if _JUNK_NAME.search(PurePosixPath(rel).stem):
            score -= 5; why.append("− named like a trailer or sample")
        return score, "; ".join(why)
    name = PurePosixPath(rel).stem
    folder = (p.get("folder") or "").lower()
    w, h = p.get("width") or 0, p.get("height") or 0
    if p.get("date_source") == "exif":
        score += 3; why.append("+ date taken by a camera")
    if p.get("make") or p.get("model"):
        mk, md = (p.get("make") or "").strip(), (p.get("model") or "").strip()
        score += 3; why.append("+ camera " + (md if mk and md.lower().startswith(mk.split()[0].lower()) else " ".join(x for x in (mk, md) if x)))
    if p.get("lat") is not None:
        score += 2; why.append("+ GPS place")
    if _CAMERA_NAME.match(name) or (p.get("date_source") == "name" and re.search(r"(?i)wa\d{4}|pxl|img", name)):
        score += 2; why.append("+ camera-style file name")
    parts = [x for x in folder.split("/") if x]
    if any(x in CAMERA_DIRS for x in parts):
        score += 2; why.append("+ in a camera or pictures folder")
    if max(w, h) >= 1200:
        score += 1
    if p.get("near_media"):
        score -= 4; why.append("− next to videos or songs")
    if _JUNK_NAME.search(name) or _JUNK_WHOLE.match(name):
        score -= 5; why.append("− named like artwork (cover, poster, fanart…)")
    if _RELEASE.search(rel):
        score -= 3; why.append("− in a downloaded-release folder")
    if _SCREENSHOT.match(name) or "screenshot" in folder:
        score -= 3; why.append("− a screenshot")
    if w and h and max(w, h) < 640:
        score -= 3; why.append(f"− small ({w}×{h})")
    if w and h and (max(w, h) / max(1, min(w, h))) > 3.2 and not re.search(r"(?i)pano", name):
        score -= 2; why.append("− banner-shaped")
    ext = PurePosixPath(rel).suffix.lower()
    if ext in (".png", ".gif", ".bmp") and not (p.get("make") or p.get("model")):
        score -= 1; why.append("− " + ext[1:].upper() + " without camera data")
    return score, "; ".join(why)


def classify_all(only_new: bool = False) -> int:
    """Score every photo (or only new ones). Cheap: one folder listing per folder, no files opened."""
    ensure_schema()
    n = 0
    with _conn() as conn:
        roots = {r["id"]: Path(r["path"]) for r in conn.execute("SELECT id, path FROM photo_roots")}
        rows = [dict(r) for r in conn.execute("SELECT * FROM photo_items" + (" WHERE is_photo IS NULL" if only_new else ""))]
    updates: list[tuple] = []
    if True:
        media_dirs: dict[tuple, bool] = {}
        for p in rows:
            k = (p["source_id"], p["folder"])
            if k not in media_dirs:
                d = roots.get(p["source_id"])
                try:
                    names = os.listdir(d / p["folder"]) if d else []
                except OSError:
                    names = []
                media_dirs[k] = any(os.path.splitext(x)[1].lower() in (media_hub.VIDEO_EXTS | media_hub.AUDIO_EXTS)
                                    and not phone_video_name(x) for x in names)
            p["near_media"] = int(media_dirs[k])
            score, why = judge(p)
            if p["source_id"] < 0:   # a folder you picked for photos: trust it unless it's clearly artwork
                score += 6
                why = "+ in a folder you chose for photos" + ("; " + why if why else "")
            updates.append((p["near_media"], score, why, int(score > 0), p["id"]))
            n += 1
    for i in range(0, len(updates), 500):
        with _conn() as conn:
            conn.executemany("UPDATE photo_items SET near_media = ?, score = ?, why = ?, is_photo = ? WHERE id = ?", updates[i:i + 500])
    return n


# ---------------------------------------------------------------- videos from a phone or camera

# Pixel PXL_20260608_183929737.mp4 (also .LS / .TS / ~2), Android VID_20230101_120000, WhatsApp VID-20230101-WA0001,
# Samsung 20230101_120000.mp4, iPhone IMG_1234.MOV, Motion photos MVIMG_, screen recordings, GoPro and DJI.
_PHONE_VID = re.compile(r"(?i)^(?:pxl_\d{8}_\d+|vid[_-]\d{8}|mvimg_\d{8}|\d{8}_\d{6}|img_\d{4,}|img_\d{8}_\d+|"
                        r"screen[_ -]?recording|screenrecorder|signal-\d{4}-\d\d-\d\d|video[_-]\d{8}|mov_\d{4}|"
                        r"gopr\d+|g[hx]\d{6}|dji_\d+|dsc_?\d{4}|mvi_\d{4})")
PHONE_DIRS = {"dcim", "camera", "camera roll", "100andro", "100apple", "101apple", "100media"}
_chosen_cache: dict[str, Any] = {"at": 0.0, "roots": []}


def _chosen_roots() -> list[str]:
    if time.time() - _chosen_cache["at"] > 30:
        try:
            with _conn() as conn:
                lib = {_norm(r[0]) for r in conn.execute("SELECT path FROM media_sources")}
                # a whole drive chosen for photos doesn't make every film on it a phone video
                _chosen_cache["roots"] = [_norm(r[0]) for r in conn.execute("SELECT path FROM photo_sources")
                                          if _norm(r[0]) not in lib and Path(r[0]).parent != Path(r[0])]
        except Exception:
            _chosen_cache["roots"] = []
        _chosen_cache["at"] = time.time()
    return _chosen_cache["roots"]


def phone_video_name(name: str) -> bool:
    return bool(_PHONE_VID.match(PurePosixPath(name).stem)) and not _RELEASE.search(name)


def is_phone_video(path: str | Path, root: str | Path | None = None) -> bool:
    """A video you took (phone, camera): it belongs in Photos, not among films and shows."""
    p = Path(path)
    if p.suffix.lower() not in media_hub.VIDEO_EXTS:
        return False
    if phone_video_name(p.name):
        return True
    me = _norm(p)
    if any(me.startswith(r + os.sep) for r in _chosen_roots()):
        return True
    return any(x.lower() in PHONE_DIRS for x in p.parent.parts[-3:])


def _video_meta(path: Path) -> dict[str, Any]:
    """Date, size, length, phone model and place from the video itself (ffprobe), if it can be read."""
    ff = shutil.which("ffprobe")
    if not ff:
        return {}
    try:
        r = subprocess.run([ff, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                           capture_output=True, timeout=20, creationflags=_LOW)
        d = json.loads(r.stdout or b"{}")
    except Exception:
        return {}
    out: dict[str, Any] = {}
    fmt = d.get("format") or {}
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    try:
        out["duration"] = float(fmt.get("duration"))
    except (TypeError, ValueError):
        pass
    for st in d.get("streams") or []:
        if st.get("codec_type") == "video":
            w, h = st.get("width"), st.get("height")
            rot = str((st.get("tags") or {}).get("rotate") or "")
            for sd in st.get("side_data_list") or []:
                if "rotation" in sd:
                    rot = str(sd["rotation"])
            if rot.strip("-") in ("90", "270"):
                w, h = h, w
            out["width"], out["height"] = w, h
            out["vcodec"] = (st.get("codec_name") or "").lower()
            out["hdr"] = int((st.get("color_transfer") or "") in ("smpte2084", "arib-std-b67")
                             or "10" in (st.get("pix_fmt") or "") and (st.get("color_primaries") or "") == "bt2020")
            tags.update({k.lower(): v for k, v in (st.get("tags") or {}).items() if k.lower() not in tags})
            break
    for st in d.get("streams") or []:
        if st.get("codec_type") == "audio":
            out["acodec"] = (st.get("codec_name") or "").lower()
            break
    ct = tags.get("creation_time") or tags.get("com.apple.quicktime.creationdate")
    if ct:
        try:
            t = datetime.fromisoformat(ct.replace("Z", "+00:00"))
            if t.year > 1971:
                out["taken"] = (t.astimezone() if t.tzinfo else t).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    out["make"] = tags.get("com.android.manufacturer") or tags.get("com.apple.quicktime.make")
    out["model"] = tags.get("com.android.model") or tags.get("com.apple.quicktime.model")
    loc = tags.get("location") or tags.get("com.apple.quicktime.location.iso6709")
    if loc:
        mm = re.match(r"([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)", loc)
        if mm:
            out["lat"], out["lon"] = float(mm.group(1)), float(mm.group(2))
    return out


def _video_name_date(name: str) -> str | None:
    """PXL_20260608_183929737 is the moment in UTC; turn it into local time. Other names are local already."""
    m = re.match(r"(?i)pxl_(\d{8})_(\d{6})", name)
    if m:
        try:
            t = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            return t.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return date_from_name(name)


_details_lock = threading.Lock()


def fill_video_details() -> int:
    """Length, size, phone model and place for videos, read one at a time in the background."""
    if not _details_lock.acquire(blocking=False):
        return 0
    n = 0
    try:
        while True:
            with _conn() as conn:
                rows = conn.execute("SELECT p.id, p.rel_path, p.date_source, s.path root FROM photo_items p "
                                    "JOIN photo_roots s ON s.id = p.source_id WHERE p.kind = 'video' AND (p.duration IS NULL OR p.vcodec IS NULL) "
                                    "AND p.missing = 0 LIMIT 25").fetchall()
            if not rows:
                break
            for r in rows:
                media_hub.wait_while_watching()
                while _thumb_q:          # pictures people are looking at come first
                    time.sleep(1)
                path = Path(r["root"]) / r["rel_path"]
                with DISK_JOB:
                    meta = _video_meta(path) if path.is_file() else {}
                upd = {"duration": meta.get("duration") or -1, "vcodec": meta.get("vcodec") or "?", "acodec": meta.get("acodec"),
                       "hdr": meta.get("hdr"), "width": meta.get("width"), "height": meta.get("height"),
                       "make": meta.get("make"), "model": meta.get("model"), "lat": meta.get("lat"), "lon": meta.get("lon")}
                if meta.get("taken") and r["date_source"] in ("file", "name"):
                    upd.update(taken_at=meta["taken"], date_source="exif")
                with _conn() as conn:
                    conn.execute(f"UPDATE photo_items SET {', '.join(k + ' = COALESCE(?, ' + k + ')' for k in upd)} WHERE id = ?",
                                 (*upd.values(), r["id"]))
                n += 1
    except Exception:
        log.exception("Reading video details failed")
    finally:
        _details_lock.release()
    return n


def purge_library_phone_videos() -> int:
    """Take phone videos off the film and show library (they're in Photos instead). Files are not touched."""
    n = 0
    with _conn() as conn:
        rows = conn.execute("SELECT m.id, m.rel_path, s.path root FROM media_items m JOIN media_sources s ON s.id = m.source_id "
                            "WHERE m.kind = 'video' AND m.source_id IS NOT NULL").fetchall()
        for r in rows:
            if is_phone_video(Path(r["root"]) / r["rel_path"], r["root"]):
                try:
                    media_hub._fts_drop(conn, r["id"])
                except Exception:
                    pass
                conn.execute("DELETE FROM media_items WHERE id = ?", (r["id"],))
                n += 1
    if n:
        log.info("Moved %s phone videos from the library to Photos", n)
    return n


# ---------------------------------------------------------------- scanning

def _norm(p: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(p))).rstrip("\\/")


def _walk(root: Path, skip: set[str] | None = None, chosen: bool = False, check: "media_hub.WalkCheck | None" = None):
    skip = skip or set()
    for dirpath, dirnames, filenames in os.walk(root, onerror=(check.onerror if check else (lambda e: None))):
        # In a folder you chose, only system folders are skipped; on a library drive, artwork folders are too.
        dirnames[:] = [d for d in dirnames if d.lower() not in media_hub.SKIP_DIRS and not d.startswith(".")
                       and (chosen or d.lower() not in NOT_PHOTO_DIRS) and _norm(os.path.join(dirpath, d)) not in skip]
        for f in filenames:
            if f.startswith("._"):
                continue
            ext = os.path.splitext(f)[1].lower()
            if ext in PHOTO_EXTS or (ext in media_hub.VIDEO_EXTS and is_phone_video(Path(dirpath) / f)):
                yield Path(dirpath) / f


def _looks_like_music_folder(folder: Path) -> bool:
    """cover.jpg / folder.jpg next to songs are album art, not photos."""
    try:
        return any(os.path.splitext(n)[1].lower() in media_hub.AUDIO_EXTS for n in os.listdir(folder))
    except OSError:
        return False


def core_stop() -> bool:
    """True while MediaLab is shutting down: a scan stops and removes nothing."""
    try:
        return media_hub.core.STOP.is_set()
    except AttributeError:
        return False


def scan_source(source_id: int) -> None:
    with _conn() as conn:
        src = conn.execute("SELECT * FROM photo_roots WHERE id = ?", (source_id,)).fetchone()
    if not src:
        return
    root = Path(src["path"])
    if not root.is_dir():
        return
    me = _norm(root)
    with _conn() as conn:
        others = [_norm(r["path"]) for r in conn.execute("SELECT path FROM photo_roots WHERE id != ?", (source_id,))]
    # A chosen folder inside this drive is scanned on its own; so is a drive inside a chosen folder.
    if not src["chosen"] and me in others:
        return  # the same folder is also chosen for photos; it's scanned under that one
    skip = {o for o in others if o != me and o.startswith(me + os.sep)}
    with _conn() as conn:
        rows = conn.execute("SELECT rel_path, size, mtime, missing FROM photo_items WHERE source_id = ?",
                            (source_id,)).fetchall()
    known = {r["rel_path"]: (r["size"], r["mtime"]) for r in rows}
    was_missing = {r["rel_path"] for r in rows if r["missing"]}
    seen: set[str] = set()
    music_dirs: dict[str, bool] = {}
    check = media_hub.WalkCheck(root)
    stopped = False
    conn = _conn()
    last_commit = time.time()
    try:
        n = 0
        for path in _walk(root, skip, chosen=bool(src["chosen"]), check=check):
            if core_stop():
                stopped = True
                break
            rel = path.relative_to(root).as_posix()
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_size < MIN_BYTES and path.suffix.lower() not in media_hub.VIDEO_EXTS:
                continue
            d = str(path.parent)
            if d not in music_dirs:
                music_dirs[d] = _looks_like_music_folder(path.parent)
            if music_dirs[d]:
                continue
            seen.add(rel)
            SCAN["seen"] += 1
            SCAN["current"] = rel
            if known.get(rel) == (st.st_size, st.st_mtime):
                continue
            is_vid = path.suffix.lower() in media_hub.VIDEO_EXTS
            # Videos: only the name and file date now (fast, even on a USB drive); details are filled in afterwards.
            meta = {} if is_vid else read_meta(path)
            taken, source = (_video_name_date(path.name) if is_vid else _parse_exif_date(meta.get("taken"))), ("name" if is_vid else "exif")
            if not taken:
                taken, source = date_from_name(path.name), "name"
            if not taken:
                taken, source = datetime.fromtimestamp(min(st.st_mtime, getattr(st, "st_birthtime", st.st_mtime) or st.st_mtime)).strftime("%Y-%m-%d %H:%M:%S"), "file"
            vals = {"size": st.st_size, "mtime": st.st_mtime, "taken_at": taken, "date_source": source,
                    "width": meta.get("width"), "height": meta.get("height"), "orientation": meta.get("orientation") if isinstance(meta.get("orientation"), int) else None,
                    "make": (meta.get("make") or None), "model": (meta.get("model") or None),
                    "lat": meta.get("lat"), "lon": meta.get("lon"), "folder": str(PurePosixPath(rel).parent), "missing": 0,
                    "kind": "video" if is_vid else "photo", "duration": meta.get("duration")}
            if rel in known:
                conn.execute(f"UPDATE photo_items SET {', '.join(k + ' = ?' for k in vals)} WHERE source_id = ? AND rel_path = ?",
                             (*vals.values(), source_id, rel))
                SCAN["updated"] += 1
            else:
                vals.update(source_id=source_id, rel_path=rel, added_at=_now())
                conn.execute(f"INSERT INTO photo_items ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})", tuple(vals.values()))
                SCAN["added"] += 1
            n += 1
            if n % 20 == 0 or time.time() - last_commit > 2:
                conn.commit()   # short transactions: other parts of MediaLab can write in between
                last_commit = time.time()
        back = [r for r in was_missing if r in seen]
        if back:   # missing photos are back, with their favourites, tags and search data
            conn.executemany("UPDATE photo_items SET missing = 0 WHERE source_id = ? AND rel_path = ?",
                             [(source_id, r) for r in back])
        gone = [r for r in known if r not in seen]
        plan = media_hub.removal_plan(len(known), len(gone), check.complete(stopped))
        if plan == "keep" and gone:
            log.warning("Photo scan of %s didn't finish (%s); keeping %d photos it didn't reach", root,
                        "stopped" if stopped else check.first_error or "drive went away", len(gone))
        elif plan == "hide":
            log.warning("Photo scan of %s: %d of %d photos not found; marked missing, not removed", root, len(gone), len(known))
            conn.executemany("UPDATE photo_items SET missing = 1 WHERE source_id = ? AND rel_path = ?",
                             [(source_id, r) for r in gone])
        elif plan == "delete":
            conn.executemany("DELETE FROM photo_items WHERE source_id = ? AND rel_path = ?", [(source_id, r) for r in gone])
        if plan in ("hide", "delete"):
            SCAN["removed"] += len(gone)
        if source_id < 0:
            conn.execute("UPDATE photo_sources SET last_scan_at = ? WHERE id = ?", (_now(), -source_id))
        conn.commit()
    finally:
        conn.close()


def scan_all() -> None:
    if not _lock.acquire(blocking=False):
        return
    try:
        ensure_schema()
        SCAN.update(running=True, seen=0, added=0, updated=0, removed=0, current="", error=None)
        with _conn() as conn:
            ids = [r[0] for r in conn.execute("SELECT id FROM photo_roots WHERE online = 1 ORDER BY chosen DESC, id")]
        for sid in ids:
            try:
                scan_source(sid)
            except Exception as exc:
                log.exception("Photo scan failed")
                SCAN["error"] = f"{type(exc).__name__}: {exc}"
        try:
            classify_all()
        except Exception:
            log.exception("Sorting photos from other pictures failed")
        threading.Thread(target=fill_video_details, name="medialab-video-details", daemon=True).start()
    finally:
        SCAN.update(running=False, current="", finished_at=_now())
        _lock.release()


def _after_scan() -> None:
    def run():
        try:
            move_waiting()
        except Exception:
            log.exception("Phone upload mover")
        scan_all()
    threading.Thread(target=run, name="medialab-photos", daemon=True).start()


def start_background() -> None:
    ensure_schema()
    with _conn() as conn:
        conn.execute("CREATE INDEX IF NOT EXISTS photo_items_src_folder ON photo_items(source_id, folder)")
        conn.execute("CREATE INDEX IF NOT EXISTS photo_items_kind ON photo_items(kind, duration)")
    threading.Thread(target=lambda: classify_all(only_new=True), name="medialab-photos-sort", daemon=True).start()
    if _after_scan not in media_hub.AFTER_SCAN:
        media_hub.AFTER_SCAN.append(_after_scan)
    if is_phone_video not in media_hub.SKIP_FILE:
        media_hub.SKIP_FILE.append(is_phone_video)
    threading.Thread(target=purge_library_phone_videos, name="medialab-photos-videos", daemon=True).start()
    threading.Thread(target=scan_all, name="medialab-photos", daemon=True).start()
    threading.Thread(target=_move_loop, name="medialab-photos-mover", daemon=True).start()


# ---------------------------------------------------------------- choosing photos

class ShowRules(BaseModel):
    not_photos: bool = False                               # the review list: pictures judged not to be photos
    favourites: bool = False
    include_hidden: bool = False
    years: list[int] = Field(default_factory=list)
    date_from: str | None = None
    date_to: str | None = None
    months: list[int] = Field(default_factory=list)        # e.g. [12] for every December
    tags_any: list[str] = Field(default_factory=list)
    tags_none: list[str] = Field(default_factory=list)
    folders_in: list[str] = Field(default_factory=list)
    folders_out: list[str] = Field(default_factory=list)
    cameras: list[str] = Field(default_factory=list)
    with_place: bool = False
    on_this_day: bool = False
    min_pixels: int = 0                                    # leave out small pictures


def _where(rules: ShowRules | None, extra: list[str] | None = None, args: list | None = None) -> tuple[str, list]:
    r = rules or ShowRules()
    w = ["p.missing = 0", "NOT EXISTS (SELECT 1 FROM photo_excluded_folders x WHERE x.source_id = p.source_id AND "
         "(p.folder = x.folder OR p.folder LIKE x.folder || '/%'))"]
    a: list = list(args or [])
    w.append("COALESCE(p.override, (SELECT o.is_photo FROM photo_folder_override o WHERE o.source_id = p.source_id AND "
             "(p.folder = o.folder OR p.folder LIKE o.folder || '/%') ORDER BY length(o.folder) DESC LIMIT 1), p.is_photo, 1) = "
             + ("0" if r.not_photos else "1"))
    if not r.include_hidden:
        w.append("p.hidden = 0")
    if r.favourites:
        w.append("p.favourite = 1")
    if r.years:
        w.append(f"substr(p.taken_at, 1, 4) IN ({','.join('?' * len(r.years))})"); a += [str(y) for y in r.years]
    if r.months:
        w.append(f"CAST(substr(p.taken_at, 6, 2) AS INTEGER) IN ({','.join('?' * len(r.months))})"); a += r.months
    if r.date_from:
        w.append("p.taken_at >= ?"); a.append(r.date_from)
    if r.date_to:
        w.append("p.taken_at <= ?"); a.append(r.date_to + " 23:59:59")
    if r.on_this_day:
        w.append("substr(p.taken_at, 6, 5) BETWEEN ? AND ?")
        today = datetime.now()
        a += [(today - timedelta(days=3)).strftime("%m-%d"), (today + timedelta(days=3)).strftime("%m-%d")]
        w.append("substr(p.taken_at, 1, 4) < ?"); a.append(str(today.year))
    if r.tags_any:
        w.append("(" + " OR ".join("p.tags LIKE ?" for _ in r.tags_any) + ")"); a += [f'%"{x}"%' for x in r.tags_any]
    for x in r.tags_none:
        w.append("p.tags NOT LIKE ?"); a.append(f'%"{x}"%')
    if r.folders_in:
        w.append("(" + " OR ".join("(p.folder = ? OR p.folder LIKE ? || '/%')" for _ in r.folders_in) + ")")
        for f in r.folders_in:
            a += [f, f]
    for f in r.folders_out:
        w.append("NOT (p.folder = ? OR p.folder LIKE ? || '/%')"); a += [f, f]
    if r.cameras:
        w.append(f"TRIM(COALESCE(p.make,'') || ' ' || COALESCE(p.model,'')) IN ({','.join('?' * len(r.cameras))})"); a += r.cameras
    if r.with_place:
        w.append("p.lat IS NOT NULL")
    if r.min_pixels:
        w.append("COALESCE(p.width, 0) * COALESCE(p.height, 0) >= ?"); a.append(r.min_pixels)
    w += extra or []
    return " AND ".join(w), a


def _out(r: Any) -> dict[str, Any]:
    d = dict(r)
    d["tags"] = json.loads(d.get("tags") or "[]")
    d["thumb_url"] = f"/api/photos/thumb/{d['id']}"
    d["url"] = f"/api/photos/file/{d['id']}"
    if d.get("kind") == "video":
        sm = d.get("smooth")
        d["smooth_url"] = f"/api/photos/smooth/{d['id']}" if sm and sm != "-" else None
        d["needs_smooth"] = needs_smooth(d)
    make, model = (d.get("make") or "").strip(), (d.get("model") or "").strip()
    d["camera"] = model if make and model.lower().startswith(make.split()[0].lower()) else " ".join(x for x in (make, model) if x) or None
    d["map_url"] = f"https://www.openstreetmap.org/?mlat={d['lat']}&mlon={d['lon']}#map=14/{d['lat']}/{d['lon']}" if d.get("lat") is not None else None
    return d


def _event_name(folder: str, start: datetime, end: datetime) -> str:
    parts = [p for p in folder.split("/") if p and p != "."]
    name = next((p for p in reversed(parts) if p.lower() not in CAMERA_DIRS and not re.fullmatch(r"(?i)\d{3}[a-z_]*|\d{4}([-_ ]\d{2})*", p)), None)
    when = start.strftime("%a %-d %b %Y") if os.name != "nt" else start.strftime("%a %#d %b %Y")
    if end.date() != start.date():
        when = start.strftime("%-d" if os.name != "nt" else "%#d") + "–" + (end.strftime("%-d %b %Y") if os.name != "nt" else end.strftime("%#d %b %Y"))
    return f"{name} · {when}" if name else when


# ---------------------------------------------------------------- API

@router.get("/status")
def status():
    ensure_schema()
    with _conn() as conn:
        n = conn.execute("SELECT COUNT(*) n, SUM(favourite) fav, SUM(hidden) hid, SUM(date_source = 'exif') exif, "
                         "SUM(lat IS NOT NULL) gps, MIN(taken_at) first, MAX(taken_at) last FROM photo_items WHERE missing = 0").fetchone()
        w, a = _where(ShowRules(not_photos=True, include_hidden=True))
        excluded = conn.execute(f"SELECT COUNT(*) FROM photo_items p WHERE {w}", a).fetchone()[0]
    return {**dict(n), "not_photos": excluded, "scan": dict(SCAN)}


@router.post("/scan")
def scan_now():
    threading.Thread(target=scan_all, daemon=True).start()
    return {"started": True}


@router.get("/years")
def years():
    w, a = _where(None)
    with _conn() as conn:
        rows = conn.execute(f"SELECT substr(taken_at, 1, 4) y, substr(taken_at, 6, 2) m, COUNT(*) n, MAX(id) cover "
                            f"FROM photo_items p WHERE {w} GROUP BY y, m ORDER BY y DESC, m DESC", a).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        y = out.setdefault(r["y"], {"year": int(r["y"]), "count": 0, "months": [], "cover": r["cover"]})
        y["count"] += r["n"]
        y["months"].append({"month": int(r["m"]), "count": r["n"], "thumb_url": f"/api/photos/thumb/{r['cover']}"})
    for y in out.values():
        y["thumb_url"] = f"/api/photos/thumb/{y['cover']}"
    return {"years": list(out.values())}


@router.get("/timeline")
def timeline(year: int | None = None, month: int | None = None, favourites: bool = False, hidden: bool = False, not_photos: bool = False,
             tag: str = "", folder: str = "", q: str = "", limit: int = Query(3000, le=20000), offset: int = 0):
    """Photos newest first, cut into events: photos taken within a few hours of each other in the same folder."""
    rules = ShowRules(not_photos=not_photos, favourites=favourites, include_hidden=hidden or not_photos, years=[year] if year else [],
                      months=[month] if month else [], tags_any=[tag] if tag else [], folders_in=[folder] if folder else [])
    extra, args = [], []
    if hidden:
        extra.append("p.hidden = 1")
    if q:
        extra.append("(p.rel_path LIKE ? OR p.tags LIKE ? OR p.model LIKE ?)"); args += [f"%{q}%"] * 3
    w, a = _where(rules, extra)
    with _conn() as conn:
        rows = [_out(r) for r in conn.execute(f"SELECT * FROM photo_items p WHERE {w} ORDER BY taken_at DESC, rel_path DESC LIMIT ? OFFSET ?",
                                              (*a, *args, limit, offset))]
        total = conn.execute(f"SELECT COUNT(*) FROM photo_items p WHERE {w}", (*a, *args)).fetchone()[0]
    events: list[dict] = []
    for p in rows:
        t = datetime.strptime(p["taken_at"], "%Y-%m-%d %H:%M:%S")
        ev = events[-1] if events else None
        last = (p["folder"] or "").rsplit("/", 1)[-1].lower()
        camera_folder = last in CAMERA_DIRS or bool(re.fullmatch(r"\d{3}[a-z_]*|\.|", last))
        gap = EVENT_GAP if camera_folder else timedelta(hours=36)   # a named folder ("Cornwall 2023") is one trip
        if ev and ev["_folder"] == p["folder"] and ev["_start"] - t <= gap:
            ev["photos"].append(p); ev["_start"] = t
        elif ev and ev["_start"] - t <= timedelta(minutes=45):
            ev["photos"].append(p); ev["_start"] = t
        else:
            events.append({"_folder": p["folder"], "_start": t, "_end": t, "photos": [p]})
    for ev in events:
        ev["title"] = _event_name(ev["_folder"], ev["_start"], ev["_end"])
        ev["month"] = ev["_end"].strftime("%B %Y")
        ev["start"], ev["end"] = ev.pop("_start").isoformat(), ev.pop("_end").isoformat()
        ev.pop("_folder")
    return {"events": events, "total": total}


@router.get("/photo/{photo_id}")
def photo(photo_id: int):
    with _conn() as conn:
        r = conn.execute("SELECT * FROM photo_items WHERE id = ?", (photo_id,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Photo not found.")
    return _out(r)


def _path(photo_id: int) -> tuple[Path, dict]:
    with _conn() as conn:
        r = conn.execute("SELECT p.*, s.path root FROM photo_items p JOIN photo_roots s ON s.id = p.source_id WHERE p.id = ?",
                         (photo_id,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Photo not found.")
    p = Path(r["root"]) / r["rel_path"]
    if not p.is_file():
        raise HTTPException(status_code=404, detail="That drive isn't plugged in.")
    return p, dict(r)


_ZS: dict[str, Any] = {}


def _tonemap() -> str:
    """HDR (Pixel 10-bit HLG/HDR10) to ordinary colours, if this ffmpeg has zscale; else just 8-bit."""
    if "ok" not in _ZS:
        ff = shutil.which("ffmpeg")
        try:
            r = subprocess.run([ff, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=10, creationflags=_LOW)
            _ZS["ok"] = " zscale " in r.stdout and " tonemap " in r.stdout
        except Exception:
            _ZS["ok"] = False
    if _ZS["ok"]:
        return (",zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
                "zscale=t=bt709:m=bt709:r=tv,format=yuv420p")
    return ",format=yuv420p"


def _make_thumb(src: Path, out: Path, size: int, hdr: bool = False) -> bool:
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        if src.suffix.lower() in media_hub.VIDEO_EXTS:
            raise ValueError("a video")
        from PIL import Image, ImageOps  # type: ignore
        try:
            import pillow_heif  # type: ignore
            pillow_heif.register_heif_opener()
        except Exception:
            pass
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((size, size))
            im.convert("RGB").save(out, "JPEG", quality=82)
        return True
    except Exception:
        pass
    ff = shutil.which("ffmpeg")
    if ff:
        try:  # ffmpeg turns photos upright by their EXIF orientation itself
            seek = ["-ss", "1"] if src.suffix.lower() in media_hub.VIDEO_EXTS else []
            vf = f"scale='min({size},iw)':-2" + (_tonemap() if hdr else "")
            subprocess.run([ff, "-v", "error", "-y", *seek, "-i", str(src), "-vf", vf, "-frames:v", "1", "-q:v", "4", str(out)],
                           capture_output=True, timeout=30, creationflags=_LOW)
            return out.is_file() and out.stat().st_size > 0
        except Exception:
            return False
    return False


_thumb_q: "list[tuple[Path, Path, int, bool]]" = []
_thumb_cv = threading.Condition()


def _thumb_worker() -> None:
    while True:
        with _thumb_cv:
            while not _thumb_q:
                _thumb_cv.wait()
            src, out, size, hdr = _thumb_q.pop()   # newest request first: what's on screen now
        if not out.is_file():
            media_hub.wait_while_watching(120)
            with DISK_JOB:
                try:
                    _make_thumb(src, out, size, hdr)
                except Exception:
                    pass


for _i in range(1):
    threading.Thread(target=_thumb_worker, name=f"medialab-video-thumbs-{_i}", daemon=True).start()


@router.get("/thumb/{photo_id}")
def thumb(photo_id: int, size: int = 480):
    size = 1600 if size > 480 else 480
    p, r = _path(photo_id)
    out = THUMBS / str(size) / f"{photo_id}-{int(r['mtime'] or 0)}.jpg"
    if not out.is_file() and p.suffix.lower() in media_hub.VIDEO_EXTS:
        # A frame from a video can take a few seconds on a USB drive: queue it and let the page ask again
        with _thumb_cv:
            if not any(q[1] == out for q in _thumb_q):
                _thumb_q.append((p, out, size, bool(r.get("hdr"))))
                del _thumb_q[:-300]
            _thumb_cv.notify()
        return Response(status_code=202, headers={"Retry-After": "3", "Cache-Control": "no-store"})
    if out.is_file() or _make_thumb(p, out, size):
        return FileResponse(out, headers={"Cache-Control": "max-age=604800"})
    if p.suffix.lower() in WEB_OK:
        return FileResponse(p)
    raise HTTPException(status_code=415, detail="This picture can't be shown without ffmpeg or Pillow.")


@router.get("/file/{photo_id}")
def file(photo_id: int):
    p, r = _path(photo_id)
    if p.suffix.lower() in WEB_OK or p.suffix.lower() in media_hub.VIDEO_EXTS:
        return FileResponse(p, headers={"Cache-Control": "max-age=86400"})
    return thumb(photo_id, 1600)  # HEIC, TIFF, raw: a large JPEG copy


# ---------------------------------------------------------------- smooth playback of phone videos
# A Pixel records 4K at ~35 Mbps (H.264) or HEVC/HDR. Older laptops, phones on Wi-Fi and TVs stutter on that.
# So each phone video gets a "smooth copy": 1080p H.264, ~6 Mbps, normal colours, made once in the background
# (the Intel graphics encoder when ffmpeg has it, else the CPU at low priority) and kept in hub_cache.
# The original is always one press away ("Original quality").

SMOOTH_DIR = media_hub.CACHE_DIR / "photo_smooth"
SMOOTH_MAX_GB = float(os.getenv("MEDIALAB_SMOOTH_CACHE_GB", "15"))
_enc: dict[str, Any] = {}
_smooth_q: list[int] = []          # asked for by someone viewing: these go first
_smooth_cv = threading.Condition()
SMOOTH: dict[str, Any] = {"running": False, "current": None, "made": 0, "encoder": None, "error": None}


def _encoders() -> set[str]:
    if "set" not in _enc:
        try:
            r = subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True,
                               timeout=10, creationflags=_LOW)
            _enc["set"] = {w for line in r.stdout.splitlines() for w in line.split()[1:2]}
        except Exception:
            _enc["set"] = set()
    return _enc["set"]


def _fit_1080() -> str:
    return "scale=w='if(gt(iw,ih),min(1920,iw),-2)':h='if(gt(iw,ih),-2,min(1920,ih))'"


def needs_smooth(r: dict) -> bool:
    if r.get("kind") != "video":
        return False
    big = max(r.get("width") or 0, r.get("height") or 0) > 1920
    return big or bool(r.get("hdr")) or (r.get("vcodec") or "h264") not in ("h264", "?") or (r.get("size") or 0) / max(1, r.get("duration") or 1) > 2_500_000


def _make_smooth(pid: int) -> str | None:
    p, r = _path(pid)
    SMOOTH_DIR.mkdir(parents=True, exist_ok=True)
    out = SMOOTH_DIR / f"{pid}-{int(r['mtime'] or 0)}.mp4"
    if out.is_file() and out.stat().st_size > 0:
        return str(out)
    ff = shutil.which("ffmpeg")
    if not ff:
        return None
    part = out.with_suffix(".part.mp4")
    hdr = bool(r.get("hdr"))
    ac = (r.get("acodec") or "").lower()
    audio = ["-c:a", "copy"] if ac == "aac" else ["-c:a", "aac", "-b:a", "160k", "-ac", "2"]
    tries = []
    if "h264_qsv" in _encoders():   # Intel graphics: fast and leaves the CPU free
        tries.append(("Intel graphics (QSV)", ["-vf", _fit_1080() + (_tonemap() if hdr else "") + ",format=nv12",
                                               "-c:v", "h264_qsv", "-preset", "faster", "-global_quality", "24", "-look_ahead", "0"]))
    if "h264_amf" in _encoders():
        tries.append(("AMD graphics (AMF)", ["-vf", _fit_1080() + (_tonemap() if hdr else ",format=yuv420p"),
                                             "-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", "23", "-qp_p", "25"]))
    if "h264_nvenc" in _encoders():
        tries.append(("NVIDIA graphics (NVENC)", ["-vf", _fit_1080() + (_tonemap() if hdr else ",format=yuv420p"),
                                                  "-c:v", "h264_nvenc", "-preset", "p4", "-cq", "24"]))
    tries.append(("CPU (x264)", ["-vf", _fit_1080() + (_tonemap() if hdr else ",format=yuv420p"),
                                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-maxrate", "8M", "-bufsize", "16M"]))
    for name, venc in tries:
        cmd = [ff, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(p), "-map", "0:v:0", "-map", "0:a:0?",
               "-sn", "-dn", *venc, "-profile:v", "high", "-g", "60", *audio, "-movflags", "+faststart", str(part)]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=max(600, int((r.get("duration") or 60) * 20)), creationflags=_LOW)
            if res.returncode == 0 and part.is_file() and part.stat().st_size > 0:
                os.replace(part, out)
                SMOOTH["encoder"] = name
                return str(out)
        except Exception:
            pass
        part.unlink(missing_ok=True)
    return None


def _trim_smooth_cache() -> None:
    files = sorted(SMOOTH_DIR.glob("*.mp4"), key=lambda f: f.stat().st_atime) if SMOOTH_DIR.is_dir() else []
    total = sum(f.stat().st_size for f in files)
    limit = SMOOTH_MAX_GB * 1024 ** 3
    while files and total > limit:
        f = files.pop(0)
        total -= f.stat().st_size
        f.unlink(missing_ok=True)
        with _conn() as conn:
            conn.execute("UPDATE photo_items SET smooth = NULL WHERE smooth = ?", (str(f),))


def _smooth_worker() -> None:
    while True:
        pid = None
        with _smooth_cv:
            if _smooth_q:
                pid = _smooth_q.pop(0)
            else:
                _smooth_cv.wait(60)
                if _smooth_q:
                    pid = _smooth_q.pop(0)
        asked = pid is not None
        if pid is None:
            # nothing asked for: work through recent phone videos, newest first, when nobody is watching
            if media_hub.watching(30) or _thumb_q:
                continue
            with _conn() as conn:
                rows = [dict(x) for x in conn.execute("SELECT * FROM photo_items WHERE kind = 'video' AND missing = 0 AND smooth IS NULL "
                                                      "AND vcodec IS NOT NULL ORDER BY taken_at DESC LIMIT 200")]
            todo = [x for x in rows if needs_smooth(x)]
            if not todo:
                continue
            pid = todo[0]["id"]
        try:
            SMOOTH.update(running=True, current=pid, error=None)
            with DISK_JOB:   # one job on the drives at a time; someone waiting to watch goes straight in
                path = _make_smooth(pid)
            with _conn() as conn:
                conn.execute("UPDATE photo_items SET smooth = ? WHERE id = ?", (path or "-", pid))
            if path:
                SMOOTH["made"] += 1
                _trim_smooth_cache()
        except HTTPException:
            with _conn() as conn:
                conn.execute("UPDATE photo_items SET smooth = '-' WHERE id = ?", (pid,))
        except Exception as exc:
            log.exception("Smooth copy failed")
            SMOOTH["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            SMOOTH.update(running=False, current=None)
        if not asked:
            time.sleep(2)


threading.Thread(target=_smooth_worker, name="medialab-smooth-copies", daemon=True).start()


@router.post("/smooth/{photo_id}")
def ask_smooth(photo_id: int):
    """The viewer asks for a smooth copy of the video it's showing; it's made next."""
    with _conn() as conn:
        r = conn.execute("SELECT smooth FROM photo_items WHERE id = ?", (photo_id,)).fetchone()
    if r and r["smooth"] and r["smooth"] != "-" and Path(r["smooth"]).is_file():
        return {"ready": True, "url": f"/api/photos/smooth/{photo_id}"}
    with _smooth_cv:
        if photo_id in _smooth_q:
            _smooth_q.remove(photo_id)
        _smooth_q.insert(0, photo_id)
        _smooth_cv.notify()
    return {"ready": False, "making": SMOOTH["current"] == photo_id, "queue": _smooth_q.index(photo_id) if photo_id in _smooth_q else 0}


@router.get("/smooth/{photo_id}")
def smooth_file(photo_id: int):
    with _conn() as conn:
        r = conn.execute("SELECT smooth FROM photo_items WHERE id = ?", (photo_id,)).fetchone()
    if not r or not r["smooth"] or r["smooth"] == "-" or not Path(r["smooth"]).is_file():
        raise HTTPException(status_code=404, detail="No smooth copy yet.")
    return FileResponse(r["smooth"], media_type="video/mp4", headers={"Cache-Control": "max-age=86400"})


@router.get("/play/{photo_id}")
def play_video(photo_id: int, request: Request, t: float = Query(0, ge=0), audio_ok: str = Query("", max_length=200)):
    """Live conversion while a smooth copy isn't ready: 1080p H.264 as fast as this computer can make it."""
    from fastapi.responses import StreamingResponse
    ff = shutil.which("ffmpeg")
    if not ff:
        raise HTTPException(status_code=501, detail="Playing this video needs ffmpeg (winget install Gyan.FFmpeg).")
    p, r = _path(photo_id)
    ac = (r.get("acodec") or "").lower()
    copy_audio = ac == "aac"
    hdr = bool(r.get("hdr"))
    if "h264_qsv" in _encoders():
        venc = ["-vf", _fit_1080() + (_tonemap() if hdr else "") + ",format=nv12", "-c:v", "h264_qsv", "-preset", "veryfast",
                "-global_quality", "25", "-look_ahead", "0", "-async_depth", "1"]
    else:
        venc = ["-vf", _fit_1080() + (_tonemap() if hdr else ",format=yuv420p"), "-c:v", "libx264", "-preset", "ultrafast",
                "-tune", "zerolatency", "-crf", "23", "-threads", "0"]
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-nostdin", "-hwaccel", "auto"]
    if t > 0:
        cmd += ["-ss", f"{t:.2f}"]
    cmd += ["-i", str(p), "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn", *venc, "-g", "48", "-bf", "0"]
    cmd += ["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-b:a", "160k", "-ac", "2"]
    cmd += ["-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"]
    import transcode
    job = transcode.start(cmd, request.client.host if request.client else None)
    body = transcode.stream(job, 128 * 1024, on_chunk=lambda: media_hub.PLAYING.__setitem__("at", time.time()))
    return StreamingResponse(body, media_type="video/mp4", headers={"Cache-Control": "no-store"})


class PhotoPatch(BaseModel):
    ids: list[int] = Field(default_factory=list)
    favourite: bool | None = None
    hidden: bool | None = None
    add_tags: list[str] = Field(default_factory=list)
    remove_tags: list[str] = Field(default_factory=list)
    taken_at: str | None = None
    is_photo: bool | None = None       # your word beats the guess; null clears it


@router.post("/edit")
def edit(body: PhotoPatch):
    """Favourite, hide or tag one photo or many."""
    if not body.ids:
        raise HTTPException(status_code=400, detail="No photos chosen.")
    with _conn() as conn:
        for pid in body.ids[:5000]:
            r = conn.execute("SELECT tags FROM photo_items WHERE id = ?", (pid,)).fetchone()
            if not r:
                continue
            upd: dict[str, Any] = {}
            if body.favourite is not None:
                upd["favourite"] = int(body.favourite)
            if body.hidden is not None:
                upd["hidden"] = int(body.hidden)
            if "is_photo" in (getattr(body, "model_fields_set", None) or body.__fields_set__):
                upd["override"] = None if body.is_photo is None else int(body.is_photo)
            if body.add_tags or body.remove_tags:
                tags = [t for t in json.loads(r["tags"] or "[]") if t not in body.remove_tags]
                tags += [t.strip() for t in body.add_tags if t.strip() and t.strip() not in tags]
                upd["tags"] = json.dumps(tags)
            if body.taken_at and _parse_exif_date(body.taken_at.replace("T", " ") + (":00" if len(body.taken_at) == 16 else "")):
                upd["taken_at"] = _parse_exif_date(body.taken_at.replace("T", " ") + (":00" if len(body.taken_at) == 16 else ""))
                upd["date_source"] = "you"
            if upd:
                conn.execute(f"UPDATE photo_items SET {', '.join(k + ' = ?' for k in upd)} WHERE id = ?", (*upd.values(), pid))
    return {"ok": True}


class FolderVerdict(BaseModel):
    source_id: int
    folder: str
    is_photo: bool | None = None       # null: let MediaLab decide again


@router.post("/folder-verdict")
def folder_verdict(body: FolderVerdict):
    """'Everything in this folder is (or isn't) photos', including the folders under it."""
    with _conn() as conn:
        if body.is_photo is None:
            conn.execute("DELETE FROM photo_folder_override WHERE source_id = ? AND folder = ?", (body.source_id, body.folder))
        else:
            conn.execute("INSERT OR REPLACE INTO photo_folder_override(source_id, folder, is_photo) VALUES(?, ?, ?)",
                         (body.source_id, body.folder, int(body.is_photo)))
    return {"ok": True}


@router.get("/not-photos/folders")
def not_photo_folders():
    """Folders of pictures judged not to be photos, biggest first, with the usual reasons, for a quick review."""
    w, a = _where(ShowRules(not_photos=True, include_hidden=True))
    with _conn() as conn:
        rows = conn.execute(f"SELECT p.source_id, p.folder, COUNT(*) n, MAX(p.id) sample, GROUP_CONCAT(p.why, '|') whys "
                            f"FROM photo_items p WHERE {w} GROUP BY p.source_id, p.folder ORDER BY n DESC LIMIT 500", a).fetchall()
    out = []
    for r in rows:
        reasons: dict[str, int] = {}
        for part in (r["whys"] or "").split("|"):
            for x in part.split("; "):
                if x.startswith("−"):
                    reasons[x] = reasons.get(x, 0) + 1
        out.append({"source_id": r["source_id"], "folder": r["folder"], "count": r["n"], "thumb_url": f"/api/photos/thumb/{r['sample']}",
                    "reasons": [k for k, _ in sorted(reasons.items(), key=lambda kv: -kv[1])[:3]]})
    return {"folders": out}


@router.get("/tags")
def tags():
    counts: dict[str, int] = {}
    with _conn() as conn:
        for (t,) in conn.execute("SELECT tags FROM photo_items WHERE missing = 0 AND tags != '[]'"):
            for x in json.loads(t):
                counts[x] = counts.get(x, 0) + 1
    return {"tags": [{"tag": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]}


@router.get("/folders")
def folders(all: bool = False):
    """Folders with pictures. Folders from folders you chose come first. Unless all=true, folders on library drives
    that are left out, or hold nothing counted as a photo, are not listed (they're mostly covers and artwork)."""
    with _conn() as conn:
        rows = conn.execute("SELECT p.source_id, p.folder, COUNT(*) n, MIN(p.taken_at) first, MAX(p.taken_at) last, s.label, s.chosen, "
                            "SUM(COALESCE(p.override, p.is_photo, 1) = 1) shown, SUM(p.kind = 'video') videos, "
                            "EXISTS (SELECT 1 FROM photo_excluded_folders x WHERE x.source_id = p.source_id AND x.folder = p.folder) excluded "
                            "FROM photo_items p JOIN photo_roots s ON s.id = p.source_id WHERE p.missing = 0 "
                            "GROUP BY p.source_id, p.folder ORDER BY s.chosen DESC, s.label, p.folder").fetchall()
        hidden = 0
        if not all:
            keep = [r for r in rows if r["chosen"] or (not r["excluded"] and (r["shown"] or 0) > 0)]
            hidden = len(rows) - len(keep)
            rows = keep
        cams = conn.execute("SELECT TRIM(COALESCE(make,'') || ' ' || COALESCE(model,'')) cam, COUNT(*) n FROM photo_items "
                            "WHERE missing = 0 AND (make IS NOT NULL OR model IS NOT NULL) GROUP BY cam ORDER BY n DESC").fetchall()
    return {"folders": [dict(r) for r in rows], "cameras": [dict(r) for r in cams], "hidden_folders": hidden}


class FolderToggle(BaseModel):
    source_id: int
    folder: str
    excluded: bool


@router.post("/folders")
def toggle_folder(body: FolderToggle):
    """Leave a whole folder (and what's under it) out of Photos and slideshows, or bring it back."""
    with _conn() as conn:
        if body.excluded:
            conn.execute("INSERT OR IGNORE INTO photo_excluded_folders(source_id, folder) VALUES(?, ?)", (body.source_id, body.folder))
        else:
            conn.execute("DELETE FROM photo_excluded_folders WHERE source_id = ? AND folder = ?", (body.source_id, body.folder))
    return {"ok": True}


class FolderBulk(BaseModel):
    folders: list[FolderToggle] = Field(default_factory=list, max_length=20000)


@router.post("/folders/bulk")
def toggle_folders(body: FolderBulk):
    """Select all / Clear all: include or leave out many folders at once."""
    with _conn() as conn:
        for f in body.folders:
            if f.excluded:
                conn.execute("INSERT OR IGNORE INTO photo_excluded_folders(source_id, folder) VALUES(?, ?)", (f.source_id, f.folder))
            else:
                conn.execute("DELETE FROM photo_excluded_folders WHERE source_id = ? AND folder = ?", (f.source_id, f.folder))
    return {"ok": True, "changed": len(body.folders)}


# ---------------------------------------------------------------- where photos come from

@router.get("/sources")
def photo_sources():
    """Every place Photos looks: the library's drives and folders, plus folders chosen just for photos."""
    with _conn() as conn:
        counts = {r[0]: (r[1], r[2] or 0, r[3] or 0) for r in conn.execute(
            "SELECT source_id, COUNT(*), SUM(COALESCE(override, is_photo, 1) = 1), SUM(kind = 'video') "
            "FROM photo_items WHERE missing = 0 GROUP BY source_id")}
        rows = [dict(r, n=counts.get(r["id"], (0, 0, 0))[0], shown=counts.get(r["id"], (0, 0, 0))[1],
                     videos=counts.get(r["id"], (0, 0, 0))[2])
                for r in conn.execute("SELECT * FROM photo_roots ORDER BY chosen DESC, label")]
    out, chosen = [], {_norm(r["path"]) for r in rows if r["chosen"]}
    for r in rows:
        d = dict(r)
        if not d["chosen"] and _norm(d["path"]) in chosen:
            continue  # the same folder is listed once, as the chosen one
        d["plugged_in"] = _reachable(d["path"])
        out.append(d)
    return {"sources": out, "scan": SCAN}


class PhotoSourceBody(BaseModel):
    path: str = Field(min_length=1, max_length=1000)
    label: str | None = Field(default=None, max_length=120)


@router.post("/sources", status_code=201)
def add_photo_source(body: PhotoSourceBody):
    """Add any folder or drive as a place to find photos. It isn't added to the video and music library."""
    ensure_schema()
    p = Path(body.path.strip().strip('"')).expanduser()
    if not p.is_dir():
        raise HTTPException(status_code=400, detail=f"{p} is not a folder this computer can see. Is the drive plugged in?")
    p = p.resolve()
    me = _norm(p)
    with _conn() as conn:
        roots = [dict(r) for r in conn.execute("SELECT * FROM photo_roots")]
        for r in roots:
            if _norm(r["path"]) == me:
                raise HTTPException(status_code=409, detail=f"Photos already looks in {p} ({r['label']}).")
            if r["chosen"] and me.startswith(_norm(r["path"]) + os.sep):
                raise HTTPException(status_code=409, detail=f"That folder is already included, inside {r['label']} ({r['path']}).")
        label = (body.label or "").strip() or p.name or str(p)
        sid = -int(conn.execute("INSERT INTO photo_sources(label, path, added_at) VALUES(?, ?, ?)", (label, str(p), _now())).lastrowid)
        # Photos already found there through a library drive move over, keeping favourites, tags and choices.
        moved = 0
        for r in roots:
            rp = _norm(r["path"])
            if not me.startswith(rp + os.sep):
                continue
            prefix = Path(os.path.relpath(p, r["path"])).as_posix()
            for row in conn.execute("SELECT id, rel_path FROM photo_items WHERE source_id = ? AND (rel_path LIKE ? ESCAPE '\\')",
                                    (r["id"], prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%")).fetchall():
                rel = row["rel_path"][len(prefix) + 1:]
                conn.execute("UPDATE OR IGNORE photo_items SET source_id = ?, rel_path = ?, folder = ? WHERE id = ?",
                             (sid, rel, str(PurePosixPath(rel).parent), row["id"]))
                moved += 1
            for table in ("photo_excluded_folders", "photo_folder_override"):
                for row in conn.execute(f"SELECT folder FROM {table} WHERE source_id = ? AND (folder = ? OR folder LIKE ?)",
                                        (r["id"], prefix, prefix + "/%")).fetchall():
                    f = row["folder"][len(prefix):].lstrip("/") or "."
                    conn.execute(f"UPDATE OR IGNORE {table} SET source_id = ?, folder = ? WHERE source_id = ? AND folder = ?",
                                 (sid, f, r["id"], row["folder"]))
            break
    _chosen_cache["at"] = 0
    threading.Thread(target=lambda: (purge_library_phone_videos(), scan_all()), name="medialab-photos", daemon=True).start()
    return {"id": sid, "label": label, "path": str(p), "moved": moved}


@router.delete("/sources/{source_id}")
def remove_photo_source(source_id: int):
    """Stop looking in a folder chosen for photos. Library drives are removed under Library, Drives & folders."""
    if source_id >= 0:
        raise HTTPException(status_code=400, detail="That's a library drive. Remove it under Library, Drives & folders.")
    with _conn() as conn:
        conn.execute("DELETE FROM photo_items WHERE source_id = ?", (source_id,))
        conn.execute("DELETE FROM photo_excluded_folders WHERE source_id = ?", (source_id,))
        conn.execute("DELETE FROM photo_folder_override WHERE source_id = ?", (source_id,))
        conn.execute("DELETE FROM photo_sources WHERE id = ?", (-source_id,))
    threading.Thread(target=scan_all, name="medialab-photos", daemon=True).start()
    return {"ok": True}


def _count_pictures(folder: Path, cap: int = 5000) -> int:
    n = 0
    try:
        with os.scandir(folder) as it:
            for i, e in enumerate(it):
                if i > cap:
                    break
                if os.path.splitext(e.name)[1].lower() in PHOTO_EXTS:
                    n += 1
    except OSError:
        pass
    return n


@router.get("/browse")
def browse(path: str | None = Query(default=None, max_length=1000)):
    """A simple folder picker: drives first, then the folders inside the one you open."""
    if not path:
        places = []
        for d in _drives():
            places.append({"name": f"{d.get('label') or ''} ({d['path']})".strip(), "path": d["path"], "drive": True})
        home = Path.home()
        for sub in ("Pictures", "OneDrive/Pictures", "Desktop", "Downloads"):
            q = home / sub
            if q.is_dir():
                places.append({"name": str(q), "path": str(q), "drive": False})
        return {"path": None, "parent": None, "dirs": places, "pictures_here": 0}
    p = Path(path.strip().strip('"')).expanduser()
    if not p.is_dir():
        raise HTTPException(status_code=400, detail=f"{p} is not a folder this computer can see.")
    p = p.resolve()
    dirs = []
    try:
        with os.scandir(p) as it:
            for e in it:
                try:
                    if not e.is_dir() or e.name.startswith((".", "$")) or e.name.lower() in media_hub.SKIP_DIRS:
                        continue
                except OSError:
                    continue
                dirs.append({"name": e.name, "path": str(Path(e.path)), "pictures": _count_pictures(Path(e.path), 400)})
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Can't open {p}: {exc.strerror or exc}")
    dirs.sort(key=lambda d: d["name"].lower())
    parent = str(p.parent) if p.parent != p else ""
    return {"path": str(p), "parent": parent, "dirs": dirs[:3000], "pictures_here": _count_pictures(p)}


# ---------------------------------------------------------------- sending photos from a phone

VIDEO_UP = {".mp4", ".mov", ".m4v", ".3gp", ".mkv", ".webm", ".avi"}
UPLOAD_MAX = 20 * 1024 ** 3
_up_timer: dict[str, Any] = {"t": None}


# ---- asking a drive something without ever making a page wait on it
# A USB drive that is busy (a big copy, waking up) can take many seconds to answer even "is this a folder?".
# Pages use the last answer and a background thread asks again.
_drv: dict[str, Any] = {"at": 0.0, "val": None, "busy": False}
_reach: dict[str, tuple[float, bool]] = {}
_reach_busy: set[str] = set()
_drv_lock = threading.Lock()


def _refresh_drives() -> None:
    try:
        _drv["val"] = media_hub.list_drives()
        _drv["at"] = time.time()
    finally:
        _drv["busy"] = False


def _drives(wait: float = 3.0) -> list[dict]:
    with _drv_lock:
        stale = time.time() - _drv["at"] > 30
        start = stale and not _drv["busy"]
        if start:
            _drv["busy"] = True
    if start:
        t = threading.Thread(target=_refresh_drives, name="medialab-drives", daemon=True)
        t.start()
        if _drv["val"] is None:
            t.join(wait)
    return list(_drv["val"] or [])


def _reachable(path: str | Path, wait: float = 1.0) -> bool:
    """Path(path).is_dir(), but never blocks for more than a moment; the last answer is used meanwhile."""
    key = str(path)
    now = time.time()
    hit = _reach.get(key)
    if hit and now - hit[0] < 20:
        return hit[1]
    if key not in _reach_busy:
        _reach_busy.add(key)

        def ask():
            try:
                _reach[key] = (time.time(), Path(key).is_dir())
            except OSError:
                _reach[key] = (time.time(), False)
            finally:
                _reach_busy.discard(key)
        t = threading.Thread(target=ask, daemon=True)
        t.start()
        t.join(wait)
    hit = _reach.get(key)
    return hit[1] if hit else True   # still asking: assume it's there rather than say it's gone


HOLD = Path.home() / "Pictures" / "MediaLab uploads"   # on the laptop, while the chosen drive is unplugged
_move_lock = threading.Lock()
MOVE: dict[str, Any] = {"running": False, "moved": 0, "last": None, "error": None, "current": "", "done": 0, "total": 0}


def _drive_of(path: str | Path, drives: list[dict] | None = None) -> dict | None:
    me = _norm(path)
    best = None
    for d in drives if drives is not None else _drives():
        dp = _norm(d["path"])
        if (me == dp or me.startswith(dp + os.sep) or (dp.endswith(":") and me.startswith(dp + "\\"))) and \
                (best is None or len(dp) > len(_norm(best["path"]))):
            best = d
    return best


def _cfg_for(folder: Path, drives: list[dict] | None = None) -> dict:
    """Remember a folder by its drive's identity, so E: is still found if Windows gives it another letter."""
    d = _drive_of(folder, drives)
    if d and d.get("serial"):
        return {"serial": d["serial"], "root": d["path"], "rel": os.path.relpath(folder, d["path"]), "label": d.get("label") or ""}
    return {"serial": None, "root": str(folder), "rel": ".", "label": ""}


def _default_target() -> dict | None:
    """Automatic: the external drive that already holds your photos, else an external library drive."""
    drives = _drives()
    external = [d for d in drives if not d.get("system")]
    with _conn() as conn:
        chosen = [r["path"] for r in conn.execute("SELECT path FROM photo_sources ORDER BY id")]
        library = [r["path"] for r in conn.execute("SELECT path FROM media_sources ORDER BY id")]
    for p in chosen:
        if _norm(p).startswith(_norm(HOLD)):
            continue
        if _drive_of(p, external):
            return _cfg_for(Path(p) / "Phone uploads", drives)
    for p in library:
        d = _drive_of(p, external)
        if d:
            return _cfg_for(Path(d["path"]) / "Photos" / "Phone uploads", drives)
    return None


def _target_cfg() -> tuple[dict | None, bool]:
    """(where phone uploads should go, chosen automatically?)"""
    import music_hub
    v = music_hub.setting("photo_upload_target", "")
    if v:
        try:
            cfg = json.loads(v)
            return cfg, bool(cfg.get("auto"))
        except ValueError:
            pass
    legacy = music_hub.setting("photo_upload_folder", "")
    if legacy:
        return _cfg_for(Path(legacy)), False
    cfg = _default_target()
    if cfg:   # remember it, so it's still known while that drive is unplugged
        cfg["auto"] = True
        music_hub.set_setting("photo_upload_target", json.dumps(cfg))
    return cfg, True


def _target_dir(cfg: dict | None = None) -> Path | None:
    """The chosen folder if its drive is plugged in now, else None."""
    if cfg is None:
        cfg, _ = _target_cfg()
    if not cfg:
        return None
    root = cfg["root"]
    if cfg.get("serial"):
        for d in _drives():
            if d.get("serial") == cfg["serial"]:
                root = d["path"]
                break
        else:
            return None
    if not _reachable(root):
        return None
    return Path(root) / cfg["rel"] if cfg["rel"] not in ("", ".") else Path(root)


def _target_text(cfg: dict | None) -> str:
    if not cfg:
        return ""
    t = _target_dir(cfg)
    if t:
        return str(t)
    return str(Path(cfg["root"]) / cfg["rel"]) if cfg["rel"] not in ("", ".") else cfg["root"]


def upload_folder() -> Path:
    return _target_dir() or HOLD


def _waiting_files() -> list[Path]:
    if not HOLD.is_dir():
        return []
    out = []
    for dirpath, dirnames, filenames in os.walk(HOLD):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        out += [Path(dirpath) / f for f in filenames if not f.startswith((".partial-", "."))]
    return out


def _gentle_copy(src: Path, dst: Path, chunk: int = 4 * 1024 * 1024) -> None:
    """Copy like shutil.copy2, in 4 MB pieces, pausing while someone is watching from a drive."""
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while True:
            b = fi.read(chunk)
            if not b:
                break
            fo.write(b)
            if media_hub.watching():
                time.sleep(0.5)
    shutil.copystat(src, dst)


def move_waiting() -> int:
    """Move uploads that were kept on the laptop to the chosen drive, now that it's plugged in.
    Each file keeps its year/month folder, its favourites and tags, and its place in the duplicate list."""
    import hashlib
    target = _target_dir()
    if not target or _norm(target) == _norm(HOLD) or _norm(target).startswith(_norm(HOLD) + os.sep):
        return 0
    files = _waiting_files()
    if not files or not _move_lock.acquire(blocking=False):
        return 0
    moved, had_video = 0, False
    MOVE.update(running=True, error=None, done=0, total=len(files), current="")
    try:
        target.mkdir(parents=True, exist_ok=True)
        _ensure_upload_root(target)
        hold_root, tgt_root = _root_for(HOLD), _root_for(target)
        hold_lib, tgt_lib = _lib_ids_for(HOLD), _lib_ids_for(target)
        for src in files:
            MOVE["current"] = src.name
            rel = src.relative_to(HOLD)
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            size = src.stat().st_size
            digest = hashlib.sha256(src.read_bytes()).hexdigest() if size < 2 * 1024 ** 3 else None
            stem, ext, n = dest.stem, dest.suffix, 2
            same = False
            while dest.exists():
                if digest and dest.stat().st_size == size and hashlib.sha256(dest.read_bytes()).hexdigest() == digest:
                    same = True
                    break
                dest = dest.with_name(f"{stem} ({n}){ext}")
                n += 1
            if same:
                pass           # the very same file is already on the drive; the laptop copy goes below
            else:
                part = dest.with_name(".partial-" + dest.name)
                try:
                    media_hub.wait_while_watching(300)
                    with DISK_JOB:
                        _gentle_copy(src, part)
                except OSError:
                    part.unlink(missing_ok=True)
                    raise
                if part.stat().st_size != size:
                    part.unlink(missing_ok=True)
                    raise OSError(f"Copy of {src.name} came out the wrong size; left it on the laptop.")
                os.replace(part, dest)
            had_video = had_video or src.suffix.lower() in VIDEO_UP
            old_rel = rel.as_posix()
            with _conn() as conn:
                conn.execute("UPDATE photo_uploads SET path = ? WHERE path = ?", (str(dest), str(src)))
                if hold_root and tgt_root:
                    new_rel = Path(os.path.relpath(dest, tgt_root["path"])).as_posix()
                    hold_rel = Path(os.path.relpath(src, hold_root["path"])).as_posix()
                    conn.execute("UPDATE OR IGNORE photo_items SET source_id = ?, rel_path = ?, folder = ?, missing = 0 "
                                 "WHERE source_id = ? AND rel_path = ?",
                                 (tgt_root["id"], new_rel, str(PurePosixPath(new_rel).parent), hold_root["id"], hold_rel))
                if hold_lib and tgt_lib:
                    with _conn() as c2:
                        h = c2.execute("SELECT path FROM media_sources WHERE id = ?", (hold_lib[0],)).fetchone()
                        t = c2.execute("SELECT path FROM media_sources WHERE id = ?", (tgt_lib[0],)).fetchone()
                    if h and t:
                        conn.execute("UPDATE OR IGNORE media_items SET source_id = ?, rel_path = ? WHERE source_id = ? AND rel_path = ?",
                                     (tgt_lib[0], Path(os.path.relpath(dest, t["path"])).as_posix(), hold_lib[0],
                                      Path(os.path.relpath(src, h["path"])).as_posix()))
            src.unlink()   # only once the drive copy is in place and catalogued
            moved += 1
            MOVE["done"] = moved
            MOVE["moved"] += 1
        for dirpath, dirnames, filenames in sorted(os.walk(HOLD), key=lambda x: -len(x[0])):
            if Path(dirpath) != HOLD and not os.listdir(dirpath):
                try:
                    os.rmdir(dirpath)
                except OSError:
                    pass
    except Exception as exc:
        log.exception("Moving phone uploads to the drive failed")
        MOVE["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        MOVE.update(running=False, last=_now())
        _move_lock.release()
    if moved:
        log.info("Moved %s phone upload(s) to %s", moved, target)
        _catalogue_soon(had_video)
    return moved


def _move_loop() -> None:
    while True:
        time.sleep(60)
        try:
            if _waiting_files():
                move_waiting()
        except Exception:
            log.exception("Phone upload mover")


def _root_for(folder: Path) -> dict | None:
    me = _norm(folder)
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM photo_roots ORDER BY chosen DESC")]
    best = None
    for r in rows:
        rp = _norm(r["path"])
        if (me == rp or me.startswith(rp + os.sep)) and (best is None or len(rp) > len(_norm(best["path"]))):
            best = r
    return best


def _ensure_upload_root(folder: Path) -> None:
    """The upload folder must be somewhere Photos looks; add it as a chosen photo folder if it isn't."""
    if _root_for(folder) is None:
        with _conn() as conn:
            conn.execute("INSERT OR IGNORE INTO photo_sources(label, path, added_at) VALUES(?, ?, ?)",
                         ("Phone uploads" if folder.resolve() != HOLD.resolve() else "Phone uploads (waiting on the laptop)",
                          str(folder.resolve()), _now()))


def _catalogue_soon(had_video: bool) -> None:
    """Many files arrive one after another: catalogue a moment after the last one."""
    t = _up_timer.get("t")
    if t:
        t.cancel()
    _up_timer["video"] = _up_timer.get("video") or had_video

    def fire():
        if _lock.locked():   # a photo scan is running: try again shortly so new uploads still get catalogued
            _up_timer["t"] = threading.Timer(5.0, fire); _up_timer["t"].daemon = True; _up_timer["t"].start()
            return
        had = _up_timer.pop("video", False)
        _up_timer["t"] = None

        def work():
            _chosen_cache["at"] = 0
            scan_all()
            if had:
                purge_library_phone_videos()
        threading.Thread(target=work, name="medialab-photos-upload", daemon=True).start()
    _up_timer["t"] = threading.Timer(3.0, fire)
    _up_timer["t"].daemon = True
    _up_timer["t"].start()


def _lib_ids_for(folder: Path) -> list[int]:
    me = _norm(folder)
    with _conn() as conn:
        return [x["id"] for x in conn.execute("SELECT id, path FROM media_sources")
                if me == _norm(x["path"]) or me.startswith(_norm(x["path"]) + os.sep)]


@router.get("/upload")
def upload_info():
    cfg, auto = _target_cfg()
    t = _target_dir(cfg)
    f = t or HOLD
    with _conn() as conn:
        n = conn.execute("SELECT COUNT(*) FROM photo_uploads").fetchone()[0]
    return {"folder": str(f), "target": _target_text(cfg), "target_drive": (cfg or {}).get("label") or "",
            "automatic": auto, "connected": bool(t), "has_target": bool(cfg), "holding": str(HOLD),
            "waiting": len(_waiting_files()), "move": MOVE, "uploaded": n, "in_library": bool(_lib_ids_for(f))}


class UploadFolderBody(BaseModel):
    folder: str = Field(min_length=1, max_length=1000)


@router.put("/upload/folder")
def set_upload_folder(body: UploadFolderBody):
    import music_hub
    p = Path(body.folder.strip().strip('"')).expanduser()
    if not p.is_dir():
        raise HTTPException(status_code=400, detail=f"{p} is not a folder this computer can see.")
    music_hub.set_setting("photo_upload_target", json.dumps(_cfg_for(p.resolve())))
    music_hub.set_setting("photo_upload_folder", "")
    threading.Thread(target=move_waiting, name="medialab-photos-move", daemon=True).start()
    return upload_info()


@router.delete("/upload/folder")
def automatic_upload_folder():
    """Go back to choosing the drive automatically."""
    import music_hub
    music_hub.set_setting("photo_upload_target", "")
    music_hub.set_setting("photo_upload_folder", "")
    threading.Thread(target=move_waiting, name="medialab-photos-move", daemon=True).start()
    return upload_info()


@router.post("/upload/move")
def move_now():
    return {"moved": move_waiting(), **upload_info()}


def _still_have(path: str) -> bool:
    """True if we have this file: it's there, or it's on the chosen drive while that drive is unplugged."""
    if Path(path).is_file():
        return True
    cfg, _ = _target_cfg()
    if cfg and not _target_dir(cfg) and not _norm(path).startswith(_norm(HOLD) + os.sep):
        return True
    return False


def _safe_name(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/")).strip().strip(".")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)[:180]
    return name or "photo.jpg"


def _file_sha256(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _finish_upload(tmp: Path, name: str, ext: str, size: int, digest: str, modified: float | None, base: Path) -> dict:
    """Put a received upload in place: <base>/<year>/<year-month>/<name>, or say it's already there."""
    with _conn() as conn:
        dup = conn.execute("SELECT path FROM photo_uploads WHERE sha256 = ?", (digest,)).fetchone()
    if dup and _still_have(dup["path"]):
        tmp.unlink(missing_ok=True)
        return {"status": "duplicate", "path": dup["path"]}
    taken = None
    if ext in PHOTO_EXTS:
        taken = _parse_exif_date(read_meta(tmp).get("taken"))
    taken = taken or date_from_name(name)
    if not taken and modified:
        try:
            taken = datetime.fromtimestamp(modified / 1000).strftime("%Y-%m-%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            taken = None
    taken = taken or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    folder = base / taken[:4] / taken[:7]
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / name
    stem, n = os.path.splitext(name)[0], 2
    while dest.exists():
        # same name: the same file only if size and contents match (read in pieces, never all at once)
        if dest.stat().st_size == size and _file_sha256(dest) == digest:
            tmp.unlink(missing_ok=True)
            with _conn() as conn:
                conn.execute("INSERT OR IGNORE INTO photo_uploads(sha256, path, size, uploaded_at) VALUES(?, ?, ?, ?)",
                             (digest, str(dest), size, _now()))
            return {"status": "duplicate", "path": str(dest)}
        dest = folder / f"{stem} ({n}){ext}"
        n += 1
    os.replace(tmp, dest)
    if modified:
        try:
            os.utime(dest, (time.time(), modified / 1000))
        except (OSError, OverflowError, ValueError):
            pass
    with _conn() as conn:
        conn.execute("INSERT OR REPLACE INTO photo_uploads(sha256, path, size, uploaded_at) VALUES(?, ?, ?, ?)",
                     (digest, str(dest), size, _now()))
    return {"status": "saved", "path": str(dest), "taken_at": taken}


@router.post("/upload/file")
async def upload_file(request: Request, name: str = Query(max_length=400), modified: float | None = Query(default=None),
                      sha256: str | None = Query(default=None, max_length=64)):
    """One file, sent as the request body (the original bytes, so dates and camera data are kept).
    Saved as <upload folder>/<year>/<year-month>/<name>. The same file twice is saved once."""
    import hashlib
    import uuid
    name = _safe_name(name)
    ext = os.path.splitext(name)[1].lower()
    if ext not in PHOTO_EXTS and ext not in VIDEO_UP:
        raise HTTPException(status_code=400, detail=f"{name}: only photos and videos can be sent here.")
    ensure_schema()
    if sha256:
        with _conn() as conn:
            dup = conn.execute("SELECT path FROM photo_uploads WHERE sha256 = ?", (sha256.lower(),)).fetchone()
        if dup and _still_have(dup["path"]):
            return {"status": "duplicate", "path": dup["path"]}
    base = upload_folder()
    base.mkdir(parents=True, exist_ok=True)
    tmp = base / f".partial-{uuid.uuid4().hex}{ext}"
    h, size = hashlib.sha256(), 0
    try:
        with open(tmp, "wb") as out:
            buf = bytearray()
            async for chunk in request.stream():
                size += len(chunk)
                if size > UPLOAD_MAX:
                    raise HTTPException(status_code=413, detail="That file is too big.")
                buf += chunk
                if len(buf) >= 4 * 1024 * 1024:   # hash and write in 4 MB steps, off the main loop
                    block, buf = bytes(buf), bytearray()
                    await asyncio.to_thread(lambda b=block: (h.update(b), out.write(b)))
            if buf:
                block = bytes(buf)
                await asyncio.to_thread(lambda b=block: (h.update(b), out.write(b)))
        if size == 0:
            raise HTTPException(status_code=400, detail="The file arrived empty.")
        digest = h.hexdigest()
        # Dates, the name check and the move run off the server's main loop, so a big video doesn't hold
        # up everyone else while it's put in place.
        result = await asyncio.to_thread(_finish_upload, tmp, name, ext, size, digest, modified, base)
        if result["status"] == "duplicate":
            return result
        dest, taken = Path(result["path"]), result["taken_at"]
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    _ensure_upload_root(base)
    _catalogue_soon(ext in VIDEO_UP)
    if base != HOLD and HOLD.is_dir():
        threading.Thread(target=move_waiting, name="medialab-photos-move", daemon=True).start()
    return {"status": "saved", "path": str(dest), "taken_at": taken, "size": size}


@router.get("/shows")
def shows():
    ensure_schema()
    with _conn() as conn:
        out = []
        for r in conn.execute("SELECT * FROM photo_shows ORDER BY id").fetchall():
            rules = ShowRules(**json.loads(r["rules"] or "{}"))
            w, a = _where(rules, ["COALESCE(p.kind, 'photo') = 'photo'"])
            c = conn.execute(f"SELECT COUNT(*) n, MAX(id) cover FROM photo_items p WHERE {w}", a).fetchone()
            out.append({"id": r["id"], "name": r["name"], "rules": rules.model_dump() if hasattr(rules, "model_dump") else rules.dict(),
                        "count": c["n"], "thumb_url": f"/api/photos/thumb/{c['cover']}" if c["cover"] else None})
    return {"shows": out}


class ShowBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    rules: ShowRules = Field(default_factory=ShowRules)


@router.post("/shows")
def create_show(body: ShowBody):
    with _conn() as conn:
        sid = conn.execute("INSERT INTO photo_shows(name, rules, created_at) VALUES(?, ?, ?)",
                           (body.name.strip(), body.rules.model_dump_json() if hasattr(body.rules, "model_dump_json") else body.rules.json(), _now())).lastrowid
    return {"id": sid}


@router.put("/shows/{show_id}")
def update_show(show_id: int, body: ShowBody):
    with _conn() as conn:
        conn.execute("UPDATE photo_shows SET name = ?, rules = ? WHERE id = ?",
                     (body.name.strip(), body.rules.model_dump_json() if hasattr(body.rules, "model_dump_json") else body.rules.json(), show_id))
    return {"ok": True}


@router.delete("/shows/{show_id}")
def delete_show(show_id: int):
    with _conn() as conn:
        conn.execute("DELETE FROM photo_shows WHERE id = ?", (show_id,))
    return {"ok": True}


@router.post("/slideshow")
def slideshow(rules: ShowRules, shuffle: bool = True, limit: int = Query(2000, le=20000)):
    """The photos for a slideshow from rules given directly (a one-off, from the current view)."""
    w, a = _where(rules, ["COALESCE(p.kind, 'photo') = 'photo'"])
    with _conn() as conn:
        rows = [_out(r) for r in conn.execute(f"SELECT * FROM photo_items p WHERE {w} ORDER BY taken_at", a)]
    if shuffle:
        random.shuffle(rows)
    return {"photos": rows[:limit], "total": len(rows)}


@router.get("/shows/{show_id}/play")
def play_show(show_id: int, shuffle: bool = True, limit: int = Query(2000, le=20000)):
    with _conn() as conn:
        r = conn.execute("SELECT * FROM photo_shows WHERE id = ?", (show_id,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Slideshow not found.")
    res = slideshow(ShowRules(**json.loads(r["rules"] or "{}")), shuffle, limit)
    return {"name": r["name"], **res}
