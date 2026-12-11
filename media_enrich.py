"""
MediaLab: making categories accurate, in the background.

  - Tidies every genre in the library into one clean list (categories.py), now and after every scan.
  - Shows that weren't found online are tried again with cleaner names: "BBC Lost Land of the Jaguar",
    "ITV Wild Britain with Ray Mears Series", "Cosmos A Space Time Odyssey", "GBBO". A clear match is used;
    a close one waits in the Library's "need a quick check" list as before.
  - Shows matched on TVmaze are read once more for what the search left out: the kind of show
    (documentary, animation, reality), and, through the show's IMDb number, its genres on Wikidata.
    A documentary series becomes the Documentary type; shows with no genres get them.
  - Films and one-off documentaries flagged as documentaries on Wikidata become the Documentary type.

  /api/categories        the vocabulary: families, genres, decades and types with counts; what's still missing
  /api/categories/run    tidy and look again now

Your own edits (anything you changed in the Library) are never touched.
Used by medialab.py.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter

import categories
import media_hub

log = logging.getLogger("medialab.enrich")
router = APIRouter(prefix="/api/categories", tags=["categories"])

SCHEMA = """
CREATE TABLE IF NOT EXISTS cat_enrich (
  key TEXT PRIMARY KEY,      -- retry:<show> | show:<show> | film:<item id>
  state TEXT NOT NULL,       -- done | failed | documentary
  data TEXT, checked_at TEXT
);
"""
EVERY_MINUTES = 20
BATCH = 12
STATE: dict[str, Any] = {"running": False, "last_run": None, "last_error": None, "last": {}}
_wake = threading.Event()

# short names people give folders -> the show's real name
ABBREVIATIONS = {"gbbo": "The Great British Bake Off", "ltww": "Louis Theroux's Weird Weekends",
                 "bgt": "Britain's Got Talent", "qi": "QI", "tgbbo": "The Great British Bake Off",
                 "hignfy": "Have I Got News for You"}
_BROADCASTER = re.compile(r"(?i)^(?:bbc(?:\s*(?:one|two|four|1|2|4|earth))?|itv\d?|pbs|channel\s*[45]|c4|sky(?:\s*\w+)?|netflix|"
                          r"nat\s*geo(?:\s*wild)?|national geographic|discovery|amazon|apple tv\+?|disney\+?)\s*[-:'s]*\s+")
_TAIL = re.compile(r"(?i)\s*[-–]?\s*(?:the\s+)?(?:complete\s+)?(?:series|season|collection|box\s*set|3d|vol(?:ume)?s?\b.*|"
                   r"\[.*\]|\(.*\)|\d+\s*\+\s*\d+)(?:\s*\d{1,2})?\s*$")
_EXTRAS = re.compile(r"(?i)^(?:featurettes?|extras?|specials?|samples?|bonus|trailers?)\b")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _conn():
    c = media_hub._conn()
    c.executescript(SCHEMA)
    return c


def _done(conn, key: str) -> bool:
    return conn.execute("SELECT 1 FROM cat_enrich WHERE key = ?", (key,)).fetchone() is not None


def _mark(conn, key: str, state: str, data: Any = None) -> None:
    conn.execute("INSERT INTO cat_enrich(key, state, data, checked_at) VALUES(?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                 "state = excluded.state, data = excluded.data, checked_at = excluded.checked_at",
                 (key, state, json.dumps(data) if data is not None else None, _now()))


# ---------------------------------------------------------------- show names worth searching for

def name_variants(name: str) -> list[str]:
    return [v for v, _ in _variants(name)]


def _variants(name: str) -> list[tuple[str, bool]]:
    """Cleaner ways to search for a show whose folder name found nothing, cleanest first. The second value says
    the name lost words on the way ("Wild Britain with Ray Mears" -> "Wild Britain"), so a match on it counts less."""
    import media_names
    base = media_names.tidy_show(name) or name
    base = re.sub(r"\s*\[[^\]]*\]?", " ", base)                      # "[Vol 1-6]"
    base = media_names._JUNK_TOKEN.sub(" ", base)                       # 480p DVDRip x265 HEVC 10Bit AC3
    base = re.sub(r"\s+", " ", base).strip()
    found: list[tuple[str, bool]] = []

    def add(s: str | None, lossy: bool = False) -> None:
        s = re.sub(r"\s+", " ", (s or "").replace("_", " ")).strip(" -–:;,.[(")
        if len(s) >= 2 and s.lower() not in [o.lower() for o, _ in found]:
            found.append((s, lossy))

    ab = ABBREVIATIONS.get(base.lower().split(" ")[0]) if base else None
    s = _BROADCASTER.sub("", base)
    t = s
    for _ in range(3):
        t2 = _TAIL.sub("", t)
        if t2 == t:
            break
        t = t2
    if ab:
        add(ab)
    if re.search(r"(?i)\bspace\s*time\b", t):
        add(re.sub(r"(?i)\bspace\s*time\b", "Spacetime", t))
    if ";" in t:
        add(t.replace(";", ":"))
    add(t)
    if " - " in t:
        add(t.split(" - ")[0], True)
    if ";" in t:
        add(t.split(";")[0], True)
    if re.search(r"(?i)\bwith\s+[A-Z]", t):
        add(re.sub(r"(?i)\s+with\s+.*$", "", t), True)
    add(s)
    add(base)
    return found[:5]


def retry_unmatched(limit: int = BATCH) -> int:
    """Shows that TVmaze didn't find under their folder name: try again with the cleaner names above."""
    import video_meta
    if not video_meta.online():
        return 0
    with _conn() as conn:
        live = {r[0] for r in conn.execute("SELECT DISTINCT show FROM media_items WHERE missing = 0 AND kind = 'video' "
                                           "AND show IS NOT NULL AND external_id IS NULL")}
        todo = [r[0] for r in conn.execute("SELECT name FROM video_shows WHERE status = 'none' AND by_user = 0")
                if r[0] in live and not _done(conn, "retry:" + r[0]) and not _EXTRAS.match(r[0])]
    n = 0
    for name in todo[:limit]:
        try:
            res = lookup_with_variants(name)
            with _conn() as conn:
                _mark(conn, "retry:" + name, res.get("status") or "done")
        except Exception as e:
            log.info("retrying %r failed: %s", name, e)
            with _conn() as conn:
                _mark(conn, "retry:" + name, "failed", str(e)[:200])
        n += 1
    return n


def lookup_with_variants(name: str) -> dict[str, Any]:
    """Like video_meta.lookup_show, but searches under each cleaner name and scores against the best of them."""
    import video_meta
    with _conn() as conn:
        year = video_meta._show_year(conn, name)
    m = re.search(r"\b(19[3-9]\d|20[0-4]\d)\b", name)
    if m and not year:
        year = int(m.group(1))
    variants = _variants(name)
    pool: dict[tuple, dict[str, Any]] = {}
    for v, _ in variants[:3]:
        for c in video_meta.search_shows(v):
            pool.setdefault((c["provider"], c["id"]), c)
    cands = list(pool.values())
    for c in cands:
        c["score"] = round(max(video_meta.score(v, c, year) - (10 if lossy else 0) for v, lossy in variants), 1)
    cands.sort(key=lambda c: (-c["score"], c["provider"] != "tvmaze"))
    seen, ranked = set(), []
    for c in cands:
        k = (video_meta.ms.norm(c["title"]), c.get("year"))
        if k not in seen:
            seen.add(k)
            ranked.append(c)
    ranked = ranked[:8]
    if video_meta._clear(ranked):
        return video_meta.use_show(name, ranked[0], by_user=False)
    status = "pending" if ranked and ranked[0]["score"] >= 45 else "none"
    with _conn() as conn:
        conn.execute("""INSERT INTO video_shows(name, status, candidates, checked_at) VALUES(?, ?, ?, ?)
                        ON CONFLICT(name) DO UPDATE SET status = excluded.status, candidates = excluded.candidates,
                        checked_at = excluded.checked_at""", (name, status, json.dumps(ranked), _now()))
    return {"status": status, "candidates": ranked}


# ---------------------------------------------------------------- more about shows already matched

TVMAZE_TYPES = {"animation": "Animation", "reality": "Reality", "game show": "Game show", "talk show": "Talk show",
                "sports": "Sport", "news": None, "variety": None, "documentary": None, "scripted": None, "award show": None}


def enrich_shows(limit: int = BATCH) -> int:
    """TVmaze's kind of show and Wikidata's genres (by IMDb number) for shows matched on TVmaze."""
    import music_sources as ms
    import video_meta
    import wikidata
    if not video_meta.online():
        return 0
    with _conn() as conn:
        todo = [dict(r) for r in conn.execute("SELECT name, provider, provider_id, genres FROM video_shows "
                                              "WHERE status = 'matched' AND provider = 'tvmaze'")
                if not _done(conn, SHOW_KEY + r["name"])]
    n = 0
    for s in todo[:limit]:
        try:
            d = ms._get("tvmaze", f"{ms.URLS['tvmaze']}/shows/{s['provider_id']}")
            kind = (d.get("type") or "").lower()
            old = json.loads(s["genres"] or "[]")
            # worked out afresh from TVmaze (not added to the old list), so a wrong genre from before can go:
            # TVmaze's "Family" used to become Kids, which put The Simpsons among the children's shows
            genres = categories.canon(video_meta._genres(d.get("genres") or []), "video")
            extra = TVMAZE_TYPES.get(kind)
            if extra and extra not in genres:
                genres.append(extra)
            doc = kind == "documentary"
            wd = None
            imdb = (d.get("externals") or {}).get("imdb")
            if imdb:
                try:
                    wd = wikidata.by_imdb(imdb)
                except Exception as e:
                    log.info("Wikidata failed for %s: %s", s["name"], e)
            if wd:
                genres += [g for g in wd["genres"] if g not in genres]
                doc = doc or wd["documentary"]
            genres = genres[:5]
            info = {"tvmaze_type": d.get("type"), "network": ((d.get("network") or d.get("webChannel") or {}).get("name")),
                    "language": d.get("language"), "imdb": imdb, "wikidata": wd and wd["id"],
                    "wikidata_genres": wd and wd["genre_labels"], "documentary": doc}
            network = info["network"] or ""
            if KIDS_CHANNELS.search(network) and "Kids" not in genres:
                genres.append("Kids")  # on a children's channel
            if not d.get("genres") and not wd:
                genres = categories.canon(old + genres, "video")  # nothing new to go on: keep what it had
            tv_genres = [g.lower() for g in d.get("genres") or []]
            if "Kids" in old and "Kids" not in genres and "family" not in tv_genres:
                genres.append("Kids")  # only TVmaze's "Family" made shows wrongly Kids; keep it otherwise
            removed = [g for g in old if g not in genres]
            with _conn() as conn:
                conn.execute("UPDATE video_shows SET genres = ? WHERE name = ?", (json.dumps(genres), s["name"]))
                _mark(conn, SHOW_KEY + s["name"], "documentary" if doc else "done", info)
                _mark(conn, "show:" + s["name"], "documentary" if doc else "done", info)
                if removed:
                    _drop_genres(conn, s["name"], removed)
            video_meta.apply_show(s["name"])
        except Exception as e:
            log.info("show details failed for %r: %s", s["name"], e)
            with _conn() as conn:
                _mark(conn, "show:" + s["name"], "failed", str(e)[:200])
        n += 1
    if n:
        apply_types()
    return n


KIDS_CHANNELS = re.compile(r"(?i)cbeebies|cbbc|citv|nick\s*jr|nickelodeon|disney\s*(?:junior|jr|channel)|pbs\s*kids|cartoonito|"
                           r"cartoon\s*network|boomerang|milkshake|tiny\s*pop|pop\s*kids|baby\s*tv|treehouse|abc\s*kids|kika|"
                           r"netflix\s*kids|tvokids")
KIDS_WORDS = re.compile(r"(?i)cartoon|nursery|disney|pixar|cbeebies|preschool|toddler|bluey|peppa|sesame")
SHOW_KEY = "show2:"  # version 2: genres worked out afresh (see enrich_shows)


def _show_names(conn, name: str) -> list[str]:
    return [name] + [r[0] for r in conn.execute("SELECT alias FROM video_aliases WHERE name = ? AND alias != ?", (name, name))]


def _drop_genres(conn, show: str, genres: list[str]) -> None:
    """Take genres the show no longer has off its episodes (not ones you edited yourself)."""
    names = _show_names(conn, show)
    qs = ",".join("?" * len(names))
    for r in conn.execute(f"SELECT * FROM media_items WHERE show IN ({qs}) AND user_locked = 0", names).fetchall():
        g = json.loads(r["genres"] or "[]")
        strong_kids = bool(KIDS_WORDS.search(r["rel_path"] or ""))  # the folder says it's for kids: that stays
        keep = [x for x in g if x not in genres or (x == "Kids" and strong_kids)]
        if keep != g:
            conn.execute("UPDATE media_items SET genres = ? WHERE id = ?", (json.dumps(keep), r["id"]))
            it = dict(r); it["genres"] = json.dumps(keep)
            media_hub._fts_put(conn, r["id"], it)


def kids_check() -> int:
    """Documentaries, and films with "kids" or "children" in their names ("America's Medicated Kids"), only count as
    for kids when their show is a children's show on TVmaze or the folder says so (cartoons, Disney, Pixar…)."""
    changed = 0
    with _conn() as conn:
        kids_shows: set[str] = set()
        for r in conn.execute("SELECT name, genres FROM video_shows WHERE status = 'matched'"):
            if "Kids" in json.loads(r["genres"] or "[]"):
                kids_shows.update(_show_names(conn, r["name"]))
        for r in conn.execute("SELECT * FROM media_items WHERE kind = 'video' AND user_locked = 0 "
                              "AND genres LIKE '%\"Kids\"%'").fetchall():
            if r["show"] in kids_shows:
                continue
            text = (r["rel_path"] or "").lower()
            if KIDS_WORDS.search(text):
                continue
            about_kids = re.search(r"(?i)\b(kids|children)\b", r["title"] or "")  # a film *about* children
            if r["type"] != "Documentary" and not about_kids:
                continue
            g = [x for x in json.loads(r["genres"] or "[]") if x != "Kids"]
            conn.execute("UPDATE media_items SET genres = ? WHERE id = ?", (json.dumps(g), r["id"]))
            it = dict(r); it["genres"] = json.dumps(g)
            media_hub._fts_put(conn, r["id"], it)
            changed += 1
    return changed


def mark_documentary(item_id: int) -> None:
    """A film that Wikidata says is a documentary."""
    with _conn() as conn:
        _mark(conn, f"film:{item_id}", "documentary")
    apply_types()


def apply_types() -> int:
    """Documentary series and documentary films get the Documentary type (a rescan would put the guess back)."""
    changed = 0
    with _conn() as conn:
        shows = [r[0][5:] for r in conn.execute("SELECT key FROM cat_enrich WHERE key LIKE 'show:%' AND state = 'documentary'")]
        films = [int(r[0][5:]) for r in conn.execute("SELECT key FROM cat_enrich WHERE key LIKE 'film:%' AND state = 'documentary'")]
        names = set(shows)
        if shows:
            qs = ",".join("?" * len(shows))
            names |= {r[0] for r in conn.execute(f"SELECT alias FROM video_aliases WHERE name IN ({qs})", shows)}
        ids = []
        if names:
            qs = ",".join("?" * len(names))
            ids += [r[0] for r in conn.execute(f"SELECT id FROM media_items WHERE show IN ({qs}) AND kind = 'video' AND user_locked = 0 "
                                               f"AND external_id IS NULL AND type IN ('TV series', 'Other video')", list(names))]
        if films:
            qs = ",".join("?" * len(films))
            ids += [r[0] for r in conn.execute(f"SELECT id FROM media_items WHERE id IN ({qs}) AND user_locked = 0 "
                                               f"AND type IN ('Film', 'Other video')", films)]
        for i in ids:
            conn.execute("UPDATE media_items SET type = 'Documentary' WHERE id = ?", (i,))
            media_hub._fts_put(conn, i, dict(conn.execute("SELECT * FROM media_items WHERE id = ?", (i,)).fetchone()))
            changed += 1
    return changed


# ---------------------------------------------------------------- background

def run_once() -> dict[str, Any]:
    done: dict[str, Any] = {}
    done["tidied"] = categories.normalise_all()
    done["types"] = apply_types()
    done["kids_fixed"] = kids_check()
    done["shows_retried"] = retry_unmatched()
    done["shows_enriched"] = enrich_shows()
    if done["shows_retried"] or done["shows_enriched"]:
        done["tidied_after"] = categories.normalise_all()
    return done


def after_scan(*_a: Any, **_k: Any) -> None:
    try:
        categories.normalise_all()
        apply_types()
        kids_check()
    except Exception:
        log.exception("tidying categories after a scan failed")


def _loop() -> None:
    time.sleep(40)  # after video_meta's own first pass
    while True:
        STATE["running"] = True
        try:
            STATE["last"] = run_once()
            STATE["last_error"] = None
        except Exception as e:
            STATE["last_error"] = str(e)
            log.exception("categories run failed")
        STATE["running"] = False
        STATE["last_run"] = _now()
        # keep going quickly while there is a backlog, then settle down
        busy = STATE["last"].get("shows_retried") or STATE["last"].get("shows_enriched")
        _wake.wait(90 if busy else EVERY_MINUTES * 60)
        _wake.clear()


def start_background() -> None:
    with _conn():
        pass
    if after_scan not in media_hub.AFTER_SCAN:
        media_hub.AFTER_SCAN.append(after_scan)
    try:
        categories.normalise_all()
    except Exception:
        log.exception("tidying categories failed")
    threading.Thread(target=_loop, name="medialab-categories", daemon=True).start()


# ---------------------------------------------------------------- API

@router.get("")
def overview(kind: str = ""):
    """Every family, genre, decade and type in the library, with counts; and what is still missing."""
    with _conn() as conn:
        where = "missing = 0" + (" AND kind = ?" if kind in ("video", "audio") else "")
        args = [kind] if kind in ("video", "audio") else []
        rows = conn.execute(f"SELECT kind, type, genres, year FROM media_items WHERE {where}", args).fetchall()
        shows = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM video_shows GROUP BY status")}
        films = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM video_films GROUP BY status")}
    fams: dict[tuple, Counter] = {}
    types, decades, no_genre, no_year = Counter(), Counter(), Counter(), Counter()
    for r in rows:
        k = r["kind"]
        types[(k, r["type"])] += 1
        d = categories.decade_of(r["year"])
        if d:
            decades[(k, d)] += 1
        else:
            no_year[k] += 1
        gs = json.loads(r["genres"] or "[]")
        if not gs:
            no_genre[k] += 1
        for g in gs:
            f = categories.family(g, k) or "Other"
            fams.setdefault((k, f), Counter())[g] += 1
    out: dict[str, Any] = {}
    for k in ("video", "audio"):
        if kind and k != kind:
            continue
        out[k] = {
            "families": sorted([{"name": f, "count": sum(c.values()), "genres": [{"name": g, "count": n} for g, n in c.most_common()]}
                                for (kk, f), c in fams.items() if kk == k], key=lambda x: -x["count"]),
            "decades": [{"decade": d, "name": f"{d}s", "count": n} for (kk, d), n in sorted(decades.items(), reverse=True) if kk == k],
            "types": [{"name": t, "count": n} for (kk, t), n in types.most_common() if kk == k],
            "missing": {"genre": no_genre[k], "year": no_year[k]},
        }
    out["online"] = {"shows": shows, "films": films, "worker": {k: STATE[k] for k in ("running", "last_run", "last_error")}}
    return out


@router.post("/run")
def run_now():
    _wake.set()
    return {"started": True}
