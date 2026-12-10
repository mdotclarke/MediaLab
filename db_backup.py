"""
A daily copy of app.db, MediaLab's database.

Everything you've curated lives in app.db: watch progress, your edits, album fixes, photo favourites and tags,
slideshows, playlists and the Undo log for Tidy-up. Once a day MediaLab copies it to
backups\\app-YYYY-MM-DD.db next to medialab.py and keeps the newest 7 (MEDIALAB_BACKUP_KEEP changes that,
MEDIALAB_BACKUP_DIR changes the folder). The copy is made with SQLite's own backup, a little at a time, so
MediaLab keeps working while it runs.

To go back to a copy: quit MediaLab (tray icon -> Quit), rename app.db out of the way, copy the backup in as
app.db, and start MediaLab again.

/api/backup shows the copies; POST /api/backup makes one now.

"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException

import core

log = logging.getLogger("medialab.backup")
router = APIRouter(prefix="/api/backup", tags=["backup"])

BACKUP_DIR = Path(os.getenv("MEDIALAB_BACKUP_DIR") or (core.BASE_DIR / "backups"))
KEEP = max(1, int(os.getenv("MEDIALAB_BACKUP_KEEP") or "7"))
EVERY_HOURS = 24
_lock = threading.Lock()
STATE: dict = {"running": False, "last_error": None}


def backups() -> list[Path]:
    if not BACKUP_DIR.is_dir():
        return []
    return sorted(BACKUP_DIR.glob("app-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)


def make_backup() -> Path:
    """Copy app.db to backups/app-<date>.db (today's copy is replaced) and keep the newest KEEP."""
    if not _lock.acquire(blocking=False):
        raise RuntimeError("A backup is already being made.")
    STATE.update(running=True, last_error=None)
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        dest = BACKUP_DIR / f"app-{datetime.now():%Y-%m-%d}.db"
        part = dest.with_suffix(".db.partial")
        part.unlink(missing_ok=True)
        src = sqlite3.connect(core.DB_PATH, timeout=30)
        out = sqlite3.connect(part)
        try:
            src.backup(out, pages=2048, sleep=0.02)   # small steps: other writers get the database in between
        finally:
            out.close()
            src.close()
        check = sqlite3.connect(part)
        try:
            ok = check.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            check.close()
        if ok != "ok":
            part.unlink(missing_ok=True)
            raise RuntimeError(f"The copy didn't pass SQLite's check: {ok}")
        os.replace(part, dest)
        for old in backups()[KEEP:]:
            try:
                old.unlink()
            except OSError:
                pass
        log.info("Backed up app.db to %s", dest)
        return dest
    except Exception as exc:
        STATE["last_error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        STATE["running"] = False
        _lock.release()


def _due() -> bool:
    have = backups()
    return not have or time.time() - have[0].stat().st_mtime > EVERY_HOURS * 3600


def _loop() -> None:
    time.sleep(120)   # let start-up work settle first
    while not core.STOP.is_set():
        try:
            if _due():
                make_backup()
        except Exception:
            log.exception("Daily backup of app.db failed")
        core.STOP.wait(3600)


def start_background() -> None:
    threading.Thread(target=_loop, name="medialab-backup", daemon=True).start()


def _describe() -> dict:
    items = [{"name": p.name, "path": str(p), "size": p.stat().st_size,
              "made_at": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")} for p in backups()]
    return {"folder": str(BACKUP_DIR), "keep": KEEP, "backups": items, "running": STATE["running"],
            "last_error": STATE["last_error"]}


@router.get("")
def get_backups():
    return _describe()


@router.post("")
def backup_now():
    try:
        make_backup()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"The backup failed: {exc}")
    return _describe()
