"""MediaLab: tidy the files themselves.

Renames and moves files on a library drive into one clean layout, using the names MediaLab has already
worked out for the library:

    Shows/The Simpsons (1989)/Season 09/The Simpsons - S09E05 - The Cartridge Family.mkv
    Films/Alien (1979)/Alien (1979).mkv
    Music/Bonobo/Migration (2017)/01 - Migration.flac

Safety first:
  * nothing moves until you have looked at a preview and pressed the button;
  * nothing is ever overwritten or deleted (only folders left completely empty are removed);
  * anything uncertain (no season or episode number, a film without a year, a track without a number,
    an item from another source) is left where it is and listed with the reason;
  * every move is written to an undo log, in the database and as a CSV on the drive itself, and a whole run
    can be put back with Undo;
  * the library is updated move by move (same item, new path), so watch progress, playlists, checks and
    covers are kept.

Endpoints under /api/organise.
"""
from __future__ import annotations

import csv
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import media_hub

log = logging.getLogger("medialab.organise")
router = APIRouter(prefix="/api/organise", tags=["organise"])

SCHEMA = """
CREATE TABLE IF NOT EXISTS org_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  state TEXT NOT NULL,            -- preview | running | done | stopped | undoing | undone
  options TEXT,
  done INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, finished_at TEXT, log_file TEXT
);
CREATE TABLE IF NOT EXISTS org_moves (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL,
  item_id INTEGER,                -- NULL for side files (subtitles, covers) that travel with a media file
  kind TEXT NOT NULL,             -- Shows | Films | Music | extra
  old_rel TEXT NOT NULL,
  new_rel TEXT NOT NULL,
  include INTEGER NOT NULL DEFAULT 1,
  state TEXT NOT NULL,            -- planned | done | failed | undone
  error TEXT
);
CREATE INDEX IF NOT EXISTS org_moves_run ON org_moves(run_id);
CREATE TABLE IF NOT EXISTS music_checked (album_id INTEGER PRIMARY KEY, outcome TEXT NOT NULL, checked_at TEXT NOT NULL);
"""

# only files that belong to the media: subtitles, lyrics, covers, logs. Notes and .txt/.nfo/.url junk stay put.
SIDE_EXTS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".lrc", ".cue", ".jpg", ".jpeg", ".png", ".webp"}
FOLDER_EXTRAS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".cue", ".log", ".m3u", ".m3u8", ".accurip"}
_JUNK_NAME = re.compile(r"(?i)www\.|\.com\b|downloaded from|info\b|sample")
WIN_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
MAX_PATH = 240

STATE: dict[str, Any] = {"running": False, "run_id": None, "action": None, "done": 0, "total": 0, "failed": 0,
                         "current": "", "error": None}
_stop = threading.Event()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _conn():
    return media_hub._conn()


def ensure_schema() -> None:
    with _conn() as conn:
        conn.executescript(SCHEMA)


# ---------------------------------------------------------------- names

def safe(name: str | None) -> str:
    """A name Windows (and every other system) accepts: no \\ / : * ? " < > |, no trailing dots or spaces."""
    s = (name or "").replace(":", " -").replace("/", "-").replace("\\", "-")
    s = re.sub(r'[*?"<>|\x00-\x1f]', "", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" .")
    if s.lower().split(".")[0] in WIN_RESERVED:
        s = "_" + s
    return s[:120].rstrip(" .")


def _year(v: Any) -> int | None:
    try:
        y = int(v)
    except (TypeError, ValueError):
        return None
    return y if 1880 <= y <= 2100 else None


def target_for(it: dict[str, Any], shows: dict[str, dict], films: dict[int, dict], opts: dict[str, str]) -> tuple[str | None, str]:
    """Where an item belongs, or (None, why it stays put)."""
    ext = PurePosixPath(it["rel_path"]).suffix.lower()
    if it.get("external_id"):
        return None, "From another source: MediaLab keeps track of where it is"
    if it["kind"] == "audio":
        if it.get("type") != "Music":
            return None, "not music (podcast or audiobook)"
        # the files' own names; the album's names only when you've confirmed the album, or for compilations.
        # A name guessed online never becomes a folder name on its own.
        confirmed = bool(it.get("alb_locked") or it.get("alb_checked"))
        various = it.get("alb_artist") == "Various Artists"
        artist = it.get("alb_artist") if (confirmed or various) and it.get("alb_artist") else (it.get("album_artist") or it.get("artist"))
        artist = media_hub.one_artist(artist)
        album = it.get("alb_name") if confirmed and it.get("alb_name") else it.get("album")
        title, track = it.get("title"), it.get("track")
        if not it.get("album_in_folder"):
            return None, "album only guessed: the track isn't in a folder of that album"
        if not artist or artist.strip().lower() in ("unknown artist", "unknown"):
            return None, "artist not known"
        if not album:
            return None, "not part of an album"
        if not track:
            return None, "no track number"
        if not title:
            return None, "no track title"
        if it.get("dup_album"):
            return None, "two copies of this album in different folders"
        y = _year(it.get("alb_year")) or _year(it.get("year"))
        album_dir = safe(album) + (f" ({y})" if y and f"({y})" not in album else "")
        disc = it.get("disc") if (it.get("disc_count") or 1) > 1 else None
        num = f"{int(disc)}-{int(track):02d}" if disc else f"{int(track):02d}"
        if artist == "Various Artists" and it.get("artist") and it["artist"] != artist:
            title = f"{it['artist']} - {title}"
        return f"{opts['music']}/{safe(artist)}/{album_dir}/{num} - {safe(title)}{ext}", ""
    t = it.get("type")
    if t in ("TV series", "Documentary") and it.get("show"):
        info = shows.get(it["show"]) or {}
        show = info.get("title") if info.get("status") == "matched" and info.get("title") else it["show"]
        y = _year(info.get("year")) if info.get("status") == "matched" else None
        show_dir = safe(show) + (f" ({y})" if y and f"({y})" not in show else "")
        title = _clean_name(it.get("title") or "")
        if title and title == title.lower():
            title = title.title()
        if it.get("episode") is None:  # unnumbered: "Shows/Louis Theroux/Louis Theroux - Gambling in Las Vegas.mkv"
            if not title.strip() or re.fullmatch(r"(?i)episode\s*\d*", title.strip()):
                return None, "no episode number or title"
            sub_dir = f"Season {int(it['season']):02d}/" if it.get("season") is not None else ""
            return f"{opts['shows']}/{show_dir}/{sub_dir}{safe(show)} - {safe(title)}{ext}", ""
        e = int(it["episode"])
        if it.get("season") is None:  # a collection numbered straight through: "Tom and Jerry - 001 - Puss Gets the Boot"
            ep = f"{e:03d}" if e > 99 else f"{e:02d}"
            name = f"{safe(show)} - {ep}" + (f" - {safe(title)}" if title.strip() and not re.fullmatch(r"(?i)episode\s*\d+", title.strip()) else "")
            return f"{opts['shows']}/{show_dir}/{name}{ext}", ""
        s = int(it["season"])
        if re.fullmatch(r"(?i)episode\s*\d+", title.strip()) or not title.strip():
            name = f"{safe(show)} - S{s:02d}E{e:02d}"
        else:
            name = f"{safe(show)} - S{s:02d}E{e:02d} - {safe(title)}"
        return f"{opts['shows']}/{show_dir}/Season {s:02d}/{name}{ext}", ""
    if t == "Film":
        f = films.get(it["id"]) or {}
        title = f.get("title") if f.get("status") == "matched" and f.get("title") else _clean_name(it.get("title") or "")
        if f.get("status") != "matched" and re.match(r"^\d{1,3}\s", title or ""):
            return None, "numbered like an episode, not a film"
        y = _year(f.get("year") if f.get("status") == "matched" else None) or _year(it.get("year"))
        if not title:
            return None, "no title"
        if not y:
            return None, "film year not known"
        base = f"{safe(title)} ({y})"
        return f"{opts['films']}/{base}/{base}{ext}", ""
    if t in ("TV series", "Documentary"):
        return None, "not part of a known show"
    return None, f"{(t or 'other').lower()}: left where it is"


def _clean_name(t: str) -> str:
    t = media_hub._IMDB.sub("", t or "")
    return re.sub(r"\s*[\[\(\{]\s*$", "", t).strip(" -._")


def _fit(rel: str) -> str:
    """Keep the whole path under Windows' old 260-character limit by shortening the file name."""
    if len(rel) <= MAX_PATH:
        return rel
    p = PurePosixPath(rel)
    room = MAX_PATH - (len(rel) - len(p.stem))
    return str(p.with_name(p.stem[:max(20, room)].rstrip(" .") + p.suffix))


# ---------------------------------------------------------------- planning (the preview)

class PlanBody(BaseModel):
    source_id: int
    kinds: list[str] = Field(default_factory=lambda: ["Shows", "Films", "Music"])
    shows: str = "Shows"
    films: str = "Films"
    music: str = "Music"


def _root(source_id: int) -> Path:
    with _conn() as conn:
        r = conn.execute("SELECT * FROM media_sources WHERE id = ?", (source_id,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Drive not found.")
    root = Path(r["path"])
    if not root.is_dir():
        raise HTTPException(status_code=409, detail=f"{r['label']} isn't plugged in ({root}).")
    return root


def plan(body: PlanBody) -> dict[str, Any]:
    ensure_schema()
    root = _root(body.source_id)
    opts = {k: safe(getattr(body, k)) or k.title() for k in ("shows", "films", "music")}
    with _conn() as conn:
        items = [dict(r) for r in conn.execute(
            "SELECT m.*, a.disc_count, a.album_artist alb_artist, a.album alb_name, a.year alb_year, a.user_locked alb_locked, "
            "(SELECT 1 FROM music_checked c WHERE c.album_id = a.id AND c.outcome IN ('ok', 'fixed')) alb_checked "
            "FROM media_items m LEFT JOIN music_albums a ON a.id = m.album_id "
            "WHERE m.source_id = ? AND m.missing = 0 ORDER BY m.rel_path", (body.source_id,))]
        # an album whose tracks come from two folders with the same track numbers is two copies (say MP3 and FLAC)
        seen_tr: dict[tuple, str] = {}
        dup: set[int] = set()
        for it in items:
            if it["kind"] == "audio" and it.get("album_id") and it.get("track"):
                k = (it["album_id"], it.get("disc") or 1, it["track"])
                folder = str(PurePosixPath(it["rel_path"]).parent)
                if k in seen_tr and seen_tr[k] != folder:
                    dup.add(it["album_id"])
                seen_tr.setdefault(k, folder)
        # a track belongs in its album's folder only if the album came from where it sits: the folder is named
        # after the album, or three or more of the album's tracks sit together in it
        together: dict[tuple, int] = {}
        for it in items:
            if it["kind"] == "audio" and it.get("album_id"):
                k = (it["album_id"], str(PurePosixPath(it["rel_path"]).parent))
                together[k] = together.get(k, 0) + 1
        for it in items:
            it["dup_album"] = it.get("album_id") in dup
            if it["kind"] == "audio":
                folder = str(PurePosixPath(it["rel_path"]).parent)
                an = re.sub(r"[^a-z0-9]+", "", (it.get("album") or "").lower())[:20]
                it["album_in_folder"] = together.get((it.get("album_id"), folder), 0) >= 3 or \
                    (len(an) >= 3 and an in re.sub(r"[^a-z0-9]+", "", folder.lower()))
        try:
            shows = {r["name"]: dict(r) for r in conn.execute("SELECT * FROM video_shows")}
            films = {r["item_id"]: dict(r) for r in conn.execute("SELECT * FROM video_films")}
        except Exception:
            shows, films = {}, {}
        conn.execute("DELETE FROM org_moves WHERE run_id IN (SELECT id FROM org_runs WHERE state = 'preview' AND source_id = ?)", (body.source_id,))
        conn.execute("DELETE FROM org_runs WHERE state = 'preview' AND source_id = ?", (body.source_id,))
        run_id = conn.execute("INSERT INTO org_runs(source_id, created_at, state, options) VALUES(?, ?, 'preview', ?)",
                              (body.source_id, _now(), json.dumps({**opts, "kinds": body.kinds}))).lastrowid
    moves: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    taken: dict[str, int] = {}          # lower-cased target -> item id (Windows paths ignore case)
    existing = {it["rel_path"].lower() for it in items}
    for it in items:
        tgt, why = target_for(it, shows, films, opts)
        kind = "Music" if it["kind"] == "audio" else ("Films" if it.get("type") == "Film" else "Shows")
        if kind not in body.kinds:
            continue
        if not tgt:
            skipped.append({"item_id": it["id"], "rel": it["rel_path"], "why": why, "kind": kind})
            continue
        tgt = _fit(tgt)
        if tgt == it["rel_path"]:
            continue  # already tidy
        low = tgt.lower()
        if low in taken:
            skipped.append({"item_id": it["id"], "rel": it["rel_path"], "why": "two files would get the same name: "
                            + tgt.rsplit("/", 1)[-1], "kind": kind})
            continue
        if low != it["rel_path"].lower() and (low in existing or (root / tgt).exists()):
            skipped.append({"item_id": it["id"], "rel": it["rel_path"], "why": "a file with that name is already there", "kind": kind})
            continue
        taken[low] = it["id"]
        moves.append({"item_id": it["id"], "kind": kind, "old_rel": it["rel_path"], "new_rel": tgt})
    # files that travel with a media file: "Episode.srt", "Episode.en.srt", "Episode.nfo"
    extras: list[dict[str, Any]] = []
    by_dir: dict[str, list[dict]] = {}
    for mv in moves:
        by_dir.setdefault(str(PurePosixPath(mv["old_rel"]).parent), []).append(mv)
    for d, mvs in by_dir.items():
        folder = root / d if d != "." else root
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        media_left = any(n.lower() not in {PurePosixPath(m["old_rel"]).name.lower() for m in mvs}
                         and os.path.splitext(n)[1].lower() in (media_hub.VIDEO_EXTS | media_hub.AUDIO_EXTS) for n in names)
        stems = {PurePosixPath(m["old_rel"]).stem.lower(): m for m in mvs}
        new_dirs = {str(PurePosixPath(m["new_rel"]).parent) for m in mvs}
        for n in names:
            ext = os.path.splitext(n)[1].lower()
            if _JUNK_NAME.search(n) or not (folder / n).is_file():
                continue
            old = (d + "/" + n) if d != "." else n
            owner = next((m for s, m in stems.items() if n.lower().startswith(s + ".") and ext in SIDE_EXTS), None)
            if owner:
                new = str(PurePosixPath(owner["new_rel"]).with_suffix("")) + n[len(PurePosixPath(owner["old_rel"]).stem):]
            elif ext in FOLDER_EXTRAS and not media_left and len(new_dirs) == 1:
                new = next(iter(new_dirs)) + "/" + n   # cover.jpg, the .cue and .log go with the album
            else:
                continue
            if new.lower() in taken or (root / new).exists():
                continue
            taken[new.lower()] = 0
            extras.append({"item_id": None, "kind": "extra", "old_rel": old, "new_rel": _fit(new)})
    with _conn() as conn:
        conn.executemany("INSERT INTO org_moves(run_id, item_id, kind, old_rel, new_rel, state) VALUES(?, ?, ?, ?, ?, 'planned')",
                         [(run_id, m["item_id"], m["kind"], m["old_rel"], m["new_rel"]) for m in moves + extras])
    counts: dict[str, int] = {}
    for m in moves:
        counts[m["kind"]] = counts.get(m["kind"], 0) + 1
    why_counts: dict[str, int] = {}
    for s in skipped:
        k = re.sub(r":.*", "", s["why"])
        why_counts[k] = why_counts.get(k, 0) + 1
    return {"run_id": run_id, "root": str(root), "moves": len(moves), "extras": len(extras), "by_kind": counts,
            "skipped": len(skipped), "skipped_by_reason": why_counts, "skipped_items": skipped[:2000]}


@router.post("/plan")
def plan_api(body: PlanBody):
    if STATE["running"]:
        raise HTTPException(status_code=409, detail="Already moving files. Wait for it to finish.")
    return plan(body)


@router.get("/runs/{run_id}/moves")
def run_moves(run_id: int, kind: str = "", q: str = "", offset: int = 0, limit: int = 300):
    where, args = ["run_id = ?"], [run_id]
    if kind:
        where.append("kind = ?"); args.append(kind)
    if q:
        where.append("(old_rel LIKE ? OR new_rel LIKE ?)"); args += [f"%{q}%", f"%{q}%"]
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM org_moves WHERE {' AND '.join(where)} ORDER BY new_rel LIMIT ? OFFSET ?",
                                              (*args, limit, offset))]
        total = conn.execute(f"SELECT COUNT(*) FROM org_moves WHERE {' AND '.join(where)}", args).fetchone()[0]
    return {"moves": rows, "total": total}


class Include(BaseModel):
    ids: list[int] = Field(default_factory=list)
    include: bool
    kind: str | None = None


@router.post("/runs/{run_id}/include")
def set_include(run_id: int, body: Include):
    """Leave chosen files (or a whole kind) out of the run, or put them back."""
    with _conn() as conn:
        r = conn.execute("SELECT state FROM org_runs WHERE id = ?", (run_id,)).fetchone()
        if not r or r["state"] != "preview":
            raise HTTPException(status_code=409, detail="This preview has already been used. Make a new one.")
        if body.kind:
            conn.execute("UPDATE org_moves SET include = ? WHERE run_id = ? AND kind = ?", (int(body.include), run_id, body.kind))
        for i in body.ids:
            conn.execute("UPDATE org_moves SET include = ? WHERE run_id = ? AND id = ?", (int(body.include), run_id, i))
    return {"ok": True}


# ---------------------------------------------------------------- doing it

def _move_one(root: Path, old_rel: str, new_rel: str) -> str | None:
    """Rename one file. Returns an error, or None when it worked. Never overwrites."""
    src, dst = root / old_rel, root / new_rel
    if not src.is_file():
        return "the file isn't there any more"
    if dst.exists() and not (dst.resolve() == src.resolve()):
        return "a file with the new name is already there"
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.rename(src, dst)        # fails rather than replacing an existing file on Windows
        else:
            if dst.exists():
                return "a file with the new name is already there"
            os.rename(src, dst)
    except OSError as e:
        return f"{type(e).__name__}: {e.strerror or e}"
    return None


def _prune(root: Path, rel_dir: str) -> None:
    """Remove folders that are now completely empty, walking up towards the drive root."""
    p = root / rel_dir
    while p != root and root in p.parents:
        try:
            if any(p.iterdir()):
                return
            p.rmdir()
        except OSError:
            return
        p = p.parent


def _log_writer(root: Path, run_id: int) -> tuple[Path | None, Any]:
    try:
        d = root / ".medialab"
        d.mkdir(exist_ok=True)
        f = d / f"moves-{run_id}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
        fh = open(f, "a", newline="", encoding="utf-8")
        w = csv.writer(fh)
        w.writerow(["when", "action", "old_path", "new_path", "result"])
        return f, (fh, w)
    except OSError:
        return None, None


def _after(conn_root_changes: bool) -> None:
    """Keep albums, covers and shows in step once files have moved."""
    try:
        with _conn() as conn:
            for a in conn.execute("SELECT id, cover_file FROM music_albums WHERE cover_source = 'folder'").fetchall():
                if a["cover_file"] and not Path(a["cover_file"]).is_file():
                    conn.execute("UPDATE music_albums SET cover_file = NULL, cover_source = NULL WHERE id = ?", (a["id"],))
    except Exception:
        pass
    try:
        import music_hub
        music_hub.rebuild_albums()
    except Exception:
        log.exception("Rebuilding albums after moving files failed")


def _work(run_id: int, undo: bool) -> None:
    with _conn() as conn:
        run = dict(conn.execute("SELECT * FROM org_runs WHERE id = ?", (run_id,)).fetchone())
        moves = [dict(r) for r in conn.execute(
            "SELECT * FROM org_moves WHERE run_id = ? AND " + ("state = 'done' ORDER BY id DESC" if undo else "include = 1 AND state = 'planned' ORDER BY id"),
            (run_id,))]
        conn.execute("UPDATE org_runs SET state = ? WHERE id = ?", ("undoing" if undo else "running", run_id))
    with media_hub._conn() as conn:
        root = Path(conn.execute("SELECT path FROM media_sources WHERE id = ?", (run["source_id"],)).fetchone()["path"])
    STATE.update(running=True, run_id=run_id, action="undo" if undo else "move", done=0, total=len(moves), failed=0, current="", error=None)
    log_file, lw = _log_writer(root, run_id)
    media_hub.ORGANISING.set()
    left_dirs: set[str] = set()
    try:
        # wait for any scan to finish first, so the scanner never sees half-moved folders
        while media_hub.SCAN.get("running"):
            time.sleep(1)
        conn = _conn()
        try:
            for n, mv in enumerate(moves):
                if _stop.is_set():
                    break
                a, b = (mv["new_rel"], mv["old_rel"]) if undo else (mv["old_rel"], mv["new_rel"])
                STATE["current"] = b
                err = _move_one(root, a, b)
                if lw:
                    lw[1].writerow([_now(), "undo" if undo else "move", a, b, err or "ok"]); lw[0].flush()
                if err:
                    STATE["failed"] += 1
                    conn.execute("UPDATE org_moves SET error = ?" + ("" if undo else ", state = 'failed'") + " WHERE id = ?", (err, mv["id"]))
                else:
                    conn.execute("UPDATE org_moves SET state = ?, error = NULL WHERE id = ?", ("undone" if undo else "done", mv["id"]))
                    if mv["item_id"]:
                        conn.execute("UPDATE media_items SET rel_path = ?, original_title = COALESCE(original_title, ?) WHERE id = ?",
                                     (b, PurePosixPath(a).name, mv["item_id"]))
                        row = conn.execute("SELECT * FROM media_items WHERE id = ?", (mv["item_id"],)).fetchone()
                        if row:
                            media_hub._fts_put(conn, mv["item_id"], dict(row))
                    left_dirs.add(str(PurePosixPath(a).parent))
                STATE["done"] = n + 1
                if n % 25 == 0:
                    conn.commit()
            conn.commit()
        finally:
            conn.close()
        for d in sorted(left_dirs, key=len, reverse=True):
            if d not in (".", ""):
                _prune(root, d)
        with _conn() as conn:
            done = conn.execute("SELECT COUNT(*) FROM org_moves WHERE run_id = ? AND state = 'done'", (run_id,)).fetchone()[0]
            failed = conn.execute("SELECT COUNT(*) FROM org_moves WHERE run_id = ? AND state = 'failed'", (run_id,)).fetchone()[0]
            state = ("undone" if not done else "done") if undo else ("stopped" if _stop.is_set() else "done")
            conn.execute("UPDATE org_runs SET state = ?, done = ?, failed = ?, finished_at = ?, log_file = COALESCE(log_file, ?) WHERE id = ?",
                         (state, done, failed, _now(), str(log_file) if log_file else None, run_id))
    except Exception as exc:
        log.exception("Organising failed")
        STATE["error"] = f"{type(exc).__name__}: {exc}"
        with _conn() as conn:
            conn.execute("UPDATE org_runs SET state = 'stopped', finished_at = ? WHERE id = ?", (_now(), run_id))
    finally:
        if lw:
            lw[0].close()
        media_hub.ORGANISING.clear()
        STATE.update(running=False, current="")
        _stop.clear()
        _after(True)


class Confirm(BaseModel):
    confirm: str = ""


def _claim() -> None:
    """Take the one-mover lock for a tidy-up or its Undo, or say why not. Taken here, in the request, so two
    quick presses can't start two runs; the run's thread lets it go when it ends."""
    if STATE["running"] or media_hub.SCAN.get("running"):
        raise HTTPException(status_code=409, detail="Busy: a scan or another run is going. Try again in a minute.")
    if not media_hub.FILE_MOVES.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Busy: a finished download is being filed into the library. Try again in a minute.")
    STATE["running"] = True


def _release() -> None:
    STATE["running"] = False
    media_hub.FILE_MOVES.release()


def _work_then_release(run_id: int, undo: bool) -> None:
    try:
        _work(run_id, undo)
    finally:
        STATE["running"] = False
        media_hub.FILE_MOVES.release()


@router.post("/runs/{run_id}/start")
def start(run_id: int, body: Confirm):
    if body.confirm != "move":
        raise HTTPException(status_code=400, detail="Confirm with \"move\".")
    _claim()
    try:
        with _conn() as conn:
            r = conn.execute("SELECT * FROM org_runs WHERE id = ?", (run_id,)).fetchone()
        if not r or r["state"] != "preview":
            raise HTTPException(status_code=409, detail="Make a fresh preview first.")
        _root(r["source_id"])
        threading.Thread(target=_work_then_release, args=(run_id, False), name="medialab-organise", daemon=True).start()
    except BaseException:
        _release()
        raise
    return {"started": True}


@router.post("/runs/{run_id}/undo")
def undo(run_id: int, body: Confirm):
    if body.confirm != "undo":
        raise HTTPException(status_code=400, detail="Confirm with \"undo\".")
    _claim()
    try:
        with _conn() as conn:
            r = conn.execute("SELECT * FROM org_runs WHERE id = ?", (run_id,)).fetchone()
        if not r or r["state"] not in ("done", "stopped"):
            raise HTTPException(status_code=409, detail="Only a finished run can be undone.")
        _root(r["source_id"])
        threading.Thread(target=_work_then_release, args=(run_id, True), name="medialab-organise-undo", daemon=True).start()
    except BaseException:
        _release()
        raise
    return {"started": True}


@router.post("/stop")
def stop():
    _stop.set()
    return {"ok": True}


@router.get("/status")
def status():
    return dict(STATE)


@router.get("/runs")
def runs():
    ensure_schema()
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT r.*, s.label FROM org_runs r LEFT JOIN media_sources s ON s.id = r.source_id "
            "WHERE r.state != 'preview' ORDER BY r.id DESC LIMIT 30")]
    return {"runs": rows}
