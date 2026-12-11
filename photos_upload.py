"""Photos: sending photos and videos from a phone, and "Is it backed up?".

Split out of photos.py. Its routes join photos.router, so the addresses stay /api/photos/upload/...
and /api/photos/upload/check. photos.py imports this module at its end.
"""
from __future__ import annotations
import json
import asyncio
import os
import re
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from fastapi import APIRouter, HTTPException, Query, Request
from starlette.requests import ClientDisconnect
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
import media_hub

from photos import (  # noqa: E402  (photos imports this module at its end, after these exist)
    DISK_JOB,
    PHOTO_EXTS,
    _chosen_cache,
    _conn,
    _lock,
    _norm,
    _now,
    _parse_exif_date,
    date_from_name,
    ensure_schema,
    log,
    purge_library_phone_videos,
    read_meta,
    scan_all,
)

router = APIRouter()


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
            digest = _file_sha256(src) if size < 2 * 1024 ** 3 else None
            stem, ext, n = dest.stem, dest.suffix, 2
            same = False
            while dest.exists():
                if digest and dest.stat().st_size == size and _file_sha256(dest) == digest:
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


# ---------------------------------------------------------------- photos synced from the phone (Syncthing)
# A sync app on the phone copies the camera roll into a folder next to the phone uploads, by default
# "<drive>\Phone photos and videos backup\Pixel Camera" (the setting photo_sync_folder overrides it).
# MediaLab looks at that folder every few minutes and, once new files have stopped arriving, catalogues them,
# so they appear in Photos and count as backed up. Nothing in it is ever moved or deleted by MediaLab.
SYNC: dict[str, Any] = {"sig": None, "since": 0.0, "done": None, "files": 0, "newest": None, "checked": None}
SYNC_QUIET = 120          # seconds with no new files before cataloguing (a sync arrives as a burst)


def synced_folder() -> Path | None:
    import music_hub
    v = music_hub.setting("photo_sync_folder", "").strip()
    if v:
        return Path(v)
    cfg, _ = _target_cfg()
    t = _target_dir(cfg)
    return (t.parent / "Pixel Camera") if t else None


def _sync_signature(folder: Path) -> tuple[int, float] | None:
    """(number of files, newest change) in the folder and the folders directly inside it. None if it isn't there."""
    if not folder.is_dir():
        return None
    n, newest = 0, 0.0
    dirs = [folder] + [Path(e.path) for e in os.scandir(folder) if e.is_dir() and not e.name.startswith(".")]
    for d in dirs:
        for e in os.scandir(d):
            if e.is_file() and not e.name.startswith((".", "~")) and not e.name.endswith(".tmp"):
                n += 1
                newest = max(newest, e.stat().st_mtime)
    return n, newest


def check_synced(now: float | None = None) -> bool:
    """Catalogue the synced folder when its files changed and have been quiet for a while. True if it did."""
    now = now or time.time()
    f = synced_folder()
    if not f:
        return False
    try:
        sig = _sync_signature(f)
    except OSError:
        return False
    SYNC["checked"] = _now()
    if sig is None:
        return False
    SYNC.update(files=sig[0], newest=datetime.fromtimestamp(sig[1]).isoformat(timespec="seconds") if sig[1] else None)
    if SYNC["sig"] is None:            # first look after starting: the start-up scan covers what's already there
        SYNC.update(sig=sig, since=now, done=sig)
    if sig != SYNC["sig"]:
        SYNC.update(sig=sig, since=now)
        return False
    if SYNC["done"] == sig or now - SYNC["since"] < SYNC_QUIET:
        return False
    SYNC["done"] = sig
    if _root_for(f) is None:           # E:\ is normally a library drive already; otherwise add the folder to Photos
        with _conn() as conn:
            conn.execute("INSERT OR IGNORE INTO photo_sources(label, path, added_at) VALUES(?, ?, ?)",
                         ("Synced from the phone", str(f), _now()))
    log.info("Synced phone photos changed in %s (%s files): adding them to Photos", f, sig[0])
    _catalogue_soon(True)
    return True


def _move_loop() -> None:
    n = 0
    while True:
        time.sleep(60)
        n += 1
        try:
            if _waiting_files():
                move_waiting()
        except Exception:
            log.exception("Phone upload mover")
        if n % 3 == 0:   # every 3 minutes: gentle on a drive that would rather sleep
            try:
                check_synced()
            except Exception:
                log.exception("Synced phone photos")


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
            "waiting": len(_waiting_files()), "move": MOVE, "uploaded": n, "in_library": bool(_lib_ids_for(f)),
            "synced": _synced_info()}


def _synced_info() -> dict | None:
    f = synced_folder()
    if not f or not f.is_dir():
        return None
    if SYNC["checked"] is None:
        try:
            sig = _sync_signature(f)
            if sig:
                SYNC.update(files=sig[0], newest=datetime.fromtimestamp(sig[1]).isoformat(timespec="seconds") if sig[1] else None)
        except OSError:
            pass
    return {"folder": str(f), "files": SYNC["files"], "newest": SYNC["newest"]}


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
    who = request.client.host if request.client else "?"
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
            log.info("Phone upload from %s: %s is already here (%s)", who, name, result["path"])
            return result
        dest, taken = Path(result["path"]), result["taken_at"]
        log.info("Phone upload from %s: saved %s (%.1f MB) to %s", who, name, size / 1e6, dest)
    except HTTPException as e:
        log.warning("Phone upload from %s: %s refused: %s", who, name, e.detail)
        raise
    except ClientDisconnect:
        log.warning("Phone upload from %s: %s stopped part-way (%.1f MB arrived); the phone will try again", who, name, size / 1e6)
        raise HTTPException(status_code=400, detail="The phone stopped sending part-way.")
    except OSError as e:
        log.exception("Phone upload from %s: %s couldn't be saved", who, name)
        raise HTTPException(status_code=507 if getattr(e, "errno", None) == 28 else 500,
                            detail=f"Couldn't save {name} on the computer: {e.strerror or e}")
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    _ensure_upload_root(base)
    _catalogue_soon(ext in VIDEO_UP)
    if base != HOLD and HOLD.is_dir():
        threading.Thread(target=move_waiting, name="medialab-photos-move", daemon=True).start()
    return {"status": "saved", "path": str(dest), "taken_at": taken, "size": size}


# ---------------------------------------------------------------- "Is it backed up?" for the phone
# The phone can't hand a web page its whole camera roll, so it sends what it can read about the files it was
# given: name, size, date, and a quick fingerprint (sha256 of the first and of the last 64 KB). Those are
# looked up among the files MediaLab already has: phone uploads and every photo and video in Photos, on any
# drive. A file is "backed up" only when a file here has the same size and the same fingerprint, read from
# the drive now. Nothing on the phone is ever deleted; the page only says which ones are safe to remove.

QFP_PART = 64 * 1024
CHECK_MAX = 1000          # files per request; the phone sends a big camera roll in batches


def quick_fingerprint(path: Path) -> tuple[str, str]:
    """(head, tail): sha256 of the first and last 64 KB. Files of 128 KB or less: the whole file for both."""
    import hashlib
    size = path.stat().st_size
    with open(path, "rb") as fh:
        if size <= 2 * QFP_PART:
            d = hashlib.sha256(fh.read()).hexdigest()
            return d, d
        head = hashlib.sha256(fh.read(QFP_PART)).hexdigest()
        fh.seek(size - QFP_PART)
        tail = hashlib.sha256(fh.read(QFP_PART)).hexdigest()
    return head, tail


def _qfp_for(conn, path: Path, st: os.stat_result) -> tuple[str, str]:
    key = str(path)
    r = conn.execute("SELECT size, mtime, head, tail FROM photo_qfp WHERE path = ?", (key,)).fetchone()
    if r and r["size"] == st.st_size and abs(r["mtime"] - st.st_mtime) < 1:
        return r["head"], r["tail"]
    head, tail = quick_fingerprint(path)
    conn.execute("INSERT OR REPLACE INTO photo_qfp(path, size, mtime, head, tail) VALUES(?, ?, ?, ?, ?)",
                 (key, st.st_size, st.st_mtime, head, tail))
    return head, tail


def _drive_missing(path: Path) -> bool:
    """True if the drive (or share) this path is on isn't there: an unplugged external drive."""
    anchor = Path(path.anchor) if path.anchor else None
    return bool(anchor) and not anchor.exists()


class PhoneFile(BaseModel):
    name: str = Field(min_length=1, max_length=400)
    size: int = Field(ge=0)
    modified: float | None = None
    head: str | None = Field(default=None, max_length=64)
    tail: str | None = Field(default=None, max_length=64)


class BackupCheck(BaseModel):
    files: list[PhoneFile]


def _judge_phone_file(conn, f: PhoneFile, cands: list[dict]) -> dict:
    name = _safe_name(f.name).lower()
    head, tail = (f.head or "").lower(), (f.tail or "").lower()
    seen, ordered = set(), []
    for c in sorted(cands, key=lambda c: (os.path.basename(c["path"]).lower() != name, c["how"] != "upload")):
        k = _norm(c["path"])
        if k not in seen:
            seen.add(k); ordered.append(c)
    unplugged = None
    for c in ordered[:8]:
        p = Path(c["path"])
        same_name = p.name.lower() == name
        try:
            st = p.stat()
        except OSError:
            if same_name and unplugged is None and (c.get("online") == 0 or _drive_missing(p)):
                unplugged = c
            continue
        if st.st_size != f.size:
            continue
        if not head:
            if same_name:   # the phone couldn't read the file: same name and size is likely, not certain
                return {"status": "likely", "path": str(p), "why": "Same name and size"}
            continue
        try:
            h, t = _qfp_for(conn, p, st)
        except OSError:
            continue
        if h == head and t == tail:
            return {"status": "backed_up", "path": str(p), "why": "Same contents"}
        if same_name and t == tail and f.size > 2 * QFP_PART:
            # Same name, size and end; only the start differs. That's the photo details at the start of the file,
            # which Android's photo picker can blank out (the location) when it hands a photo to a web page.
            return {"status": "backed_up", "path": str(p), "why": "Same photo; the phone hid some details when it was picked"}
    if unplugged:
        return {"status": "unplugged", "path": unplugged["path"], "why": "On a drive that isn't plugged in"}
    return {"status": "missing"}


PHONE_NAME = re.compile(r"^(PXL|IMG|VID|MVIMG)_\d{8}_\d{6}", re.I)


@router.get("/upload/latest")
def latest_phone_photo():
    """The newest phone photo or video MediaLab has, so the phone only needs to check what was taken after it."""
    ensure_schema()
    best: tuple[str, str] | None = None
    with _conn() as conn:
        for r in conn.execute("SELECT taken_at, rel_path FROM photo_items WHERE missing = 0 AND taken_at IS NOT NULL "
                              "AND (model LIKE '%Pixel%' OR rel_path LIKE '%PXL%') ORDER BY taken_at DESC LIMIT 1"):
            best = (r["taken_at"], PurePosixPath(r["rel_path"].replace("\\", "/")).name)
        for u in conn.execute("SELECT path FROM photo_uploads ORDER BY uploaded_at DESC LIMIT 500"):
            name = Path(u["path"]).name
            t = date_from_name(name) if PHONE_NAME.match(name) else None
            if t and (best is None or t > best[0]):
                best = (t, name)
    return {"taken_at": best[0] if best else None, "name": best[1] if best else None}


@router.post("/upload/check")
def check_backed_up(body: BackupCheck):
    """Which of these phone files does MediaLab already have? Changes nothing, apart from remembering fingerprints."""
    if len(body.files) > CHECK_MAX:
        raise HTTPException(status_code=400, detail=f"Send at most {CHECK_MAX} files at a time.")
    ensure_schema()
    sizes = sorted({f.size for f in body.files if f.size > 0})
    by_size: dict[int, list[dict]] = {}
    with _conn() as conn:
        for i in range(0, len(sizes), 400):
            chunk = sizes[i:i + 400]
            q = ",".join("?" * len(chunk))
            for r in conn.execute(f"SELECT path, size FROM photo_uploads WHERE size IN ({q})", chunk):
                by_size.setdefault(r["size"], []).append({"path": r["path"], "how": "upload", "online": None})
            for r in conn.execute(f"SELECT p.rel_path, p.size, s.path root, s.online FROM photo_items p "
                                  f"JOIN photo_roots s ON s.id = p.source_id WHERE p.size IN ({q})", chunk):
                by_size.setdefault(r["size"], []).append({"path": str(Path(r["root"]) / r["rel_path"]), "how": "library",
                                                          "online": r["online"]})
        out = []
        for f in body.files:
            res = _judge_phone_file(conn, f, by_size.get(f.size, [])) if f.size > 0 else {"status": "missing"}
            out.append({"name": f.name, "size": f.size, **res})
    counts: dict[str, int] = {}
    for r in out:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"files": out, "counts": counts, "checked_at": _now()}
