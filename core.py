"""MediaLab core: the FastAPI app, the database connection, and the few shared helpers every module uses.

Every feature module (media_hub, music_hub, photos, tv_hub, ...) imports this file as `core` and adds its
own router to `core.app`. medialab.py wires them together and starts the server.

Settings (environment variables):
  MEDIALAB_DB_PATH   the SQLite database (default: app.db next to this file)
  MEDIALAB_HOST      address to listen on (default 127.0.0.1; see network.py for home-network access)
  MEDIALAB_PORT      port (default 8000)
"""
from __future__ import annotations

import logging
import mimetypes
import os
import re
import socket
import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response, StreamingResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("medialab.core")

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("MEDIALAB_DB_PATH", BASE_DIR / "app.db"))
SERVER_BUILD = "public-1"
STOP = threading.Event()   # set on shutdown; background workers check it and finish quickly


class _ClosingConnection(sqlite3.Connection):
    """`with conn:` commits (or rolls back) and then closes, so no connection is ever left open."""

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


class _Database:
    def __init__(self, path: Path):
        self.db_path = path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False, factory=_ClosingConnection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn


# kept as `watcher` because the feature modules call core.watcher._connect()
watcher = _Database(DB_PATH)


def connect() -> sqlite3.Connection:
    return watcher._connect()


@asynccontextmanager
async def lifespan(_: FastAPI):
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    logger.info("MediaLab core %s, database %s", SERVER_BUILD, DB_PATH.name)
    try:
        yield
    finally:
        logger.info("Shutting down MediaLab...")
        STOP.set()


app = FastAPI(title="MediaLab", lifespan=lifespan)


@app.get("/api/version")
def api_version():
    return {"server_build": SERVER_BUILD}


@app.get("/api/health")
def health():
    return {"status": "ok"}


def _ranged_file_response(path: Path, range_header: str | None) -> Response:
    """Serve a file with HTTP range support, which is what lets a browser seek."""
    size = path.stat().st_size
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    start, end, status = 0, size - 1, 200
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600"}

    if range_header:
        m = re.match(r"bytes=(\d*)-(\d*)\s*$", range_header.strip())
        if m:
            first, last = m.group(1), m.group(2)
            if first:
                start = int(first)
                if last:
                    end = min(int(last), size - 1)
            elif last:
                start = max(0, size - int(last))
            if start > end or start >= size:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    length = end - start + 1
    headers["Content-Length"] = str(length)

    def chunks():
        with open(path, "rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                block = fh.read(min(256 * 1024, left))
                if not block:
                    break
                left -= len(block)
                yield block

    return StreamingResponse(chunks(), status_code=status, headers=headers, media_type=ctype)


def _media_or_404(external_id: int, column: str) -> Path:
    """Items linked to an external source have no local file in this edition."""
    raise HTTPException(status_code=404, detail="File not found.")


def _port_is_taken(host: str, port: int) -> bool:
    """A second copy left running keeps serving old code, so refuse to start a second one quietly."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.settimeout(1.0)
        return probe.connect_ex((host if host not in ("0.0.0.0", "::") else "127.0.0.1", port)) == 0
    finally:
        probe.close()
