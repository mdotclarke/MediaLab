"""
Keeps live video conversions in check.

Every seek in a converted video starts a fresh ffmpeg. Before, the old one could keep running, and one whose
viewer left before the first picture was only cleaned up after six hours. Now:

  - one live conversion per device: a new one (a seek, the next episode) stops that device's last one
  - at most MEDIALAB_MAX_CONVERSIONS at once (default 3); past that the oldest is stopped
  - a conversion nobody has started reading within 60 seconds is stopped

It also picks the encoder for a full conversion: the graphics chip's (Intel QSV, AMD AMF, NVIDIA NVENC) once
Photos has proven it works on this computer, otherwise the CPU.

Used by playback.py and photos.py.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from typing import Any, Iterator

log = logging.getLogger("medialab.transcode")

MAX_RUNNING = max(1, int(os.getenv("MEDIALAB_MAX_CONVERSIONS") or "3"))
UNREAD_LIMIT = 60.0

_lock = threading.Lock()
_running: list[dict[str, Any]] = []   # {"proc", "client", "started", "read_at"}


def _kill(job: dict[str, Any]) -> None:
    try:
        if job["proc"].poll() is None:
            job["proc"].kill()
    except Exception:
        pass


def _tidy_locked() -> None:
    now = time.time()
    keep = []
    for job in _running:
        if job["proc"].poll() is not None:
            continue
        if job["read_at"] is None and now - job["started"] > UNREAD_LIMIT:
            _kill(job)
            continue
        keep.append(job)
    _running[:] = keep


def start(cmd: list[str], client: str | None) -> dict[str, Any]:
    """Start ffmpeg for one viewer, stopping that viewer's previous conversion and the oldest if too many run."""
    with _lock:
        _tidy_locked()
        for job in [j for j in _running if client and j["client"] == client]:
            _kill(job)
            _running.remove(job)
        while len(_running) >= MAX_RUNNING:
            oldest = min(_running, key=lambda j: j["started"])
            log.info("Too many conversions at once; stopping the oldest")
            _kill(oldest)
            _running.remove(oldest)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        job = {"proc": proc, "client": client, "started": time.time(), "read_at": None}
        _running.append(job)
    return job


def stream(job: dict[str, Any], chunk_size: int, on_chunk=None) -> Iterator[bytes]:
    proc = job["proc"]
    try:
        while True:
            chunk = proc.stdout.read(chunk_size)
            if not chunk:
                break
            job["read_at"] = time.time()
            if on_chunk:
                on_chunk()
            yield chunk
    finally:
        _kill(job)
        with _lock:
            if job in _running:
                _running.remove(job)


def running() -> int:
    with _lock:
        _tidy_locked()
        return len(_running)


def _watchdog() -> None:
    while True:
        time.sleep(15)
        try:
            with _lock:
                _tidy_locked()
        except Exception:
            log.exception("Conversion watchdog failed")


threading.Thread(target=_watchdog, name="medialab-conversions", daemon=True).start()


def full_quality_encoder() -> list[str]:
    """Video options for converting at the original size: the graphics chip when it's proven, else x264."""
    try:
        import photos
        proven = (photos.SMOOTH.get("encoder") or "")
    except Exception:
        proven = ""
    if "QSV" in proven:
        return ["-vf", "format=nv12", "-c:v", "h264_qsv", "-preset", "faster", "-global_quality", "20", "-look_ahead", "0"]
    if "NVENC" in proven:
        return ["-vf", "format=yuv420p", "-c:v", "h264_nvenc", "-preset", "p4", "-cq", "19"]
    if "AMF" in proven:
        return ["-vf", "format=yuv420p", "-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", "18", "-qp_p", "20"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p"]
