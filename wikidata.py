"""
MediaLab: film and TV details from Wikidata (free, no account, no key).

Used when there is no TMDB key: films and one-off documentaries get their proper title, year, genres
and a one-line description. Shows already matched on TVmaze get their genres from Wikidata too,
found by the show's IMDb number, so there is no guessing by name.

Only titles (or an IMDb number) are sent. Calls are paced like the other online lookups.
Used by video_meta.py and media_enrich.py.
"""

from __future__ import annotations

import logging
import os
import re
import urllib.parse
from typing import Any

import music_sources as ms

log = logging.getLogger("medialab.wikidata")

ms.URLS.setdefault("wikidata", os.getenv("MEDIALAB_WIKIDATA_URL", "https://www.wikidata.org/w/api.php"))
ms.GAP.setdefault("wikidata", 0.5)

# what counts as a film on Wikidata: film, documentary film, animated feature, television film, short film
FILM_CLASSES = ["Q11424", "Q93204", "Q202866", "Q506240", "Q24862", "Q24869", "Q229390"]
DOC_CLASSES = {"Q93204"}

_LABELS: dict[str, str] = {}  # Wikidata id -> English label, kept for the session


def _api(**params: Any) -> Any:
    params.setdefault("format", "json")
    return ms._get("wikidata", ms.URLS["wikidata"] + "?" + urllib.parse.urlencode(params))


def _search(text: str, limit: int = 8) -> list[str]:
    res = _api(action="query", list="search", srsearch=text, srlimit=limit)
    return [r["title"] for r in (res.get("query") or {}).get("search") or [] if re.fullmatch(r"Q\d+", r.get("title") or "")]


def _entities(ids: list[str], props: str = "labels|descriptions|claims") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for i in range(0, len(ids), 40):
        res = _api(action="wbgetentities", ids="|".join(ids[i:i + 40]), props=props, languages="en")
        out.update(res.get("entities") or {})
    return out


def labels(ids: list[str]) -> dict[str, str]:
    need = [i for i in dict.fromkeys(ids) if i not in _LABELS]
    if need:
        try:
            for q, e in _entities(need, "labels").items():
                _LABELS[q] = ((e.get("labels") or {}).get("en") or {}).get("value") or ""
        except Exception as e:
            log.info("Wikidata labels failed: %s", e)
    return {i: _LABELS.get(i, "") for i in ids}


def _claim_ids(e: dict[str, Any], prop: str) -> list[str]:
    out = []
    for c in (e.get("claims") or {}).get(prop) or []:
        v = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
        if isinstance(v, dict) and v.get("id"):
            out.append(v["id"])
    return out


def _claim_year(e: dict[str, Any], *props: str) -> int | None:
    years = []
    for prop in props:
        for c in (e.get("claims") or {}).get(prop) or []:
            v = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
            if isinstance(v, dict):
                m = re.match(r"[+-]?(\d{4})", str(v.get("time") or ""))
                if m:
                    years.append(int(m.group(1)))
    return min(years) if years else None


def _label(e: dict[str, Any]) -> str:
    return ((e.get("labels") or {}).get("en") or {}).get("value") or ""


def _desc(e: dict[str, Any]) -> str:
    return ((e.get("descriptions") or {}).get("en") or {}).get("value") or ""


def describe(e: dict[str, Any]) -> dict[str, Any]:
    """An entity as genre words: its genres (P136) and what it is (P31), in English."""
    gids, cids = _claim_ids(e, "P136"), _claim_ids(e, "P31")
    names = labels(gids + cids)
    import categories
    words = [names.get(g, "") for g in gids] + [names.get(c, "") for c in cids]
    genres = categories.from_labels(words + [_desc(e)])
    doc = bool(DOC_CLASSES & set(cids)) or any("documentary" in (w or "").lower() for w in words)
    return {"genres": genres, "documentary": doc, "genre_labels": [names.get(g, "") for g in gids if names.get(g)]}


def search_films(q: str, year: int | None = None) -> list[dict[str, Any]]:
    """Films and one-off documentaries called q, as candidates in video_meta's shape."""
    q = re.sub(r"[\"|]", " ", q or "").strip()
    if not q:
        return []
    classes = "|".join(f"P31={c}" for c in FILM_CLASSES)
    try:
        ids = _search(f"{q} haswbstatement:{classes}")
        if not ids and year:
            ids = _search(f"{q} {year} haswbstatement:{classes}")
        ents = _entities(ids) if ids else {}
    except Exception as e:  # not reachable: say so, so the film is tried again later instead of marked "not found"
        log.info("Wikidata film search failed for %r: %s", q, e)
        raise
    out = []
    for qid in ids:
        e = ents.get(qid) or {}
        title = _label(e)
        if not title:
            continue
        d = describe(e)
        out.append({"provider": "wikidata", "id": qid, "title": title, "year": _claim_year(e, "P577"),
                    "genres": d["genres"], "documentary": d["documentary"], "summary": _desc(e)[:600],
                    "poster_url": None, "thumb_url": None, "link": f"https://www.wikidata.org/wiki/{qid}"})
    return out


def by_imdb(imdb: str) -> dict[str, Any] | None:
    """The Wikidata entry with this IMDb number (exact: no guessing by name)."""
    if not re.fullmatch(r"tt\d{5,10}", imdb or ""):
        return None
    ids = _search(f"haswbstatement:P345={imdb}", limit=2)
    if len(ids) != 1:
        return None
    e = _entities(ids).get(ids[0]) or {}
    d = describe(e)
    return {"id": ids[0], "title": _label(e), "summary": _desc(e), "year": _claim_year(e, "P580", "P577"), **d}
