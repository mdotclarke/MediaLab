"""MediaLab: smart Photos. Search by what's in a picture, albums that fill themselves, places and near-duplicates.

Everything runs on this computer, offline, once a one-time download is done:

  * Picture understanding: CLIP (ViT-B/32, as ONNX files) turns every photo into 512 numbers that describe
    what is in it, and turns a search ("dog on the beach") into the same kind of numbers. Close numbers mean
    a match. The same numbers sort photos into albums (Beach, Snow, Dogs, Food…) and find "More like this".
  * Near-duplicates: a 64-bit picture fingerprint (dHash) plus the CLIP numbers group bursts and copies,
    and a sharpness score suggests the best one. Nothing is ever deleted: "Hide the others" only hides.
  * Places: GPS positions get a town, county, region and country from the GeoNames list kept on disk.

Gentle on USB drives: one photo at a time, from the small preview Photos already makes (made once if it's
missing, under photos.DISK_JOB so only one job reads the drives), waiting while anything plays, while
Photos is scanning, or while paused. CPU work uses two threads at a low priority.

Needs: numpy, onnxruntime, tokenizers and Pillow (pip install numpy onnxruntime tokenizers pillow).
Without them the rest of MediaLab is unchanged, and search still matches folders, tags and places.

Endpoints under /api/photos/smart.
"""
from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import shutil
import sys
import threading
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import media_hub
import photos

log = logging.getLogger("medialab.photo_smart")
router = APIRouter(prefix="/api/photos/smart", tags=["photos"])

DATA = Path(os.getenv("MEDIALAB_SMART_DIR", media_hub.CACHE_DIR / "smart_photos")).resolve()
MODEL_DIR = DATA / "clip-vit-base-patch32"
GEO_DIR = DATA / "geonames"
MODEL_ID = "clip-vit-b32"
HF = "https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/main/"
# (file kept as, candidates to download in order of preference)
MODEL_FILES = {
    "vision.onnx": ["onnx/vision_model.onnx", "onnx/vision_model_fp16.onnx", "onnx/vision_model_quantized.onnx"],
    "text.onnx": ["onnx/text_model_quantized.onnx", "onnx/text_model.onnx"],
    "tokenizer.json": ["tokenizer.json"],
}
GEO = "https://download.geonames.org/export/dump/"
GEO_FILES = {"cities1000.txt": "cities1000.zip", "admin1CodesASCII.txt": "admin1CodesASCII.txt",
             "admin2Codes.txt": "admin2Codes.txt", "countryInfo.txt": "countryInfo.txt"}
THREADS = int(os.getenv("MEDIALAB_SMART_THREADS", "2"))
MEAN = (0.48145466, 0.4578275, 0.40821073)
STD = (0.26862954, 0.26130258, 0.27577711)

# Albums that fill themselves. Each has a few ways of saying it; the numbers of all of them are averaged.
ALBUMS: list[tuple[str, str, list[str]]] = [
    ("beach", "Beach", ["a photo of a sandy beach", "people on a beach by the sea", "a beach with waves and sand"]),
    ("sea", "Sea and boats", ["a photo of the sea", "a boat on the water", "a harbour with boats", "a lake"]),
    ("snow", "Snow", ["a photo of snow", "a snowy landscape", "people playing in the snow", "a snowman"]),
    ("mountains", "Mountains and hills", ["a photo of mountains", "a view from a hill top", "hiking on a mountain path"]),
    ("woods", "Woods and countryside", ["a photo of a forest", "a path through the woods", "green fields in the countryside"]),
    ("sunsets", "Sunsets and skies", ["a sunset", "a sunrise over the horizon", "a colourful evening sky"]),
    ("night", "Night and lights", ["a photo taken at night", "city lights at night", "fireworks in the night sky"]),
    ("city", "Towns and cities", ["a city street", "buildings in a city centre", "a busy town square"]),
    ("landmarks", "Buildings and landmarks", ["a castle", "a church or cathedral", "a famous landmark", "a historic building"]),
    ("dogs", "Dogs", ["a photo of a dog", "a puppy", "a dog on a walk"]),
    ("cats", "Cats", ["a photo of a cat", "a kitten"]),
    ("animals", "Animals and birds", ["a bird", "a horse", "farm animals", "an animal at the zoo", "wild animals"]),
    ("food", "Food and drink", ["a photo of food", "a plate of food on a table", "a meal at a restaurant", "a drink in a glass"]),
    ("parties", "Parties and birthdays", ["a birthday cake with candles", "a party with balloons", "people celebrating at a party"]),
    ("christmas", "Christmas", ["a christmas tree", "christmas decorations and presents", "a christmas dinner"]),
    ("flowers", "Flowers and gardens", ["a photo of flowers", "a garden with flowers", "a close-up of a flower"]),
    ("babies", "Babies", ["a baby", "a newborn baby", "a toddler"]),
    ("kids", "Children playing", ["children playing", "a child at a playground"]),
    ("groups", "Groups and family", ["a group photo of people", "a family posing together", "friends smiling at the camera"]),
    ("selfies", "Selfies", ["a selfie", "a close-up selfie of a face"]),
    ("sport", "Sport", ["people playing sport", "a football match", "a sports stadium"]),
    ("cars", "Cars and transport", ["a car", "a train", "an aeroplane", "a motorbike"]),
    ("documents", "Documents and receipts", ["a photo of a document", "a receipt", "a page of printed text", "a letter or a form"]),
    ("screenshots", "Screenshots", ["a screenshot of a phone screen", "a screenshot of a website", "a screenshot of an app"]),
]
# Pictures that are none of the above compete with these, so a living room isn't forced into an album.
OTHER = ["a photo", "a photo of a room indoors", "a close-up photo of an object", "a blurry photo", "a photo of a person",
         "a photo of a wall", "a photo of a television", "a photo of a desk"]
LABEL_SCALE = 100.0      # CLIP's own sharpness for comparing labels
LABEL_MIN = 0.30         # share of the vote a label needs for its album
SEARCH_FLOOR = 0.215     # weakest text match shown at all
SEARCH_SPAN = 0.075      # results within this of the best match are shown
LIKE_MIN = 0.80          # "More like this": how close another photo's numbers must be
BURST_SECONDS = 15 * 60  # near-duplicates are looked for among photos taken this close together
BURST_BITS = 10          # fingerprints this close (of 64 bits) are near-duplicates…
BURST_COS = 0.93         # …or CLIP numbers this close

SCHEMA = """
CREATE TABLE IF NOT EXISTS photo_smart (
  photo_id INTEGER PRIMARY KEY,
  mtime REAL,
  model TEXT,
  vec BLOB,                 -- 512 float16, length 1
  dhash INTEGER,            -- 64-bit picture fingerprint (signed)
  sharp REAL,               -- sharpness: higher is crisper
  done_at TEXT,
  error TEXT
);
CREATE TABLE IF NOT EXISTS photo_places (
  photo_id INTEGER PRIMARY KEY,
  lat REAL, lon REAL,
  place TEXT, area TEXT, region TEXT, country TEXT, cc TEXT, km REAL
);
CREATE INDEX IF NOT EXISTS photo_places_place ON photo_places(country, region, place);
CREATE TABLE IF NOT EXISTS photo_smart_albums (   -- searches you saved as albums
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  query TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS photo_smart_out (      -- "Not in this album": your choice beats the guess
  album TEXT NOT NULL,
  photo_id INTEGER NOT NULL,
  PRIMARY KEY (album, photo_id)
);
CREATE TABLE IF NOT EXISTS photo_smart_settings (k TEXT PRIMARY KEY, v TEXT);
"""

STATE: dict[str, Any] = {"running": False, "paused": False, "done": 0, "todo": 0, "current": "", "waiting": "", "error": None,
                         "download": None, "places_done": 0}
_wake = threading.Event()
_dl_lock = threading.Lock()
_idx_lock = threading.Lock()
_INDEX: dict[str, Any] = {"ver": -1, "ids": None, "mat": None, "pos": {}, "labels": None, "lab_ver": -1}
_VER = [0]       # goes up whenever vectors change
_TEXT_CACHE: dict[str, Any] = {}


def _conn():
    return media_hub._conn()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_schema() -> None:
    photos.ensure_schema()
    with _conn() as conn:
        conn.executescript(SCHEMA)


def _setting(k: str, default: str | None = None) -> str | None:
    with _conn() as conn:
        r = conn.execute("SELECT v FROM photo_smart_settings WHERE k = ?", (k,)).fetchone()
    return r[0] if r else default


def _set(k: str, v: str) -> None:
    with _conn() as conn:
        conn.execute("INSERT INTO photo_smart_settings(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", (k, v))


# ---------------------------------------------------------------- what's installed

def missing_packages() -> list[str]:
    out = []
    for mod, pkg in (("numpy", "numpy"), ("onnxruntime", "onnxruntime"), ("tokenizers", "tokenizers"), ("PIL", "pillow")):
        try:
            __import__(mod)
        except Exception:
            out.append(pkg)
    return out


def model_ready() -> bool:
    return all((MODEL_DIR / k).is_file() for k in MODEL_FILES)


def geo_ready() -> bool:
    return all((GEO_DIR / k).is_file() for k in GEO_FILES)


# ---------------------------------------------------------------- one-time download

def _fetch(url: str, dest: Path, label: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "MediaLab/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            STATE["download"] = {"file": label, "got": got, "total": total}
    os.replace(part, dest)


def download_all() -> None:
    """Fetch the model and the place list once. Safe to run again: files already here are kept."""
    if not _dl_lock.acquire(blocking=False):
        return
    try:
        STATE["error"] = None
        for keep, cands in MODEL_FILES.items():
            dest = MODEL_DIR / keep
            if dest.is_file():
                continue
            last: Exception | None = None
            for c in cands:
                try:
                    _fetch(HF + c, dest, f"Picture model: {keep}")
                    _set(f"model_file:{keep}", c)
                    last = None
                    break
                except Exception as e:  # try the next form of the file
                    last = e
            if last:
                raise RuntimeError(f"Couldn't download the picture model ({keep}): {last}")
        for keep, remote in GEO_FILES.items():
            dest = GEO_DIR / keep
            if dest.is_file():
                continue
            if remote.endswith(".zip"):
                z = GEO_DIR / remote
                _fetch(GEO + remote, z, "Place names")
                with zipfile.ZipFile(z) as zf:
                    with zf.open(keep) as src, open(dest.with_name(keep + ".part"), "wb") as out:
                        shutil.copyfileobj(src, out)
                os.replace(dest.with_name(keep + ".part"), dest)
                z.unlink(missing_ok=True)
            else:
                _fetch(GEO + remote, dest, "Place names")
    except Exception as e:
        log.warning("Smart photos download: %s", e)
        STATE["error"] = str(e)
    finally:
        STATE["download"] = None
        _dl_lock.release()
        _wake.set()


# ---------------------------------------------------------------- the picture model

class Clip:
    _inst: "Clip | None" = None
    _lock = threading.Lock()

    @classmethod
    def get(cls) -> "Clip":
        with cls._lock:
            if cls._inst is None:
                cls._inst = Clip()
            return cls._inst

    def __init__(self) -> None:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
        self.np = np
        so = ort.SessionOptions()
        so.intra_op_num_threads = THREADS
        so.inter_op_num_threads = 1
        so.log_severity_level = 3
        prov = ["CPUExecutionProvider"]
        self.vis = ort.InferenceSession(str(MODEL_DIR / "vision.onnx"), so, providers=prov)
        self.txt = ort.InferenceSession(str(MODEL_DIR / "text.onnx"), so, providers=prov)
        self.tok = Tokenizer.from_file(str(MODEL_DIR / "tokenizer.json"))
        self.tok.no_padding()
        self.tok.enable_truncation(77)
        vi = self.vis.get_inputs()[0]
        self.vis_in = vi.name
        self.vis_half = "float16" in vi.type
        self.size = vi.shape[-1] if isinstance(vi.shape[-1], int) else 224
        self.vis_out = self._pick(self.vis, "image_embeds")
        self.txt_out = self._pick(self.txt, "text_embeds")
        self.lock = threading.Lock()

    @staticmethod
    def _pick(sess, want: str) -> str:
        outs = sess.get_outputs()
        for o in outs:
            if o.name == want:
                return o.name
        for o in outs:
            if len(o.shape) == 2:
                return o.name
        return outs[0].name

    def _norm(self, v):
        np = self.np
        v = v.astype(np.float32)
        return v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-8)

    def pixels(self, im):
        """CLIP's own preparation: shortest side to 224, centre crop, colour scaled."""
        from PIL import Image
        np = self.np
        im = im.convert("RGB")
        s = self.size
        w, h = im.size
        k = s / min(w, h)
        im = im.resize((max(s, round(w * k)), max(s, round(h * k))), Image.BICUBIC)
        w, h = im.size
        l, t = (w - s) // 2, (h - s) // 2
        im = im.crop((l, t, l + s, t + s))
        a = np.asarray(im, dtype=np.float32) / 255.0
        a = (a - np.array(MEAN, dtype=np.float32)) / np.array(STD, dtype=np.float32)
        return a.transpose(2, 0, 1)

    def images(self, ims: list) -> Any:
        np = self.np
        x = np.stack([self.pixels(im) for im in ims])
        if self.vis_half:
            x = x.astype(np.float16)
        with self.lock:
            out = self.vis.run([self.vis_out], {self.vis_in: x})[0]
        return self._norm(out)

    def text(self, t: str) -> Any:
        key = t.strip().lower()
        if key in _TEXT_CACHE:
            return _TEXT_CACHE[key]
        np = self.np
        ids = self.tok.encode(key).ids
        feeds: dict[str, Any] = {}
        for i in self.txt.get_inputs():
            if "mask" in i.name:
                feeds[i.name] = np.ones((1, len(ids)), dtype=np.int64)
            elif "position" in i.name:
                feeds[i.name] = np.arange(len(ids), dtype=np.int64)[None]
            else:
                feeds[i.name] = np.array([ids], dtype=np.int64)
        with self.lock:
            out = self.txt.run([self.txt_out], feeds)[0]
        v = self._norm(out)[0]
        if len(_TEXT_CACHE) > 500:
            _TEXT_CACHE.clear()
        _TEXT_CACHE[key] = v
        return v

    def texts(self, ts: list[str]) -> Any:
        v = self.np.stack([self.text(t) for t in ts]).mean(0)
        return v / max(float(self.np.linalg.norm(v)), 1e-8)


def _clip_ok() -> bool:
    return not missing_packages() and model_ready()


# ---------------------------------------------------------------- fingerprints

def dhash(im) -> int:
    from PIL import Image
    g = im.convert("L").resize((9, 8), Image.LANCZOS)
    px = list(g.getdata())
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (1 if px[row * 9 + col] < px[row * 9 + col + 1] else 0)
    return bits - (1 << 64) if bits >= (1 << 63) else bits    # SQLite keeps signed 64-bit numbers


def sharpness(im) -> float:
    import numpy as np
    from PIL import Image
    g = im.convert("L")
    g.thumbnail((320, 320), Image.BILINEAR)
    a = np.asarray(g, dtype=np.float32)
    if a.shape[0] < 3 or a.shape[1] < 3:
        return 0.0
    lap = a[1:-1, :-2] + a[1:-1, 2:] + a[:-2, 1:-1] + a[2:, 1:-1] - 4 * a[1:-1, 1:-1]
    return float(lap.var())


def _bits(a: int, b: int) -> int:
    return bin((a ^ b) & ((1 << 64) - 1)).count("1")


# ---------------------------------------------------------------- the background indexer

def _allowed_sql(include_hidden: bool = True) -> tuple[str, list]:
    return photos._where(photos.ShowRules(include_hidden=include_hidden))


_SKIP_SOURCES: set[int] = set()     # drives that aren't plugged in, worked out at the start of each round


def _offline_sources() -> set[int]:
    with _conn() as conn:
        roots = conn.execute("SELECT id, path FROM photo_roots").fetchall()
    return {r["id"] for r in roots if not photos._reachable(r["path"])}


def _todo(limit: int = 64) -> list[dict]:
    w, a = _allowed_sql()
    if _SKIP_SOURCES:
        w += f" AND p.source_id NOT IN ({','.join(str(int(i)) for i in _SKIP_SOURCES)})"
    with _conn() as conn:
        rows = conn.execute(
            f"""SELECT p.id, p.mtime, p.kind FROM photo_items p LEFT JOIN photo_smart s ON s.photo_id = p.id
                WHERE {w} AND (s.photo_id IS NULL OR s.model IS NOT ? OR s.mtime IS NOT p.mtime)
                  AND (s.error IS NULL OR s.done_at < ?)
                ORDER BY p.taken_at DESC LIMIT ?""",
            (*a, MODEL_ID, _retry_after(), limit)).fetchall()
        STATE["todo"] = conn.execute(
            f"""SELECT COUNT(*) FROM photo_items p LEFT JOIN photo_smart s ON s.photo_id = p.id
                WHERE {w} AND (s.photo_id IS NULL OR s.model IS NOT ? OR s.mtime IS NOT p.mtime)""", (*a, MODEL_ID)).fetchone()[0]
    return [dict(r) for r in rows]


def _retry_after() -> str:
    return datetime.fromtimestamp(time.time() - 7 * 86400, timezone.utc).isoformat()   # a failed picture is tried again a week later


def _wait_turn() -> bool:
    """Wait until it's polite to work: nothing playing, Photos not scanning, not paused. False if paused."""
    while True:
        if STATE["paused"]:
            STATE["waiting"] = "Paused"
            return False
        if media_hub.watching():
            STATE["waiting"] = "Waiting while something plays"
        elif photos.SCAN.get("running"):
            STATE["waiting"] = "Waiting while Photos looks for new pictures"
        else:
            STATE["waiting"] = ""
            return True
        time.sleep(5)


def _preview(row: dict) -> Path | None:
    """The 480-pixel preview Photos already keeps; made once from the original if it isn't there yet."""
    out = photos.THUMBS / "480" / f"{row['id']}-{int(row['mtime'] or 0)}.jpg"
    if out.is_file():
        return out
    try:
        src, _ = photos._path(row["id"])
    except HTTPException:
        return None      # its drive isn't plugged in: try again another time
    with photos.DISK_JOB:
        if not out.is_file():
            photos._make_thumb(src, out, 480)
    return out if out.is_file() else None


def _store(pid: int, mtime: Any, vec=None, dh=None, sh=None, error: str | None = None) -> None:
    import numpy as np
    blob = None if vec is None else np.asarray(vec, dtype=np.float16).tobytes()
    with _conn() as conn:
        conn.execute("""INSERT INTO photo_smart(photo_id, mtime, model, vec, dhash, sharp, done_at, error) VALUES(?,?,?,?,?,?,?,?)
                        ON CONFLICT(photo_id) DO UPDATE SET mtime=excluded.mtime, model=excluded.model, vec=excluded.vec,
                        dhash=excluded.dhash, sharp=excluded.sharp, done_at=excluded.done_at, error=excluded.error""",
                     (pid, mtime, MODEL_ID if error is None else None, blob, dh, sh, _now(), error))


def index_some(batch: int = 8) -> int:
    """Look at a few photos. Returns how many were done (0 when nothing is left or it's not the time)."""
    from PIL import Image
    clip = Clip.get()
    rows = _todo(batch * 4)
    if not rows:
        return 0
    done = 0
    skipped_offline = 0
    group: list[tuple[dict, Any]] = []
    for row in rows:
        if not _wait_turn():
            break
        STATE["current"] = str(row["id"])
        try:
            p = _preview(row)
            if p is None:
                skipped_offline += 1
                continue
            with Image.open(p) as im:
                im.load()
                group.append((row, im.copy()))
        except Exception as e:
            _store(row["id"], row["mtime"], error=str(e)[:200])
        if len(group) >= batch:
            done += _embed(clip, group)
            group = []
        time.sleep(0.05)
    if group:
        done += _embed(clip, group)
    STATE["current"] = ""
    if done == 0 and skipped_offline == len(rows):
        return 0      # all on a drive that has just been unplugged: the next round leaves it out
    return done or (1 if rows else 0)


def _embed(clip: Clip, group: list) -> int:
    try:
        vecs = clip.images([im for _, im in group])
    except Exception as e:
        log.warning("Smart photos: %s", e)
        for row, _ in group:
            _store(row["id"], row["mtime"], error=str(e)[:200])
        return 0
    for (row, im), v in zip(group, vecs):
        try:
            _store(row["id"], row["mtime"], v, dhash(im), sharpness(im))
        except Exception as e:
            _store(row["id"], row["mtime"], error=str(e)[:200])
    _VER[0] += 1
    STATE["done"] += len(group)
    return len(group)


def _lower_priority() -> None:
    try:
        if os.name == "nt":
            import ctypes
            ctypes.windll.kernel32.SetThreadPriority(ctypes.windll.kernel32.GetCurrentThread(), -2)   # THREAD_PRIORITY_LOWEST
    except Exception:
        pass


def _loop() -> None:
    _lower_priority()
    time.sleep(30)          # let MediaLab settle after starting
    while True:
        try:
            if geo_ready():
                n = place_some()
                STATE["places_done"] += n
            if _clip_ok() and not STATE["paused"]:
                STATE["running"] = True
                STATE["error"] = None
                _SKIP_SOURCES.clear()
                _SKIP_SOURCES.update(_offline_sources())
                while index_some():
                    if STATE["paused"]:
                        break
                STATE["running"] = False
        except Exception as e:
            log.exception("Smart photos indexer")
            STATE["error"] = str(e)
            STATE["running"] = False
        _wake.wait(600)
        _wake.clear()


def start_background() -> None:
    ensure_schema()
    STATE["paused"] = _setting("paused") == "1"
    threading.Thread(target=_loop, name="medialab-photo-smart", daemon=True).start()
    if _after_scan not in media_hub.AFTER_SCAN:
        media_hub.AFTER_SCAN.append(_after_scan)


def _after_scan() -> None:
    _wake.set()


# ---------------------------------------------------------------- places (offline)

class _Places:
    def __init__(self) -> None:
        self.grid: dict[tuple[int, int], list[tuple[float, float, str, str, str, str]]] = {}
        countries, admin1, admin2 = {}, {}, {}
        with open(GEO_DIR / "countryInfo.txt", encoding="utf-8") as f:
            for line in f:
                if line.startswith("#"):
                    continue
                c = line.rstrip("\n").split("\t")
                if len(c) > 4:
                    countries[c[0]] = c[4]
        with open(GEO_DIR / "admin1CodesASCII.txt", encoding="utf-8") as f:
            for line in f:
                c = line.rstrip("\n").split("\t")
                if len(c) > 1:
                    admin1[c[0]] = c[1]
        with open(GEO_DIR / "admin2Codes.txt", encoding="utf-8") as f:
            for line in f:
                c = line.rstrip("\n").split("\t")
                if len(c) > 1:
                    admin2[c[0]] = c[1]
        with open(GEO_DIR / "cities1000.txt", encoding="utf-8") as f:
            for line in f:
                c = line.split("\t")
                if len(c) < 12:
                    continue
                lat, lon, cc = float(c[4]), float(c[5]), c[8]
                a1 = admin1.get(f"{cc}.{c[10]}", "")
                a2 = admin2.get(f"{cc}.{c[10]}.{c[11]}", "")
                self.grid.setdefault((math.floor(lat), math.floor(lon)), []).append((lat, lon, c[1], a2, a1, cc))
        self.countries = countries

    def near(self, lat: float, lon: float) -> tuple[dict, float] | None:
        best, bd = None, 1e9
        cl = math.cos(math.radians(lat))
        for r in (0, 1, 2):
            for dy in range(-r, r + 1):
                for dx in range(-r, r + 1):
                    if max(abs(dx), abs(dy)) != r:
                        continue
                    for p in self.grid.get((math.floor(lat) + dy, math.floor(lon) + dx), ()):
                        d = (p[0] - lat) ** 2 + ((p[1] - lon) * cl) ** 2
                        if d < bd:
                            best, bd = p, d
            if best is not None and r >= 1:
                break
        if best is None:
            return None
        km = math.sqrt(bd) * 111.2
        return {"place": best[2], "area": best[3], "region": best[4], "country": self.countries.get(best[5], best[5]), "cc": best[5]}, km


def place_some() -> int:
    with _conn() as conn:
        rows = conn.execute("""SELECT p.id, p.lat, p.lon FROM photo_items p LEFT JOIN photo_places g ON g.photo_id = p.id
                               WHERE p.lat IS NOT NULL AND p.lon IS NOT NULL AND NOT (p.lat = 0 AND p.lon = 0)
                                 AND (g.photo_id IS NULL OR g.lat IS NOT p.lat OR g.lon IS NOT p.lon)""").fetchall()
    if not rows:
        return 0
    STATE["waiting"] = "Naming places"
    pl = _Places()
    out = []
    for r in rows:
        hit = pl.near(r["lat"], r["lon"])
        if hit:
            d, km = hit
            # far out at sea or in the wilds the nearest town is still named, with how far away it is
            out.append((r["id"], r["lat"], r["lon"], d["place"], d["area"], d["region"], d["country"], d["cc"], round(km, 1)))
        else:
            out.append((r["id"], r["lat"], r["lon"], None, None, None, None, None, None))
    with _conn() as conn:
        conn.executemany("""INSERT INTO photo_places(photo_id, lat, lon, place, area, region, country, cc, km) VALUES(?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(photo_id) DO UPDATE SET lat=excluded.lat, lon=excluded.lon, place=excluded.place, area=excluded.area,
                            region=excluded.region, country=excluded.country, cc=excluded.cc, km=excluded.km""", out)
    STATE["waiting"] = ""
    return len(out)


# ---------------------------------------------------------------- the in-memory index

def _index() -> tuple[Any, Any, dict]:
    """All photos' numbers as one matrix (ids, matrix, id → row). Rebuilt only after new photos are looked at."""
    import numpy as np
    with _idx_lock:
        if _INDEX["ver"] != _VER[0] or _INDEX["ids"] is None:
            with _conn() as conn:
                rows = conn.execute("SELECT photo_id, vec FROM photo_smart WHERE vec IS NOT NULL AND model = ?", (MODEL_ID,)).fetchall()
            ids = np.array([r[0] for r in rows], dtype=np.int64)
            mat = (np.frombuffer(b"".join(r[1] for r in rows), dtype=np.float16).reshape(len(rows), -1).astype(np.float32)
                   if rows else np.zeros((0, 512), dtype=np.float32))
            _INDEX.update(ver=_VER[0], ids=ids, mat=mat, pos={int(i): k for k, i in enumerate(ids)}, labels=None)
        return _INDEX["ids"], _INDEX["mat"], _INDEX["pos"]


def _labels() -> dict[str, Any]:
    """Each photo's albums: {key: (ids, scores)}, from the stored numbers (no drive is read)."""
    import numpy as np
    ids, mat, _ = _index()
    with _idx_lock:
        if _INDEX["labels"] is not None and _INDEX["lab_ver"] == _INDEX["ver"]:
            return _INDEX["labels"]
    clip = Clip.get()
    cls = np.stack([clip.texts(p) for _, _, p in ALBUMS] + [clip.text(o) for o in OTHER])
    res: dict[str, Any] = {}
    if len(ids):
        sims = mat @ cls.T
        e = np.exp((sims - sims.max(1, keepdims=True)) * LABEL_SCALE)
        prob = e / e.sum(1, keepdims=True)
        for k, (key, _, _) in enumerate(ALBUMS):
            sel = np.nonzero(prob[:, k] >= LABEL_MIN)[0]
            order = sel[np.argsort(-sims[sel, k])]
            res[key] = (ids[order], sims[order, k])
    with _idx_lock:
        _INDEX["labels"], _INDEX["lab_ver"] = res, _INDEX["ver"]
    return res


def _rows(ids: list[int], include_hidden: bool = False) -> list[dict]:
    """Photo rows for these ids, in this order, leaving out hidden, left-out and not-photo pictures."""
    if not ids:
        return []
    w, a = photos._where(photos.ShowRules(include_hidden=include_hidden))
    out: dict[int, dict] = {}
    with _conn() as conn:
        for i in range(0, len(ids), 900):
            part = ids[i:i + 900]
            for r in conn.execute(f"SELECT p.*, g.place, g.area, g.region, g.country FROM photo_items p "
                                  f"LEFT JOIN photo_places g ON g.photo_id = p.id WHERE {w} AND p.id IN ({','.join('?' * len(part))})",
                                  (*a, *part)):
                out[r["id"]] = photos._out(r)
    return [out[i] for i in ids if i in out]


# ---------------------------------------------------------------- understanding a search

_MONTHS = {m.lower(): i + 1 for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July",
                                                    "August", "September", "October", "November", "December"])}
_MONTHS.update({k[:3]: v for k, v in list(_MONTHS.items())})
_MONTHS["sept"] = 9
_SEASONS = {"spring": [3, 4, 5], "summer": [6, 7, 8], "autumn": [9, 10, 11], "fall": [9, 10, 11], "winter": [12, 1, 2]}
_FILLER = {"photos", "photo", "pictures", "picture", "pics", "of", "in", "from", "at", "on", "the", "my", "show", "me", "taken", "with", "and", "a", "an"}


def _places_known() -> dict[str, tuple[str, str]]:
    with _conn() as conn:
        rows = conn.execute("SELECT DISTINCT place, area, region, country FROM photo_places").fetchall()
    out: dict[str, tuple[str, str]] = {}
    for r in rows:
        for col in ("country", "region", "area", "place"):
            v = r[col]
            if v:
                out.setdefault(v.lower(), (col, v))
    return out


def parse(q: str) -> dict[str, Any]:
    """'dog on the beach in Cornwall summer 2023' → years [2023], months [6,7,8], place Cornwall, look for 'dog on the beach'."""
    text = " " + re.sub(r"\s+", " ", q.strip()) + " "
    years = [int(y) for y in re.findall(r"\b(19[5-9]\d|20[0-4]\d)\b", text)]
    text = re.sub(r"\b(19[5-9]\d|20[0-4]\d)s?\b", " ", text)
    months: list[int] = []
    for w in re.findall(r"[a-zA-Z]+", text):
        lw = w.lower()
        if lw in _SEASONS:
            months += _SEASONS[lw]
            text = re.sub(rf"\b{w}\b", " ", text)
        elif lw in _MONTHS and (len(lw) > 3 or lw in ("jan", "feb", "aug", "sep", "oct", "nov", "dec")):
            months.append(_MONTHS[lw])
            text = re.sub(rf"\b{w}\b", " ", text)
    place = None
    known = _places_known()
    words = text.split()
    for n in range(min(4, len(words)), 0, -1):          # the longest run of words that names a place
        for i in range(len(words) - n + 1):
            cand = " ".join(words[i:i + n]).strip(",.").lower()
            if cand in known and cand not in _FILLER:
                place = known[cand]
                words = words[:i] + words[i + n:]
                break
        if place:
            break
    rest = " ".join(words)
    rest = re.sub(r"^(?:(?:photos?|pictures?|pics|show me|of|from|taken|in|at|my)\s+)+", "", rest.strip(), flags=re.I)
    rest = re.sub(r"\s+(?:in|from|at|on|taken|during)$", "", rest, flags=re.I).strip(" ,.")
    return {"text": rest, "years": sorted(set(years)), "months": sorted(set(months)), "place": place}


class SearchOut(BaseModel):
    photos: list[dict]
    total: int
    understood: dict
    how: str
    model: bool


def run_search(q: str = "", like: int | None = None, loose: bool = False, limit: int = 600, album: str | None = None) -> dict:
    import numpy as np
    p = parse(q) if q else {"text": "", "years": [], "months": [], "place": None}
    rules = photos.ShowRules(years=p["years"], months=p["months"])
    extra, args = [], []
    if p["place"]:
        col, val = p["place"]
        extra.append(f"EXISTS (SELECT 1 FROM photo_places g WHERE g.photo_id = p.id AND g.{col} = ?)")
        args.append(val)
    w, a = photos._where(rules, extra)
    a = a + args          # the place condition comes last in w
    with _conn() as conn:
        allowed = [r[0] for r in conn.execute(f"SELECT p.id FROM photo_items p WHERE {w} ORDER BY p.taken_at DESC", a)]
    allowed_set = set(allowed)
    ok = _clip_ok()
    scored: list[tuple[int, float]] = []
    how = ""
    if like is not None:
        if not ok:
            raise HTTPException(status_code=409, detail="Smart search isn't set up yet.")
        ids, mat, pos = _index()
        if like not in pos:
            raise HTTPException(status_code=404, detail="This photo hasn't been looked at yet. Try again in a little while.")
        s = mat @ mat[pos[like]]
        floor = LIKE_MIN - (0.06 if loose else 0)
        sel = np.nonzero(s >= floor)[0]
        sel = sel[np.argsort(-s[sel])]
        scored = [(int(ids[k]), float(s[k])) for k in sel if int(ids[k]) in allowed_set]
        how = "Photos that look like this one"
    elif p["text"]:
        t = p["text"]
        # words found in folder names, file names and tags come first: "Cornwall 2023", "Granny"
        with _conn() as conn:
            like_t = f"%{t}%"
            text_hits = [r[0] for r in conn.execute(
                f"SELECT p.id FROM photo_items p WHERE {w} AND (p.folder LIKE ? OR p.tags LIKE ? OR p.rel_path LIKE ?) "
                f"ORDER BY p.taken_at DESC", (*a, like_t, like_t, like_t))] if len(t) >= 3 else []
        seen = set(text_hits)
        scored = [(i, 1.0) for i in text_hits]
        if ok:
            ids, mat, _ = _index()
            if len(ids):
                clip = Clip.get()
                qv = clip.texts([f"a photo of {t}", t])
                s = mat @ qv
                mask = np.fromiter((int(i) in allowed_set for i in ids), dtype=bool, count=len(ids))
                if mask.any():
                    top = float(s[mask].max())
                    span = SEARCH_SPAN * (1.6 if loose else 1)
                    floor = max(SEARCH_FLOOR - (0.02 if loose else 0), top - span)
                    sel = np.nonzero(mask & (s >= floor))[0]
                    sel = sel[np.argsort(-s[sel])]
                    scored += [(int(ids[k]), float(s[k])) for k in sel if int(ids[k]) not in seen]
        how = f"Pictures of “{t}”" if ok else f"Folders, file names and tags with “{t}”"
    else:
        scored = [(i, 0.0) for i in allowed]
        how = "Photos"
    if album:
        with _conn() as conn:
            out = {r[0] for r in conn.execute("SELECT photo_id FROM photo_smart_out WHERE album = ?", (album,))}
        scored = [x for x in scored if x[0] not in out]
    bits = []
    if p["place"]:
        bits.append("in " + p["place"][1])
    if p["months"]:
        bits.append(", ".join(datetime(2000, m, 1).strftime("%B") for m in p["months"]))
    if p["years"]:
        bits.append(", ".join(map(str, p["years"])))
    if bits:
        how += " · " + " · ".join(bits)
    total = len(scored)
    rows = _rows([i for i, _ in scored[:limit]])
    sc = dict(scored)
    for r in rows:
        r["match"] = round(sc.get(r["id"], 0.0), 3)
    return {"photos": rows, "total": total, "understood": p, "how": how, "model": ok}


# ---------------------------------------------------------------- near-duplicates

def duplicate_groups() -> list[list[int]]:
    import numpy as np
    w, a = _allowed_sql(include_hidden=False)
    with _conn() as conn:
        rows = conn.execute(f"""SELECT p.id, p.taken_at, p.width, p.height, s.dhash, s.vec FROM photo_items p JOIN photo_smart s ON s.photo_id = p.id
                                WHERE {w} AND s.dhash IS NOT NULL AND COALESCE(p.kind, 'photo') = 'photo' ORDER BY p.taken_at""", a).fetchall()
    n = len(rows)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def join(x: int, y: int) -> None:
        parent[find(x)] = find(y)

    ts = [datetime.strptime(r["taken_at"], "%Y-%m-%d %H:%M:%S").timestamp() if r["taken_at"] else 0 for r in rows]
    vecs = [np.frombuffer(r["vec"], dtype=np.float16).astype(np.float32) if r["vec"] else None for r in rows]
    for i in range(n):
        j = i + 1
        while j < n and ts[j] - ts[i] <= BURST_SECONDS:
            close = _bits(rows[i]["dhash"], rows[j]["dhash"]) <= BURST_BITS
            if not close and vecs[i] is not None and vecs[j] is not None:
                close = float(vecs[i] @ vecs[j]) >= BURST_COS
            if close:
                join(i, j)
            j += 1
    by_hash: dict[tuple, int] = {}      # copies of the same picture taken at any time (saved twice, sent back by WhatsApp…)
    for i, r in enumerate(rows):
        k = (r["dhash"],)
        if k in by_hash and vecs[i] is not None and vecs[by_hash[k]] is not None and float(vecs[i] @ vecs[by_hash[k]]) >= 0.97:
            join(i, by_hash[k])
        else:
            by_hash.setdefault(k, i)
    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(rows[i]["id"])
    return [g for g in groups.values() if len(g) > 1]


def _best(rows: list[dict], sharp: dict[int, float]) -> int:
    return max(rows, key=lambda r: (r.get("favourite") or 0, round(math.log1p(sharp.get(r["id"], 0)), 1),
                                    (r.get("width") or 0) * (r.get("height") or 0), r.get("size") or 0))["id"]


# ---------------------------------------------------------------- API

@router.get("/status")
def status():
    ensure_schema()
    w, a = _allowed_sql()
    with _conn() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM photo_items p WHERE {w}", a).fetchone()[0]
        done = conn.execute(f"SELECT COUNT(*) FROM photo_items p JOIN photo_smart s ON s.photo_id = p.id WHERE {w} AND s.model = ? AND s.mtime IS p.mtime",
                            (*a, MODEL_ID)).fetchone()[0]
        failed = conn.execute("SELECT COUNT(*) FROM photo_smart WHERE error IS NOT NULL").fetchone()[0]
        placed = conn.execute("SELECT COUNT(*) FROM photo_places WHERE place IS NOT NULL").fetchone()[0]
    miss = missing_packages()
    return {"packages_missing": miss, "pip": (f'"{sys.executable}" -m pip install ' + " ".join(miss)) if miss else None,
            "model_ready": model_ready(), "places_ready": geo_ready(), "ready": _clip_ok(),
            "photos": total, "looked_at": done, "failed": failed, "with_place": placed,
            "running": STATE["running"], "paused": STATE["paused"], "waiting": STATE["waiting"],
            "download": STATE["download"], "downloading": _dl_lock.locked(), "error": STATE["error"],
            "folder": str(DATA)}


@router.post("/setup")
def setup():
    """Download the picture model and the place list once (about 420 MB), then everything works offline."""
    ensure_schema()
    if _dl_lock.locked():
        return {"ok": True, "already": True}
    threading.Thread(target=download_all, name="medialab-photo-smart-download", daemon=True).start()
    return {"ok": True}


class PauseBody(BaseModel):
    paused: bool


@router.post("/pause")
def pause(body: PauseBody):
    STATE["paused"] = body.paused
    _set("paused", "1" if body.paused else "0")
    if not body.paused:
        _wake.set()
    return {"paused": body.paused}


@router.get("/search")
def search(q: str = Query("", max_length=200), like: int | None = None, loose: bool = False, limit: int = Query(600, le=5000)):
    return run_search(q, like, loose, limit)


@router.get("/about/{photo_id}")
def about(photo_id: int):
    """What the viewer shows next to a photo: where it was taken and which albums it's in."""
    with _conn() as conn:
        g = conn.execute("SELECT place, area, region, country, km FROM photo_places WHERE photo_id = ?", (photo_id,)).fetchone()
        s = conn.execute("SELECT model, error FROM photo_smart WHERE photo_id = ?", (photo_id,)).fetchone()
        out = {r[0] for r in conn.execute("SELECT album FROM photo_smart_out WHERE photo_id = ?", (photo_id,))}
    albums = []
    if _clip_ok() and s and s["model"] == MODEL_ID:
        for key, name, _ in ALBUMS:
            ids, _sc = _labels().get(key, ([], []))
            if key not in out and photo_id in set(map(int, ids)):
                albums.append({"key": key, "name": name})
    place = None
    if g and g["place"]:
        bits = [g["place"]] + [x for x in (g["area"], g["region"], g["country"]) if x and x != g["place"]]
        place = {"name": ", ".join(dict.fromkeys(bits)), "place": g["place"], "country": g["country"],
                 "near": (g["km"] or 0) > 8}
    return {"place": place, "albums": albums, "looked_at": bool(s and s["model"] == MODEL_ID)}


@router.get("/albums")
def albums():
    """The Albums page: things (filled by themselves), places, and searches you saved."""
    ensure_schema()
    things = []
    if _clip_ok():
        labs = _labels()
        with _conn() as conn:
            outs: dict[str, set] = {}
            for r in conn.execute("SELECT album, photo_id FROM photo_smart_out"):
                outs.setdefault(r[0], set()).add(r[1])
        for key, name, _ in ALBUMS:
            ids = [int(i) for i in labs.get(key, ([], []))[0] if int(i) not in outs.get(key, set())]
            rows = _rows(ids[:40])
            if len(ids) >= 3 and rows:
                things.append({"key": key, "name": name, "count": len(ids), "cover": rows[0]["thumb_url"],
                               "covers": [r["thumb_url"] for r in rows[:4]]})
    w, a = _allowed_sql(include_hidden=False)
    with _conn() as conn:
        places = [dict(r) for r in conn.execute(
            f"""SELECT g.country, g.place, COUNT(*) n, MAX(p.id) cover_id, MIN(p.taken_at) first, MAX(p.taken_at) last
                FROM photo_items p JOIN photo_places g ON g.photo_id = p.id WHERE {w} AND g.place IS NOT NULL
                GROUP BY g.country, g.place ORDER BY n DESC""", a)]
        saved = [dict(r) for r in conn.execute("SELECT id, name, query FROM photo_smart_albums ORDER BY name")]
    countries: dict[str, dict] = {}
    for p in places:
        c = countries.setdefault(p["country"] or "Somewhere", {"country": p["country"] or "Somewhere", "count": 0, "places": []})
        c["count"] += p["n"]
        c["places"].append({"place": p["place"], "count": p["n"], "cover": f"/api/photos/thumb/{p['cover_id']}",
                            "first": p["first"], "last": p["last"]})
    for s in saved:
        try:
            r = run_search(s["query"], limit=4, album=f"saved:{s['id']}")
            s["count"], s["covers"] = r["total"], [x["thumb_url"] for x in r["photos"]]
        except Exception:
            s["count"], s["covers"] = 0, []
    return {"things": things, "places": sorted(countries.values(), key=lambda c: -c["count"]), "saved": saved, "ready": _clip_ok()}


@router.get("/albums/{key}")
def album(key: str, limit: int = Query(3000, le=20000)):
    if key.startswith("saved:"):
        with _conn() as conn:
            r = conn.execute("SELECT * FROM photo_smart_albums WHERE id = ?", (int(key[6:]),)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Album not found.")
        res = run_search(r["query"], limit=limit, album=key)
        return {"key": key, "name": r["name"], "query": r["query"], "photos": res["photos"], "total": res["total"], "how": res["how"]}
    if key.startswith("place:"):
        _, country, place = (key.split(":", 2) + ["", ""])[:3]
        w, a = _allowed_sql(include_hidden=False)
        cond, args = ["g.country IS ?"], [country or None]
        if place:
            cond.append("g.place = ?"); args.append(place)
        with _conn() as conn:
            ids = [r[0] for r in conn.execute(f"SELECT p.id FROM photo_items p JOIN photo_places g ON g.photo_id = p.id "
                                              f"WHERE {w} AND {' AND '.join(cond)} ORDER BY p.taken_at DESC", (*a, *args))]
        return {"key": key, "name": place or country or "Somewhere", "photos": _rows(ids[:limit]), "total": len(ids)}
    meta = next((x for x in ALBUMS if x[0] == key), None)
    if not meta:
        raise HTTPException(status_code=404, detail="Album not found.")
    if not _clip_ok():
        raise HTTPException(status_code=409, detail="Smart search isn't set up yet.")
    with _conn() as conn:
        out = {r[0] for r in conn.execute("SELECT photo_id FROM photo_smart_out WHERE album = ?", (key,))}
    ids = [int(i) for i in _labels().get(key, ([], []))[0] if int(i) not in out]
    return {"key": key, "name": meta[1], "photos": _rows(ids[:limit]), "total": len(ids)}


class SavedBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    query: str = Field(min_length=1, max_length=200)


@router.post("/albums", status_code=201)
def save_album(body: SavedBody):
    ensure_schema()
    with _conn() as conn:
        cur = conn.execute("INSERT INTO photo_smart_albums(name, query, created_at) VALUES(?, ?, ?)", (body.name.strip(), body.query.strip(), _now()))
    return {"id": cur.lastrowid, "key": f"saved:{cur.lastrowid}"}


@router.delete("/albums/saved:{album_id}")
def delete_album(album_id: int):
    with _conn() as conn:
        conn.execute("DELETE FROM photo_smart_albums WHERE id = ?", (album_id,))
        conn.execute("DELETE FROM photo_smart_out WHERE album = ?", (f"saved:{album_id}",))
    return {"ok": True}


class OutBody(BaseModel):
    album: str = Field(min_length=1, max_length=120)
    ids: list[int]
    out: bool = True


@router.post("/albums/out")
def not_in_album(body: OutBody):
    """“Not in this album” (or put back): remembered, and wins over the guess."""
    with _conn() as conn:
        if body.out:
            conn.executemany("INSERT OR IGNORE INTO photo_smart_out(album, photo_id) VALUES(?, ?)", [(body.album, i) for i in body.ids])
        else:
            conn.executemany("DELETE FROM photo_smart_out WHERE album = ? AND photo_id = ?", [(body.album, i) for i in body.ids])
    return {"ok": True}


@router.get("/duplicates")
def duplicates(limit: int = Query(300, le=3000)):
    """Bursts and copies, best one first in each group (favourite, then sharpest, then biggest)."""
    if not _clip_ok():
        raise HTTPException(status_code=409, detail="Smart search isn't set up yet.")
    groups = duplicate_groups()
    with _conn() as conn:
        sharp = {r[0]: r[1] or 0 for r in conn.execute("SELECT photo_id, sharp FROM photo_smart WHERE sharp IS NOT NULL")}
    out = []
    for g in sorted(groups, key=lambda g: -max(g))[:limit]:
        rows = _rows(g)
        if len(rows) < 2:
            continue
        best = _best(rows, sharp)
        rows.sort(key=lambda r: (r["id"] != best, r["taken_at"]))
        out.append({"best": best, "photos": rows})
    return {"groups": out, "total": len(groups), "extra": sum(len(g["photos"]) - 1 for g in out)}
