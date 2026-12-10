"""
MediaLab music: where missing album details and artwork come from.

Free, no account needed (on by default):
  MusicBrainz + Cover Art Archive   the open music database; best for exact editions and release dates
  iTunes Search                     big catalogue, sharp 1200px covers, release dates, genre
  Deezer                            big catalogue, 1000px covers, release dates, genres
Optional, with your own free key (Settings → Music):
  Discogs (personal token)          the deepest catalogue for vinyl, CDs, compilations and rarities
  Last.fm (API key)                 covers and listener tags as genres
  AcoustID (application key)        identifies songs by how they sound, for files with no tags at all;
                                    needs fpcalc (Chromaprint) on the computer

Only album and artist names (or, for AcoustID, a sound fingerprint) are sent. Nothing about you.
Used by music_hub.py.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

USER_AGENT = "MediaLab/1.0 ( " + (os.getenv("MEDIALAB_CONTACT") or "personal home media library") + " )"
URLS = {
    "musicbrainz": os.getenv("MEDIALAB_MUSICBRAINZ_URL", "https://musicbrainz.org/ws/2"),
    "coverart": os.getenv("MEDIALAB_COVERART_URL", "https://coverartarchive.org"),
    "itunes": os.getenv("MEDIALAB_ITUNES_URL", "https://itunes.apple.com"),
    "deezer": os.getenv("MEDIALAB_DEEZER_URL", "https://api.deezer.com"),
    "discogs": os.getenv("MEDIALAB_DISCOGS_URL", "https://api.discogs.com"),
    "lastfm": os.getenv("MEDIALAB_LASTFM_URL", "https://ws.audioscrobbler.com/2.0/"),
    "acoustid": os.getenv("MEDIALAB_ACOUSTID_URL", "https://api.acoustid.org/v2/lookup"),
}
# seconds between calls to the same service (MusicBrainz asks for one a second)
GAP = {"musicbrainz": 1.1, "coverart": 0.3, "itunes": 1.0, "deezer": 0.25, "discogs": 1.1, "lastfm": 0.25, "acoustid": 0.4}
SOURCES = {
    "musicbrainz": {"label": "MusicBrainz + Cover Art Archive", "needs": None},
    "itunes": {"label": "iTunes / Apple Music", "needs": None},
    "deezer": {"label": "Deezer", "needs": None},
    "discogs": {"label": "Discogs", "needs": "discogs_token"},
    "lastfm": {"label": "Last.fm", "needs": "lastfm_key"},
}
_last: dict[str, float] = {}
_lock = threading.Lock()


def _get(service: str, url: str, binary: bool = False, headers: dict[str, str] | None = None, timeout: float = 20) -> Any:
    with _lock:
        wait = GAP.get(service, 0.5) - (time.monotonic() - _last.get(service, 0.0))
        if wait > 0:
            time.sleep(wait)
        _last[service] = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                data = res.read()
            break
        except urllib.error.HTTPError as e:
            # 503 (MusicBrainz) and 429 mean "slow down": wait, slow this service a little, and try again
            if e.code not in (429, 503) or attempt == 3:
                raise
            try:
                after = float(e.headers.get("Retry-After") or 0)
            except (TypeError, ValueError):
                after = 0
            with _lock:
                GAP[service] = min(GAP.get(service, 0.5) * 1.5, 5.0)
            time.sleep(max(after, 2 ** (attempt + 1)))
            with _lock:
                _last[service] = time.monotonic()
    return data if binary else json.loads(data.decode("utf-8"))


def download(url: str) -> bytes:
    host = urllib.parse.urlparse(url).hostname or ""
    service = next((k for k, v in URLS.items() if host and host in v), "coverart")
    return _get(service, url, binary=True, timeout=30)


# ---------------------------------------------------------------- matching

def norm(s: str | None) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\s*[\(\[][^\)\]]*(?:edition|remaster|deluxe|expanded|anniversary|version|bonus)[^\)\]]*[\)\]]", "", s)
    s = re.sub(r"^the\s+", "", s).replace("&", "and")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def score(want_album: str, want_artist: str, c: dict[str, Any], track_count: int | None = None) -> float:
    """0–100: how sure we are a candidate is the album we have."""
    a, b = norm(want_album), norm(c.get("title"))
    if not a or not b:
        return 0.0
    s = 60.0 if a == b else 45.0 if (a in b or b in a) else 0.0
    if not s:
        return 0.0
    wa, ca = norm(want_artist), norm(c.get("artist"))
    if not wa or wa == "various artists":
        s += 20 if (not ca or "various" in ca) else 10
    elif wa == ca:
        s += 35
    elif wa in ca or ca in wa:
        s += 25
    else:
        s -= 30
    if track_count and c.get("track_count"):
        s -= min(15, abs(int(c["track_count"]) - track_count) * 2)
    return max(0.0, min(100.0, s))


def _year(date: Any) -> int | None:
    m = re.search(r"(1[89]\d{2}|20\d{2})", str(date or ""))
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------- providers: each returns candidates

def _lucene(s: str) -> str:
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", s)


def search_musicbrainz(artist: str, album: str, keys: dict[str, str]) -> list[dict[str, Any]]:
    q = f'release:"{_lucene(album)}"' + (f' AND artist:"{_lucene(artist)}"' if artist and artist != "Various Artists" else "")
    res = _get("musicbrainz", f"{URLS['musicbrainz']}/release/?query={urllib.parse.quote(q)}&fmt=json&limit=8")
    out, seen = [], set()
    for r in res.get("releases") or []:
        if float(r.get("score") or 0) < 70:
            continue
        grp = (r.get("release-group") or {}).get("id")
        if grp in seen:
            continue
        seen.add(grp)
        credit = "".join(c.get("name", "") + c.get("joinphrase", "") for c in r.get("artist-credit") or [])
        out.append({"source": "musicbrainz", "id": r["id"], "group_id": grp, "title": r.get("title"), "artist": credit,
                    "date": r.get("date"), "year": _year(r.get("date")), "track_count": r.get("track-count"),
                    "genres": [], "status": r.get("status"),
                    "cover_url": f"{URLS['coverart']}/release/{r['id']}/front-1200",
                    "cover_fallback": f"{URLS['coverart']}/release-group/{grp}/front-1200" if grp else None,
                    "thumb_url": f"{URLS['coverart']}/release/{r['id']}/front-250",
                    "link": f"https://musicbrainz.org/release/{r['id']}"})
    return out


def musicbrainz_group_details(group_id: str) -> dict[str, Any]:
    g = _get("musicbrainz", f"{URLS['musicbrainz']}/release-group/{group_id}?inc=genres&fmt=json")
    gen = [x["name"].title() for x in sorted(g.get("genres") or [], key=lambda x: -int(x.get("count") or 0))][:3]
    return {"date": g.get("first-release-date"), "year": _year(g.get("first-release-date")), "genres": gen}


def search_itunes(artist: str, album: str, keys: dict[str, str]) -> list[dict[str, Any]]:
    term = f"{artist} {album}" if artist and artist != "Various Artists" else album
    res = _get("itunes", f"{URLS['itunes']}/search?" + urllib.parse.urlencode(
        {"term": term, "entity": "album", "media": "music", "limit": 10}))
    out = []
    for r in res.get("results") or []:
        art = r.get("artworkUrl100") or ""
        out.append({"source": "itunes", "id": str(r.get("collectionId")), "title": r.get("collectionName"),
                    "artist": r.get("artistName"), "date": (r.get("releaseDate") or "")[:10], "year": _year(r.get("releaseDate")),
                    "track_count": r.get("trackCount"), "genres": [r["primaryGenreName"]] if r.get("primaryGenreName") else [],
                    "cover_url": re.sub(r"/\d+x\d+bb\.", "/1200x1200bb.", art) if art else None,
                    "thumb_url": re.sub(r"/\d+x\d+bb\.", "/300x300bb.", art) if art else None,
                    "link": r.get("collectionViewUrl")})
    return out


def search_deezer(artist: str, album: str, keys: dict[str, str]) -> list[dict[str, Any]]:
    q = f'artist:"{artist}" album:"{album}"' if artist and artist != "Various Artists" else f'album:"{album}"'
    res = _get("deezer", f"{URLS['deezer']}/search/album?" + urllib.parse.urlencode({"q": q, "limit": 8}))
    out = []
    for r in (res.get("data") or [])[:8]:
        out.append({"source": "deezer", "id": str(r.get("id")), "title": r.get("title"),
                    "artist": (r.get("artist") or {}).get("name"), "track_count": r.get("nb_tracks"),
                    "date": None, "year": None, "genres": [],
                    "cover_url": r.get("cover_xl") or r.get("cover_big"), "thumb_url": r.get("cover_medium"),
                    "link": r.get("link")})
    return out


def deezer_details(album_id: str) -> dict[str, Any]:
    r = _get("deezer", f"{URLS['deezer']}/album/{album_id}")
    return {"date": r.get("release_date"), "year": _year(r.get("release_date")),
            "genres": [g["name"] for g in ((r.get("genres") or {}).get("data") or [])][:3]}


def search_discogs(artist: str, album: str, keys: dict[str, str]) -> list[dict[str, Any]]:
    token = keys.get("discogs_token")
    if not token:
        return []
    params = {"type": "master", "release_title": album, "per_page": 8}
    if artist and artist != "Various Artists":
        params["artist"] = artist
    res = _get("discogs", f"{URLS['discogs']}/database/search?" + urllib.parse.urlencode(params),
               headers={"Authorization": f"Discogs token={token}"})
    out = []
    for r in res.get("results") or []:
        art, _, title = (r.get("title") or "").partition(" - ")
        out.append({"source": "discogs", "id": str(r.get("id")), "title": title or r.get("title"), "artist": re.sub(r"\s*\(\d+\)$", "", art),
                    "year": _year(r.get("year")), "date": r.get("year"), "track_count": None,
                    "genres": (r.get("style") or r.get("genre") or [])[:3],
                    "cover_url": r.get("cover_image"), "thumb_url": r.get("thumb") or r.get("cover_image"),
                    "link": f"https://www.discogs.com{r['uri']}" if r.get("uri") else None})
    return out


def search_lastfm(artist: str, album: str, keys: dict[str, str]) -> list[dict[str, Any]]:
    key = keys.get("lastfm_key")
    if not key or not artist or artist == "Various Artists":
        return []
    try:
        res = _get("lastfm", URLS["lastfm"] + "?" + urllib.parse.urlencode(
            {"method": "album.getinfo", "api_key": key, "artist": artist, "album": album, "autocorrect": 1, "format": "json"}))
    except urllib.error.HTTPError:
        return []
    a = res.get("album") or {}
    if not a:
        return []
    imgs = {i.get("size"): i.get("#text") for i in a.get("image") or [] if i.get("#text")}
    tags = (a.get("tags") or {}).get("tag") or []
    if isinstance(tags, dict):
        tags = [tags]
    tracks = ((a.get("tracks") or {}).get("track")) or []
    return [{"source": "lastfm", "id": a.get("mbid") or a.get("url"), "title": a.get("name"), "artist": a.get("artist"),
             "year": None, "date": None, "track_count": len(tracks) if isinstance(tracks, list) else None,
             "genres": [t["name"].title() for t in tags if t.get("name")][:3],
             "cover_url": imgs.get("mega") or imgs.get("extralarge"), "thumb_url": imgs.get("large") or imgs.get("extralarge"),
             "link": a.get("url")}]


PROVIDERS = {"musicbrainz": search_musicbrainz, "itunes": search_itunes, "deezer": search_deezer,
             "discogs": search_discogs, "lastfm": search_lastfm}


def candidates(artist: str, album: str, keys: dict[str, str], enabled: list[str], track_count: int | None = None,
               want_cover: bool = True) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Ask every enabled source; return candidates best first, and any errors by source."""
    found, errors = [], {}
    for name in enabled:
        fn = PROVIDERS.get(name)
        if not fn:
            continue
        try:
            for c in fn(artist, album, keys):
                c["score"] = round(score(album, artist, c, track_count), 1)
                if c["score"] >= 50 and (c.get("cover_url") or not want_cover):
                    found.append(c)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            errors[name] = f"{type(e).__name__}: {str(e)[:120]}"
    order = {n: i for i, n in enumerate(enabled)}
    found.sort(key=lambda c: (-c["score"], order.get(c["source"], 9)))
    return found, errors


def details(c: dict[str, Any]) -> dict[str, Any]:
    """Fill year/date/genres for a candidate where its search result didn't carry them."""
    try:
        if c["source"] == "musicbrainz" and c.get("group_id"):
            d = musicbrainz_group_details(c["group_id"])
            c.update({k: v for k, v in d.items() if v})
        elif c["source"] == "deezer" and not c.get("year"):
            c.update({k: v for k, v in deezer_details(c["id"]).items() if v})
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        pass
    return c


def fetch_cover(c: dict[str, Any]) -> bytes | None:
    for url in (c.get("cover_url"), c.get("cover_fallback")):
        if not url:
            continue
        try:
            data = download(url)
            if len(data) > 200:
                return data
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    return None


# ---------------------------------------------------------------- AcoustID: name songs that have no tags

def fpcalc_path() -> str | None:
    here = Path(__file__).resolve().parent
    for p in (os.getenv("MEDIALAB_FPCALC"), str(here / "fpcalc.exe"), str(here / "fpcalc"), shutil.which("fpcalc")):
        if p and Path(p).is_file():
            return p
    return None


def fingerprint(path: Path) -> tuple[int, str] | None:
    exe = fpcalc_path()
    if not exe:
        return None
    try:
        res = subprocess.run([exe, "-json", str(path)], capture_output=True, text=True, timeout=60,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        d = json.loads(res.stdout or "{}")
        return int(round(float(d["duration"]))), d["fingerprint"]
    except Exception:
        return None


def acoustid_identify(path: Path, key: str) -> dict[str, Any] | None:
    """Best guess at artist / title / album for a file, from its sound. None when unsure."""
    fp = fingerprint(path)
    if not fp or not key:
        return None
    dur, f = fp
    body = urllib.parse.urlencode({"client": key, "meta": "recordings releasegroups compress",
                                   "duration": dur, "fingerprint": f}).encode()
    with _lock:
        wait = GAP["acoustid"] - (time.monotonic() - _last.get("acoustid", 0.0))
        if wait > 0:
            time.sleep(wait)
        _last["acoustid"] = time.monotonic()
    req = urllib.request.Request(URLS["acoustid"], data=body, headers={"User-Agent": USER_AGENT,
                                 "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as res:
        d = json.loads(res.read().decode("utf-8"))
    if d.get("status") != "ok":
        raise ValueError((d.get("error") or {}).get("message") or "AcoustID error")
    best = None
    for r in d.get("results") or []:
        if float(r.get("score") or 0) < 0.8:
            continue
        for rec in r.get("recordings") or []:
            if not rec.get("title"):
                continue
            groups = rec.get("releasegroups") or []
            album = next((g for g in groups if (g.get("type") or "").lower() == "album" and not g.get("secondarytypes")), None) \
                or (groups[0] if groups else None)
            artist = "".join(a.get("name", "") + a.get("joinphrase", "") for a in rec.get("artists") or [])
            cand = {"score": float(r["score"]), "title": rec["title"], "artist": artist or None,
                    "album": album.get("title") if album else None,
                    "album_artist": "".join(a.get("name", "") + a.get("joinphrase", "") for a in (album or {}).get("artists") or []) or artist or None,
                    "recording_id": rec.get("id")}
            if not best or cand["score"] > best["score"] or (cand["album"] and not best["album"]):
                best = cand
        if best:
            break
    return best
