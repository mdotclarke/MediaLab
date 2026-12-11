"""
MediaLab video details from the internet: show names, seasons, episode titles, posters, years
and genres for TV and documentary series, and (with a TMDB key) for films.

Sources:
  TVmaze   free, no account; TV and documentary series, episode lists, posters
  TMDB     optional, with your own free key (Settings → TV and films); series and films
  Wikidata free, no account; films and one-off documentaries when there is no TMDB key (wikidata.py)

Only show and film names are sent. What is found is kept in app.db, so it is looked up once.
A match is used straight away only when it is clear (the name matches and nothing else comes
close). Otherwise the show waits in the Library with a few options to pick from.
Anything you edit yourself in the Library is never overwritten.

Used by medialab.py.
"""

from __future__ import annotations

import difflib
import html
import json
import logging
import os
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import media_hub
import music_sources as ms

log = logging.getLogger("medialab.video")
router = APIRouter(prefix="/api/video", tags=["video"])

ms.URLS.setdefault("tvmaze", os.getenv("MEDIALAB_TVMAZE_URL", "https://api.tvmaze.com"))
ms.URLS.setdefault("tmdb", os.getenv("MEDIALAB_TMDB_URL", "https://api.themoviedb.org/3"))
ms.URLS.setdefault("tmdbimg", os.getenv("MEDIALAB_TMDB_IMG_URL", "https://image.tmdb.org/t/p"))
ms.URLS.setdefault("tvmazeimg", "https://static.tvmaze.com")
ms.GAP.update({"tvmaze": 0.6, "tmdb": 0.3, "tmdbimg": 0.1, "tvmazeimg": 0.2})
POSTERS = media_hub.CACHE_DIR / "posters"
SCOUT_MINUTES = float(os.getenv("MEDIALAB_VIDEO_SCOUT_MINUTES", "30"))
BATCH = int(os.getenv("MEDIALAB_VIDEO_SCOUT_BATCH", "15"))
AUTO = 92.0  # score needed to use a match without asking

SCHEMA = """
CREATE TABLE IF NOT EXISTS video_shows (
  name TEXT PRIMARY KEY,           -- the show name as the library has it now
  status TEXT NOT NULL,            -- matched | pending | none | skipped
  provider TEXT, provider_id TEXT, title TEXT, year INTEGER, genres TEXT, summary TEXT,
  poster_file TEXT, link TEXT, candidates TEXT, by_user INTEGER DEFAULT 0, checked_at TEXT
);
CREATE TABLE IF NOT EXISTS video_aliases (alias TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS video_episodes (
  name TEXT NOT NULL, season INTEGER NOT NULL, episode INTEGER NOT NULL, title TEXT, airdate TEXT,
  PRIMARY KEY (name, season, episode)
);
CREATE TABLE IF NOT EXISTS video_films (
  item_id INTEGER PRIMARY KEY, status TEXT NOT NULL, provider_id TEXT, title TEXT, year INTEGER,
  genres TEXT, summary TEXT, poster_file TEXT, link TEXT, candidates TEXT, by_user INTEGER DEFAULT 0, checked_at TEXT
);
"""

# TVmaze / TMDB genre names -> the library's genre words
GENRE_MAP = {"science-fiction": "Sci-fi", "science fiction": "Sci-fi", "sci-fi & fantasy": "Sci-fi", "nature": "Nature",
             "history": "History", "comedy": "Comedy", "drama": "Drama", "horror": "Horror", "children": "Kids",
             "kids": "Kids", "family": None, "tv movie": None, "animation": "Animation", "anime": "Animation", "crime": "Crime",
             "thriller": "Thriller", "mystery": "Mystery", "travel": "Travel", "food": "Food", "music": "Music",
             "documentary": "Documentary", "romance": "Romance", "adventure": "Adventure", "action": "Action",
             "action & adventure": "Adventure", "fantasy": "Fantasy", "war": "War", "western": "Western",
             "sports": "Sport", "science": "Science", "medical": "Science", "supernatural": "Fantasy", "legal": "Crime"}

STATE: dict[str, Any] = {"running": False, "last_run": None, "last_error": None, "matched": 0, "pending": 0}
_wake = threading.Event()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _conn():
    return media_hub._conn()


def ensure_schema() -> None:
    with _conn() as conn:
        conn.executescript(SCHEMA)


def _setting(key: str, default: str = "") -> str:
    with _conn() as conn:
        r = conn.execute("SELECT value FROM hub_settings WHERE key = ?", (key,)).fetchone()
    return r[0] if r and r[0] is not None else default


def _set_setting(key: str, value: str) -> None:
    with _conn() as conn:
        conn.execute("INSERT INTO hub_settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def online() -> bool:
    return _setting("video_online", "1") == "1"


def tmdb_key() -> str:
    return _setting("tmdb_key", "").strip()


def _strip_html(s: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def _genres(names: list[str]) -> list[str]:
    out = []
    for g in names or []:
        # None in the map: not used ("Family" on TVmaze is family viewing, like The Simpsons, not children's TV)
        m = GENRE_MAP[g.lower()] if g.lower() in GENRE_MAP else (g.title() if len(g) < 20 else None)
        if m and m not in out and m != "Documentary":  # that is a type here, not a genre
            out.append(m)
    return out[:4]


# ---------------------------------------------------------------- providers

def _tmdb(path: str, **params: Any) -> Any:
    key = tmdb_key()
    headers = {}
    if key.startswith("eyJ"):  # a TMDB "read access token"
        headers["Authorization"] = "Bearer " + key
    else:
        params["api_key"] = key
    return ms._get("tmdb", f"{ms.URLS['tmdb']}{path}?{urllib.parse.urlencode(params)}", headers=headers)


_TMDB_GENRES: dict[str, dict[int, str]] = {}


def _tmdb_genre_names(kind: str, ids: list[int]) -> list[str]:
    if kind not in _TMDB_GENRES:
        try:
            _TMDB_GENRES[kind] = {g["id"]: g["name"] for g in _tmdb(f"/genre/{kind}/list").get("genres", [])}
        except Exception:
            _TMDB_GENRES[kind] = {}
    return [_TMDB_GENRES[kind].get(i, "") for i in ids or [] if _TMDB_GENRES[kind].get(i)]


def search_shows(q: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        for r in ms._get("tvmaze", f"{ms.URLS['tvmaze']}/search/shows?q={urllib.parse.quote(q)}")[:8]:
            s = r.get("show") or {}
            img = s.get("image") or {}
            out.append({"provider": "tvmaze", "id": str(s.get("id")), "title": s.get("name") or "",
                        "year": int(s["premiered"][:4]) if s.get("premiered") else None,
                        "genres": _genres((s.get("genres") or []) + (["Documentary"] if s.get("type") == "Documentary" else [])),
                        "summary": _strip_html(s.get("summary"))[:600], "poster_url": img.get("original") or img.get("medium"),
                        "thumb_url": img.get("medium") or img.get("original"),
                        "network": ((s.get("network") or s.get("webChannel") or {}).get("name")), "link": s.get("url")})
    except Exception as e:
        log.info("TVmaze search failed for %r: %s", q, e)
    if tmdb_key():
        try:
            for s in _tmdb("/search/tv", query=q).get("results", [])[:6]:
                pp = s.get("poster_path")
                out.append({"provider": "tmdb", "id": str(s.get("id")), "title": s.get("name") or "",
                            "year": int(s["first_air_date"][:4]) if s.get("first_air_date") else None,
                            "genres": _genres(_tmdb_genre_names("tv", s.get("genre_ids") or [])),
                            "summary": (s.get("overview") or "")[:600],
                            "poster_url": f"{ms.URLS['tmdbimg']}/w780{pp}" if pp else None,
                            "thumb_url": f"{ms.URLS['tmdbimg']}/w342{pp}" if pp else None, "network": None,
                            "link": f"https://www.themoviedb.org/tv/{s.get('id')}"})
        except Exception as e:
            log.info("TMDB search failed for %r: %s", q, e)
    return out


def search_films(q: str, year: int | None = None) -> list[dict[str, Any]]:
    if not tmdb_key():  # no key: Wikidata (no posters, but title, year, genres and whether it's a documentary)
        import wikidata
        return wikidata.search_films(q, year)
    params: dict[str, Any] = {"query": q}
    if year:
        params["year"] = year
    out = []
    try:
        res = _tmdb("/search/movie", **params).get("results", [])
        if not res and year:
            res = _tmdb("/search/movie", query=q).get("results", [])
        for s in res[:8]:
            pp = s.get("poster_path")
            names = _tmdb_genre_names("movie", s.get("genre_ids") or [])
            out.append({"provider": "tmdb", "id": str(s.get("id")), "title": s.get("title") or "",
                        "year": int(s["release_date"][:4]) if s.get("release_date") else None,
                        "documentary": "Documentary" in names,
                        "genres": _genres(names),
                        "summary": (s.get("overview") or "")[:600],
                        "poster_url": f"{ms.URLS['tmdbimg']}/w780{pp}" if pp else None,
                        "thumb_url": f"{ms.URLS['tmdbimg']}/w342{pp}" if pp else None,
                        "link": f"https://www.themoviedb.org/movie/{s.get('id')}"})
    except Exception as e:
        log.info("TMDB film search failed for %r: %s", q, e)
    return out


def episodes_for(provider: str, pid: str) -> list[dict[str, Any]]:
    if provider == "tvmaze":
        eps = ms._get("tvmaze", f"{ms.URLS['tvmaze']}/shows/{pid}/episodes")
        return [{"season": e.get("season"), "episode": e.get("number"), "title": e.get("name"), "airdate": e.get("airdate")}
                for e in eps if e.get("season") is not None and e.get("number") is not None]
    if provider == "tmdb" and tmdb_key():
        show = _tmdb(f"/tv/{pid}")
        out = []
        for s in (show.get("seasons") or [])[:40]:
            n = s.get("season_number")
            if n is None:
                continue
            try:
                for e in _tmdb(f"/tv/{pid}/season/{n}").get("episodes", []):
                    out.append({"season": n, "episode": e.get("episode_number"), "title": e.get("name"), "airdate": e.get("air_date")})
            except Exception:
                continue
        return out
    return []


# ---------------------------------------------------------------- matching

def _norm_title(s: str | None) -> str:
    # "Cheech & Chong's" and "Cheech And Chongs" are the same name
    return ms.norm(re.sub(r"['\u2019`]", "", s or ""))


def score(want: str, c: dict[str, Any], want_year: int | None = None) -> float:
    a, b = _norm_title(want), _norm_title(c.get("title"))
    if not a or not b:
        return 0.0
    # "Louis Theroux: Under the Knife" for a file called "Under the Knife"
    if ":" in (c.get("title") or "") and a != b:
        tail = _norm_title((c.get("title") or "").split(":", 1)[1])
        if tail == a:
            b = a
    # "Planet Earth 2" vs "Planet Earth II"
    roman = {" ii": " 2", " iii": " 3", " iv": " 4", " v": " 5"}
    for r, n in roman.items():
        if a.endswith(r):
            a = a[: -len(r)] + n
        if b.endswith(r):
            b = b[: -len(r)] + n
    s = 100.0 if a == b else difflib.SequenceMatcher(None, a, b).ratio() * 88
    if want_year and c.get("year"):
        s += 4 if abs(want_year - c["year"]) <= 1 else -12
    elif a == b and want_year and not c.get("year"):
        s -= 6  # same name, but nothing to confirm the year
    return max(0.0, min(100.0, s))


def _rank(want: str, cands: list[dict[str, Any]], year: int | None) -> list[dict[str, Any]]:
    for c in cands:
        c["score"] = round(score(want, c, year), 1)
    cands.sort(key=lambda c: (-c["score"], c["provider"] != "tvmaze"))
    seen, out = set(), []
    for c in cands:  # the same show from both providers: keep the first (TVmaze's)
        k = (ms.norm(c["title"]), c.get("year"))
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out[:8]


def _auto_ok(ranked: list[dict[str, Any]], year: int | None) -> bool:
    """Use the top match without asking: a clear winner whose year agrees (within one), when we know a year."""
    if not _clear(ranked):
        return False
    y = ranked[0].get("year")
    return not year or not y or abs(y - year) <= 1


def _clear(ranked: list[dict[str, Any]]) -> bool:
    if not ranked or ranked[0]["score"] < AUTO:
        return False
    return len(ranked) == 1 or ranked[1]["score"] < ranked[0]["score"] - 8 or ms.norm(ranked[1]["title"]) != ms.norm(ranked[0]["title"])


def _save_poster(key: str, url: str | None) -> str | None:
    if not url:
        return None
    try:
        data = ms.download(url)
    except Exception:
        return None
    if len(data) < 500:
        return None
    POSTERS.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9]+", "_", key)[:60] + "_" + str(abs(hash(key)) % 10**8) + ".jpg"
    (POSTERS / name).write_bytes(data)
    return name


# ---------------------------------------------------------------- shows

def show_names() -> list[str]:
    """Show names worth looking up: shows of files on drives (not items from other sources)."""
    with _conn() as conn:
        return [r[0] for r in conn.execute(
            """SELECT show FROM media_items WHERE missing = 0 AND kind = 'video' AND show IS NOT NULL
               GROUP BY show HAVING SUM(external_id IS NULL) > 0 ORDER BY MAX(added_at) DESC""")]


def _show_year(conn, name: str) -> int | None:
    r = conn.execute("SELECT MIN(year) FROM media_items WHERE show = ? AND year IS NOT NULL", (name,)).fetchone()
    return r[0] if r else None


def lookup_show(name: str) -> dict[str, Any]:
    try:  # searches under cleaner names too ("BBC Lost Land of the Jaguar" -> "Lost Land of the Jaguar")
        import media_enrich
        return media_enrich.lookup_with_variants(name)
    except ImportError:
        pass
    with _conn() as conn:
        year = _show_year(conn, name)
    ranked = _rank(name, search_shows(name), year)
    if _clear(ranked):
        return use_show(name, ranked[0], by_user=False)
    status = "pending" if ranked and ranked[0]["score"] >= 45 else "none"
    with _conn() as conn:
        conn.execute("""INSERT INTO video_shows(name, status, candidates, checked_at) VALUES(?, ?, ?, ?)
                        ON CONFLICT(name) DO UPDATE SET status = excluded.status, candidates = excluded.candidates,
                        checked_at = excluded.checked_at""", (name, status, json.dumps(ranked), _now()))
    return {"status": status, "candidates": ranked}


def use_show(name: str, c: dict[str, Any], by_user: bool = True) -> dict[str, Any]:
    """Use a match: keep its details and episode list, rename the show to its proper title, fill episodes."""
    eps = []
    try:
        eps = episodes_for(c["provider"], c["id"])
    except Exception as e:
        log.info("episode list failed for %s: %s", c.get("title"), e)
    poster = _save_poster(f"{c['provider']}-{c['id']}", c.get("poster_url"))
    official = (c.get("title") or name).strip()
    with _conn() as conn:
        # the folder name is remembered, so a rescan that brings it back is mapped again
        conn.execute("INSERT INTO video_aliases(alias, name) VALUES(?, ?) ON CONFLICT(alias) DO UPDATE SET name = excluded.name", (name, official))
        conn.execute("UPDATE video_aliases SET name = ? WHERE name = ?", (official, name))
        if official != name:
            conn.execute("DELETE FROM video_shows WHERE name = ?", (name,))
            conn.execute("DELETE FROM video_episodes WHERE name = ?", (name,))
        conn.execute("""INSERT INTO video_shows(name, status, provider, provider_id, title, year, genres, summary, poster_file,
                          link, candidates, by_user, checked_at) VALUES(?, 'matched', ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                        ON CONFLICT(name) DO UPDATE SET status = 'matched', provider = excluded.provider,
                          provider_id = excluded.provider_id, title = excluded.title, year = excluded.year,
                          genres = excluded.genres, summary = excluded.summary,
                          poster_file = COALESCE(excluded.poster_file, video_shows.poster_file), link = excluded.link,
                          candidates = NULL, by_user = excluded.by_user, checked_at = excluded.checked_at""",
                     (official, c["provider"], c["id"], official, c.get("year"), json.dumps(c.get("genres") or []),
                      c.get("summary"), poster, c.get("link"), 1 if by_user else 0, _now()))
        conn.execute("DELETE FROM video_episodes WHERE name = ?", (official,))
        conn.executemany("INSERT OR REPLACE INTO video_episodes(name, season, episode, title, airdate) VALUES(?, ?, ?, ?, ?)",
                         [(official, e["season"], e["episode"], e["title"], e["airdate"]) for e in eps])
    changed = apply_show(official)
    refresh_art()
    return {"status": "matched", "title": official, "episodes": len(eps), "items_updated": changed}


def _close(a: str, b: str) -> bool:
    a, b = ms.norm(a), ms.norm(b)
    return bool(a and b) and (a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.86)


def apply_show(name: str) -> int:
    """Bring the library's items in line with a matched show: names, seasons, episode titles, years, genres."""
    changed = 0
    with _conn() as conn:
        aliases = [r[0] for r in conn.execute("SELECT alias FROM video_aliases WHERE name = ?", (name,))]
        info = conn.execute("SELECT * FROM video_shows WHERE name = ? AND status = 'matched'", (name,)).fetchone()
        if not info:
            return 0
        eps = {(r["season"], r["episode"]): r for r in conn.execute("SELECT * FROM video_episodes WHERE name = ?", (name,))}
        seasons = {k[0] for k in eps}
        names = [name] + [a for a in aliases if a != name]
        qs = ",".join("?" * len(names))
        rows = conn.execute(f"SELECT * FROM media_items WHERE show IN ({qs}) AND missing = 0 AND kind = 'video' "
                            f"AND external_id IS NULL", names).fetchall()
        show_genres = json.loads(info["genres"] or "[]")
        for r in rows:
            if r["user_locked"]:
                if r["show"] != name and r["show"] in aliases:
                    pass  # you named this one yourself: leave it
                continue
            upd: dict[str, Any] = {}
            if r["show"] != name:
                upd["show"] = name
            season, episode = r["season"], r["episode"]
            if season is None and episode is not None and len(seasons) == 1:
                season = next(iter(seasons))
            ep = eps.get((season, episode)) if season is not None and episode is not None else None
            if not ep and (season is None or episode is None):
                # no numbers in the file name: find the episode by its title
                ep = next((e for e in eps.values() if e["title"] and _close(r["title"] or "", e["title"])), None)
            if ep:
                if r["season"] != ep["season"]:
                    upd["season"] = ep["season"]
                if r["episode"] != ep["episode"]:
                    upd["episode"] = ep["episode"]
                if ep["title"] and r["title"] != ep["title"]:
                    upd["title"] = ep["title"]
                if ep["airdate"] and not r["year"]:
                    upd["year"] = int(ep["airdate"][:4])
            elif season is not None and r["season"] != season:
                upd["season"] = season
            g = json.loads(r["genres"] or "[]")
            merged = g + [x for x in show_genres if x not in g]
            if merged != g:
                upd["genres"] = json.dumps(merged[:6])
            if r["type"] in ("Other video",) and eps:
                upd["type"] = "TV series"
            if upd:
                sets = ", ".join(f"{k} = ?" for k in upd)
                conn.execute(f"UPDATE media_items SET {sets} WHERE id = ?", list(upd.values()) + [r["id"]])
                it = dict(r); it.update(upd)
                media_hub._fts_put(conn, r["id"], it)
                changed += 1
    return changed


# ---------------------------------------------------------------- films

def film_items() -> list[dict[str, Any]]:
    with _conn() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT m.id, m.title, m.year FROM media_items m LEFT JOIN video_films f ON f.item_id = m.id
               WHERE m.missing = 0 AND m.kind = 'video' AND m.external_id IS NULL
               AND (m.type = 'Film' OR (m.type IN ('Documentary', 'Other video') AND m.show IS NULL))
               AND f.item_id IS NULL ORDER BY m.added_at DESC""")]


def lookup_film(item_id: int) -> dict[str, Any]:
    with _conn() as conn:
        r = conn.execute("SELECT id, title, year, type FROM media_items WHERE id = ?", (item_id,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Item not found.")
    ranked = _rank(r["title"], search_films(r["title"], r["year"]), r["year"])
    if _auto_ok(ranked, r["year"]):
        return use_film(item_id, ranked[0], by_user=False)
    # "Other video" files are only filled in when the match is clear: they aren't added to the quick checks
    status = "pending" if ranked and ranked[0]["score"] >= 45 and r["type"] != "Other video" else "none"
    with _conn() as conn:
        conn.execute("""INSERT INTO video_films(item_id, status, candidates, checked_at) VALUES(?, ?, ?, ?)
                        ON CONFLICT(item_id) DO UPDATE SET status = excluded.status, candidates = excluded.candidates,
                        checked_at = excluded.checked_at""", (item_id, status, json.dumps(ranked), _now()))
    return {"status": status, "candidates": ranked}


def _more_genres(c: dict[str, Any]) -> list[str]:
    """TMDB often gives a documentary no genre but "Documentary": read its keywords ("nature", "wildlife", "history")."""
    if c.get("provider") != "tmdb" or not tmdb_key():
        return []
    try:
        import categories
        d = _tmdb(f"/movie/{c['id']}", append_to_response="keywords")
        words = [k.get("name") or "" for k in ((d.get("keywords") or {}).get("keywords") or [])]
        return categories.from_labels(words + [g.get("name") or "" for g in d.get("genres") or []])[:4]
    except Exception:
        return []


def use_film(item_id: int, c: dict[str, Any], by_user: bool = True) -> dict[str, Any]:
    if not c.get("genres"):
        c = dict(c, genres=_more_genres(c))
    poster = _save_poster(f"film-{c['provider']}-{c['id']}", c.get("poster_url"))
    with _conn() as conn:
        conn.execute("""INSERT INTO video_films(item_id, status, provider_id, title, year, genres, summary, poster_file, link,
                          candidates, by_user, checked_at) VALUES(?, 'matched', ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                        ON CONFLICT(item_id) DO UPDATE SET status = 'matched', provider_id = excluded.provider_id,
                          title = excluded.title, year = excluded.year, genres = excluded.genres, summary = excluded.summary,
                          poster_file = COALESCE(excluded.poster_file, video_films.poster_file), link = excluded.link,
                          candidates = NULL, by_user = excluded.by_user, checked_at = excluded.checked_at""",
                     (item_id, c["id"], c.get("title"), c.get("year"), json.dumps(c.get("genres") or []), c.get("summary"),
                      poster, c.get("link"), 1 if by_user else 0, _now()))
    apply_film(item_id)
    if c.get("documentary"):
        try:
            import media_enrich
            media_enrich.mark_documentary(item_id)
        except Exception:
            log.exception("marking a documentary failed")
    refresh_art()
    return {"status": "matched", "title": c.get("title")}


def apply_film(item_id: int) -> None:
    with _conn() as conn:
        f = conn.execute("SELECT * FROM video_films WHERE item_id = ? AND status = 'matched'", (item_id,)).fetchone()
        r = conn.execute("SELECT * FROM media_items WHERE id = ?", (item_id,)).fetchone()
        if not f or not r or r["user_locked"]:
            return
        upd: dict[str, Any] = {}
        if f["title"] and r["title"] != f["title"]:
            upd["title"] = f["title"]
        if f["year"] and r["year"] != f["year"]:
            upd["year"] = f["year"]
        if r["type"] == "Other video":
            upd["type"] = "Film"
        g = json.loads(r["genres"] or "[]")
        merged = g + [x for x in json.loads(f["genres"] or "[]") if x not in g]
        if merged != g:
            upd["genres"] = json.dumps(merged[:6])
        if upd:
            conn.execute(f"UPDATE media_items SET {', '.join(k + ' = ?' for k in upd)} WHERE id = ?", list(upd.values()) + [item_id])
            it = dict(r); it.update(upd)
            media_hub._fts_put(conn, item_id, it)


# ---------------------------------------------------------------- pictures for the library

def refresh_art() -> None:
    """Tell the library which shows and films have posters, so their cards use them."""
    with _conn() as conn:
        shows = {r["name"]: f"/api/video/poster/show/{urllib.parse.quote(r['name'], safe='')}"
                 for r in conn.execute("SELECT name FROM video_shows WHERE status = 'matched' AND poster_file IS NOT NULL")}
        films = {r["item_id"]: f"/api/video/poster/film/{r['item_id']}"
                 for r in conn.execute("SELECT item_id FROM video_films WHERE status = 'matched' AND poster_file IS NOT NULL")}
    media_hub.SHOW_ART.clear(); media_hub.SHOW_ART.update(shows)
    media_hub.ITEM_ART.clear(); media_hub.ITEM_ART.update(films)


def after_scan(*_a: Any, **_k: Any) -> None:
    """A rescan puts folder names back: map them to their matched shows again."""
    try:
        with _conn() as conn:
            names = [r[0] for r in conn.execute("SELECT name FROM video_shows WHERE status = 'matched'")]
            films = [r[0] for r in conn.execute("SELECT item_id FROM video_films WHERE status = 'matched'")]
        for n in names:
            apply_show(n)
        for i in films:
            apply_film(i)
    except Exception:
        log.exception("re-applying show details failed")
    _wake.set()


# ---------------------------------------------------------------- background

def recheck_films(limit: int = BATCH) -> dict[str, int]:
    """Fewer questions: films that are waiting for a check are ranked again (a clear match is used without
    asking), films looked up before a TMDB key was added are looked up again on TMDB, and matched films
    with no genres get them from TMDB's keywords. Your own choices are never changed."""
    done = {"auto": 0, "again": 0, "genres": 0}
    with _conn() as conn:
        rows = conn.execute("""SELECT f.item_id, f.candidates, m.title, m.year FROM video_films f JOIN media_items m ON m.id = f.item_id
                               WHERE f.status = 'pending' AND f.by_user = 0 AND m.missing = 0""").fetchall()
    for r in rows:
        cands = json.loads(r["candidates"] or "[]")
        ranked = _rank(r["title"], cands, r["year"])
        if _auto_ok(ranked, r["year"]):
            try:
                use_film(r["item_id"], ranked[0], by_user=False)
                done["auto"] += 1
            except Exception as e:
                log.info("using a film match failed for %r: %s", r["title"], e)
    if not tmdb_key():
        return done
    if _setting("film_recheck_tmdb") != "1":
        with _conn() as conn:
            stale = [r["item_id"] for r in conn.execute(
                "SELECT item_id, candidates FROM video_films WHERE by_user = 0 AND status IN ('pending', 'none')")
                if '"tmdb"' not in (r["candidates"] or "")]
            for i in stale:  # looked up on Wikidata only: forget, so they are looked up again on TMDB
                conn.execute("DELETE FROM video_films WHERE item_id = ?", (i,))
        _set_setting("film_recheck_tmdb", "1")
        done["again"] = len(stale)
    with _conn() as conn:
        bare = conn.execute("""SELECT f.item_id, f.provider_id FROM video_films f JOIN media_items m ON m.id = f.item_id
                               WHERE f.status = 'matched' AND (f.genres IS NULL OR f.genres = '[]') AND f.provider_id GLOB '[0-9]*'
                               AND m.user_locked = 0 AND f.item_id NOT IN (SELECT CAST(substr(key, 12) AS INTEGER) FROM cat_enrich WHERE key GLOB 'filmgenres:*')
                               LIMIT ?""", (limit,)).fetchall()
    for r in bare:
        g = _more_genres({"provider": "tmdb", "id": r["provider_id"]})
        with _conn() as conn:
            if g:
                conn.execute("UPDATE video_films SET genres = ? WHERE item_id = ?", (json.dumps(g), r["item_id"]))
            conn.execute("""INSERT INTO cat_enrich(key, state, data, checked_at) VALUES(?, ?, NULL, ?)
                            ON CONFLICT(key) DO UPDATE SET state = excluded.state, checked_at = excluded.checked_at""",
                         (f"filmgenres:{r['item_id']}", "done" if g else "none", _now()))
        if g:
            apply_film(r["item_id"])
            done["genres"] += 1
    return done


def run_once(limit: int = BATCH) -> dict[str, int]:
    done = {"shows": 0, "films": 0}
    if not online():
        return done
    try:
        done.update(recheck_films(limit))
    except Exception:
        log.exception("re-checking films failed")
    with _conn() as conn:
        known = {r[0] for r in conn.execute("SELECT name FROM video_shows")}
        aliased = {r[0] for r in conn.execute("SELECT alias FROM video_aliases")}
    for name in show_names():
        if done["shows"] >= limit:
            break
        if name in known or name in aliased:
            continue
        try:
            lookup_show(name)
        except Exception as e:
            log.info("show lookup failed for %r: %s", name, e)
        done["shows"] += 1
    if True:  # TMDB with a key, otherwise Wikidata
        for f in film_items()[:limit]:
            try:
                lookup_film(f["id"])
            except Exception as e:
                log.info("film lookup failed for %r: %s", f["title"], e)
            done["films"] += 1
    return done


def _counts() -> dict[str, int]:
    with _conn() as conn:
        c = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM video_shows GROUP BY status")}
        f = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM video_films GROUP BY status")}
    return {"shows_matched": c.get("matched", 0), "shows_pending": c.get("pending", 0), "shows_none": c.get("none", 0),
            "films_matched": f.get("matched", 0), "films_pending": f.get("pending", 0)}


def _loop() -> None:
    time.sleep(8)
    while True:
        STATE["running"] = True
        try:
            run_once()
            STATE["last_error"] = None
        except Exception as e:
            STATE["last_error"] = str(e)
            log.exception("video details run failed")
        STATE["running"] = False
        STATE["last_run"] = _now()
        try:  # a backlog of films to look up: carry on in a few minutes
            backlog = bool(film_items())
        except Exception:
            backlog = False
        _wake.wait(180 if backlog else SCOUT_MINUTES * 60)
        _wake.clear()


def start_background() -> None:
    ensure_schema()
    refresh_art()
    if after_scan not in media_hub.AFTER_SCAN:
        media_hub.AFTER_SCAN.append(after_scan)
    try:
        media_hub.tidy_shows()  # existing libraries: merge show spellings and "Season N" folders now
    except Exception:
        log.exception("tidying show names failed")
    after_scan()
    threading.Thread(target=_loop, name="medialab-video-details", daemon=True).start()


# ---------------------------------------------------------------- API

def _row_out(r: Any) -> dict[str, Any]:
    d = dict(r)
    d["genres"] = json.loads(d.get("genres") or "[]")
    d["candidates"] = json.loads(d.get("candidates") or "[]")
    return d


@router.get("/settings")
def get_settings():
    return {"online": online(), "tmdb": bool(tmdb_key()), "state": STATE, "counts": _counts()}


class VideoSettings(BaseModel):
    online: bool | None = None
    tmdb_key: str | None = Field(default=None, max_length=400)


@router.post("/settings")
def save_settings(body: VideoSettings):
    if body.online is not None:
        _set_setting("video_online", "1" if body.online else "0")
    if body.tmdb_key is not None:
        _set_setting("tmdb_key", body.tmdb_key.strip())
        _TMDB_GENRES.clear()
    _wake.set()
    return get_settings()


@router.post("/refresh")
def refresh_now():
    _wake.set()
    return {"ok": True}


@router.get("/pending")
def pending():
    with _conn() as conn:
        shows = [_row_out(r) for r in conn.execute("SELECT * FROM video_shows WHERE status = 'pending' ORDER BY name")]
        films = [_row_out(r) | {"item_title": t} for r, t in (
            (r, r["mt"]) for r in conn.execute(
                "SELECT f.*, m.title AS mt FROM video_films f JOIN media_items m ON m.id = f.item_id WHERE f.status = 'pending'"))]
    return {"shows": shows, "films": films}


@router.get("/show")
def show_info(name: str = Query(..., max_length=200)):
    ensure_schema()
    with _conn() as conn:
        r = conn.execute("SELECT * FROM video_shows WHERE name = ?", (name,)).fetchone()
        if not r:
            a = conn.execute("SELECT name FROM video_aliases WHERE alias = ?", (name,)).fetchone()
            r = conn.execute("SELECT * FROM video_shows WHERE name = ?", (a[0],)).fetchone() if a else None
    if not r:
        return {"name": name, "status": "unchecked", "candidates": [], "online": online()}
    d = _row_out(r)
    d["poster_url"] = media_hub.SHOW_ART.get(d["name"])
    d["online"] = online()
    return d


class ShowPick(BaseModel):
    name: str = Field(..., max_length=200)
    candidate: dict[str, Any] | None = None
    none: bool = False
    search: str | None = Field(default=None, max_length=200)


@router.post("/show")
def pick_show(body: ShowPick):
    """Pick one of the options, say none fit, or search again with other words."""
    ensure_schema()
    if body.search is not None:
        with _conn() as conn:
            year = _show_year(conn, body.name)
        ranked = _rank(body.search or body.name, search_shows(body.search or body.name), year)
        with _conn() as conn:
            conn.execute("""INSERT INTO video_shows(name, status, candidates, checked_at) VALUES(?, 'pending', ?, ?)
                            ON CONFLICT(name) DO UPDATE SET candidates = excluded.candidates, checked_at = excluded.checked_at,
                            status = CASE WHEN video_shows.status = 'matched' THEN 'matched' ELSE 'pending' END""",
                         (body.name, json.dumps(ranked), _now()))
        return {"candidates": ranked}
    if body.none:
        with _conn() as conn:
            conn.execute("""INSERT INTO video_shows(name, status, by_user, checked_at) VALUES(?, 'skipped', 1, ?)
                            ON CONFLICT(name) DO UPDATE SET status = 'skipped', by_user = 1, candidates = NULL""", (body.name, _now()))
        refresh_art()
        return {"status": "skipped"}
    c = body.candidate or {}
    if c.get("provider") not in ("tvmaze", "tmdb") or not c.get("id"):
        raise HTTPException(status_code=400, detail="Pick one of the options.")
    return use_show(body.name, c, by_user=True)


class FilmPick(BaseModel):
    item_id: int
    candidate: dict[str, Any] | None = None
    none: bool = False
    search: str | None = Field(default=None, max_length=200)


@router.get("/film/{item_id}")
def film_info(item_id: int):
    ensure_schema()
    with _conn() as conn:
        r = conn.execute("SELECT * FROM video_films WHERE item_id = ?", (item_id,)).fetchone()
    d = _row_out(r) if r else {"item_id": item_id, "status": "unchecked", "candidates": []}
    d["tmdb"] = bool(tmdb_key())
    return d


@router.post("/film")
def pick_film(body: FilmPick):
    if body.search is not None:
        with _conn() as conn:
            r = conn.execute("SELECT title, year FROM media_items WHERE id = ?", (body.item_id,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Item not found.")
        ranked = _rank(body.search or r["title"], search_films(body.search or r["title"]), r["year"])
        with _conn() as conn:
            conn.execute("""INSERT INTO video_films(item_id, status, candidates, checked_at) VALUES(?, 'pending', ?, ?)
                            ON CONFLICT(item_id) DO UPDATE SET candidates = excluded.candidates, checked_at = excluded.checked_at,
                            status = CASE WHEN video_films.status = 'matched' THEN 'matched' ELSE 'pending' END""",
                         (body.item_id, json.dumps(ranked), _now()))
        return {"candidates": ranked}
    if body.none:
        with _conn() as conn:
            conn.execute("""INSERT INTO video_films(item_id, status, by_user, checked_at) VALUES(?, 'skipped', 1, ?)
                            ON CONFLICT(item_id) DO UPDATE SET status = 'skipped', by_user = 1, candidates = NULL""", (body.item_id, _now()))
        return {"status": "skipped"}
    c = body.candidate or {}
    if not c.get("id"):
        raise HTTPException(status_code=400, detail="Pick one of the options.")
    c["provider"] = "wikidata" if str(c.get("id")).startswith("Q") else "tmdb"
    return use_film(body.item_id, c, by_user=True)


@router.get("/poster/show/{name:path}")
def show_poster(name: str):
    with _conn() as conn:
        r = conn.execute("SELECT poster_file FROM video_shows WHERE name = ?", (name,)).fetchone()
    p = POSTERS / (r[0] if r and r[0] else "-")
    if not r or not r[0] or not p.is_file():
        raise HTTPException(status_code=404, detail="No poster.")
    return FileResponse(p, headers={"Cache-Control": "private, max-age=86400"})


@router.get("/poster/film/{item_id}")
def film_poster(item_id: int):
    with _conn() as conn:
        r = conn.execute("SELECT poster_file FROM video_films WHERE item_id = ?", (item_id,)).fetchone()
    p = POSTERS / (r[0] if r and r[0] else "-")
    if not r or not r[0] or not p.is_file():
        raise HTTPException(status_code=404, detail="No poster.")
    return FileResponse(p, headers={"Cache-Control": "private, max-age=86400"})
