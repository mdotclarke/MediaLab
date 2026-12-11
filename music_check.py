"""
MediaLab: check your albums one by one.

Library → Music → Check albums opens a pop-up that steps through the albums that are missing something:
no cover, no genres or no year. Albums that already have all three are not asked about. It shows the cover
it has now, other covers found online, and the album name, artist, year and genres, to confirm or correct.
What you've confirmed is remembered, so you can work through them a few at a time.

Order: albums with no cover first, then the rest that are missing details.

Adds /api/music/check/...
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import music_hub

router = APIRouter(prefix="/api/music/check", tags=["music"])

SCHEMA = """
CREATE TABLE IF NOT EXISTS music_checked (
  album_id INTEGER PRIMARY KEY,
  outcome TEXT NOT NULL,        -- ok | fixed | skipped
  checked_at TEXT NOT NULL
);
"""
_ready = False

ORDER = """CASE WHEN a.cover_file IS NULL THEN 0 ELSE 1 END, a.album_artist COLLATE NOCASE, a.album COLLATE NOCASE"""
# only albums missing something are asked about
NEEDS = "(a.cover_file IS NULL OR a.genres IS NULL OR a.genres = '[]' OR a.year IS NULL)"


def _conn():
    global _ready
    c = music_hub._conn()
    if not _ready:
        c.executescript(SCHEMA)
        _ready = True
    return c


def _counts(conn) -> dict[str, int]:
    total = conn.execute(f"SELECT COUNT(*) FROM music_albums a WHERE a.track_count > 0 AND {NEEDS}").fetchone()[0]
    by = {r[0]: r[1] for r in conn.execute(
        f"SELECT c.outcome, COUNT(*) FROM music_checked c JOIN music_albums a ON a.id = c.album_id WHERE a.track_count > 0 AND {NEEDS} GROUP BY c.outcome")}
    done = by.get("ok", 0) + by.get("fixed", 0)
    return {"total": total, "checked": done, "skipped": by.get("skipped", 0), "left": total - done}


@router.get("/next")
def next_album(skipped_too: bool = False, exclude: str = Query("", max_length=4000)):
    """The next album to look at, with how far through you are."""
    ex = [int(x) for x in exclude.split(",") if x.strip().isdigit()][:500]
    with _conn() as conn:
        cond = "c.album_id IS NULL" if not skipped_too else "(c.album_id IS NULL OR c.outcome = 'skipped')"
        q = f"""SELECT a.id FROM music_albums a LEFT JOIN music_checked c ON c.album_id = a.id
                WHERE a.track_count > 0 AND {NEEDS} AND {cond} {('AND a.id NOT IN (' + ','.join('?' * len(ex)) + ')') if ex else ''}
                ORDER BY {ORDER} LIMIT 1"""
        r = conn.execute(q, ex).fetchone()
        counts = _counts(conn)
    if not r:
        return {"album": None, "counts": counts}
    d = music_hub.album(r[0])
    a = d.get("album") or {}
    missing = [w for w, gone in (("cover", not a.get("cover_file")), ("genres", not a.get("genres")), ("year", not a.get("year"))) if gone]
    why = "No " + " or ".join(missing) + " yet" if missing else "Missing details"
    return {**d, "why": why, "counts": counts}


class CheckBody(BaseModel):
    outcome: str = Field(..., pattern="^(ok|skipped)$")
    album: str | None = Field(default=None, max_length=300)
    album_artist: str | None = Field(default=None, max_length=300)
    year: int | None = Field(default=None, ge=1000, le=2100)
    genres: list[str] | None = None


@router.post("/{album_id}")
def check(album_id: int, body: CheckBody):
    """Confirm an album (saving any corrections), or skip it for now."""
    with _conn() as conn:
        a = conn.execute("SELECT * FROM music_albums WHERE id = ?", (album_id,)).fetchone()
    if not a:
        raise HTTPException(status_code=404, detail="Album not found.")
    outcome = body.outcome
    if outcome == "ok":
        patch: dict[str, Any] = {}
        for k in ("album", "album_artist", "year"):
            v = getattr(body, k)
            if v is not None and v != a[k] and (not isinstance(v, str) or v.strip()):
                patch[k] = v.strip() if isinstance(v, str) else v
        if body.genres is not None:
            import json
            g = [x.strip() for x in body.genres if x.strip()][:6]
            if g != json.loads(a["genres"] or "[]"):
                patch["genres"] = g
        if patch:
            music_hub.patch_album(album_id, music_hub.AlbumPatch(**patch))
            outcome = "fixed"
    with _conn() as conn:
        conn.execute("""INSERT INTO music_checked(album_id, outcome, checked_at) VALUES(?, ?, ?)
                        ON CONFLICT(album_id) DO UPDATE SET outcome = excluded.outcome, checked_at = excluded.checked_at""",
                     (album_id, outcome, datetime.now(timezone.utc).isoformat(timespec="seconds")))
        counts = _counts(conn)
    return {"outcome": outcome, "counts": counts}


@router.get("/status")
def status():
    with _conn() as conn:
        return _counts(conn)


@router.get("/album/{album_id}")
def album_state(album_id: int):
    with _conn() as conn:
        r = conn.execute("SELECT outcome, checked_at FROM music_checked WHERE album_id = ?", (album_id,)).fetchone()
    return dict(r) if r else {"outcome": None}
