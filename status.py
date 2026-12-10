"""
What MediaLab is doing right now, in one place: Settings -> Status.

/api/medialab/status   background jobs, conversions, free space on each drive, the last backup, recent problems
/api/medialab/log      the last lines of medialab.log (?problems=1 for warnings and errors only)

It also makes sure medialab.log is written however MediaLab was started (the tray already does this; the
start-medialab.bat window didn't), kept to 2 MB x 3 files.

"""

from __future__ import annotations

import logging
import shutil
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query

import core

router = APIRouter(prefix="/api/medialab", tags=["status"])
LOG_PATH = core.BASE_DIR / "medialab.log"


def ensure_log_file() -> None:
    root = logging.getLogger()
    for h in root.handlers:
        if isinstance(h, logging.FileHandler) and Path(getattr(h, "baseFilename", "")).name.lower() in ("medialab.log",):
            return
    try:
        h = RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    except OSError:
        return
    h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    h.setLevel(logging.INFO)
    root.addHandler(h)
    if root.level > logging.INFO or root.level == logging.NOTSET:
        root.setLevel(logging.INFO)


def _tail(problems: bool, n: int) -> list[str]:
    if not LOG_PATH.is_file():
        return []
    keep: deque[str] = deque(maxlen=n)
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if problems and "[WARNING]" not in line and "[ERROR]" not in line and "Traceback" not in line:
                    continue
                keep.append(line.rstrip("\n"))
    except OSError:
        return []
    return list(keep)


def _space(path: Path) -> dict[str, Any] | None:
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return None
    return {"free_gb": round(u.free / 1024 ** 3, 1), "total_gb": round(u.total / 1024 ** 3, 1),
            "low": u.free < 20 * 1024 ** 3 or u.free < u.total * 0.05}


def _job(name: str, state: dict | None, **extra) -> dict[str, Any]:
    st = dict(state or {})
    return {"name": name, "running": bool(st.get("running")), "current": st.get("current") or st.get("label") or "",
            "done": st.get("done") or st.get("seen"), "total": st.get("total"), "error": st.get("error"), **extra}


@router.get("/status")
def status():
    import media_hub
    import organiser
    import photos
    import transcode
    import db_backup
    jobs = [
        _job("Library scan", media_hub.SCAN),
        _job("Photos scan", getattr(photos, "SCAN", None)),
        _job("Tidy the files", organiser.STATE),
        _job("Smooth copies of phone videos", getattr(photos, "SMOOTH", None), encoder=(getattr(photos, "SMOOTH", {}) or {}).get("encoder")),
    ]
    try:
        import photo_smart
        st = getattr(photo_smart, "STATE", None) or getattr(photo_smart, "PROGRESS", None)
        if isinstance(st, dict):
            jobs.append(_job("Smart photo search", st))
    except Exception:
        pass
    drives = [{"label": "This computer (MediaLab)", "path": str(core.BASE_DIR), "online": True,
               "space": _space(core.BASE_DIR)}]
    with media_hub._conn() as conn:
        for s in conn.execute("SELECT label, path, online, item_count FROM media_sources ORDER BY label"):
            online = bool(s["online"]) and Path(s["path"]).is_dir()
            drives.append({"label": s["label"] or s["path"], "path": s["path"], "online": online, "items": s["item_count"],
                           "space": _space(Path(s["path"])) if online else None})
    b = db_backup.backups()
    return {
        "jobs": jobs,
        "conversions": transcode.running(),
        "max_conversions": transcode.MAX_RUNNING,
        "playing": media_hub.watching() if hasattr(media_hub, "watching") else None,
        "drives": drives,
        "backup": {"last": b[0].name if b else None, "count": len(b), "folder": str(db_backup.BACKUP_DIR),
                   "error": db_backup.STATE.get("last_error")},
        "log": str(LOG_PATH),
        "problems": _tail(True, 8),
    }


@router.get("/log")
def log_tail(problems: bool = False, lines: int = Query(200, ge=1, le=2000)):
    return {"path": str(LOG_PATH), "lines": _tail(problems, lines)}
