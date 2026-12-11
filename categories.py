"""
MediaLab categories: one clean list of genres, grouped into families, plus decades, so that
everything can be found by genre, family or decade from any search box.

  canon(genres, kind)    spelling variants made one ("Hip Hop", "Hiphop" -> "Hip-Hop"), compound tags split
                         ("Hip-Hop/Rap" -> "Hip-Hop", "Rap"), and junk dropped ("Other", "Misc", record labels)
  family(genre, kind)    the broad family a genre belongs to ("Deep House" -> "Electronic")
  members(name, kind)    every genre in a family, for filters: Genre "Electronic" also finds Deep House
  decade_of(year)        1997 -> 1990
  search_words(item)     words added to the search index: type, decade ("1990s 90s"), year, families,
                         quality, so "90s jazz", "nature 2010s" or "4k film" find things
  normalise_all()        tidies the genres already in the library (tracks and albums); your own edits stay

Nothing here goes online. Used by media_hub.py, music_hub.py, wikidata.py and media_enrich.py.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterable

log = logging.getLogger("medialab.categories")

# ---------------------------------------------------------------- the vocabulary

DROP = {"", "other", "others", "misc", "miscellaneous", "genres", "genre", "genre inconnu", "none", "unknown",
        "default", "various", "general", "unclassifiable", "n/a", "na", "japan",
        # record labels and radio shows that turn up in genre tags
        "tru thoughts", "ninja tune", "boiler room", "the broadest beats", "brownswood", "warp", "stones throw"}

# lower-case spelling -> the one name (a list splits it into several)
MUSIC_SYNONYMS: dict[str, Any] = {
    "hip hop": "Hip-Hop", "hiphop": "Hip-Hop", "hip-hop": "Hip-Hop", "hip-hop/rap": ["Hip-Hop", "Rap"],
    "rap & hip-hop": ["Hip-Hop", "Rap"], "rap/hip hop": ["Hip-Hop", "Rap"],
    "abstract hip hop": "Abstract Hip-Hop", "abstract hip-hop": "Abstract Hip-Hop", "jazz hop": "Jazz-Hop",
    "jazzhop": "Jazz-Hop", "instrumental hip hop": "Instrumental Hip-Hop", "instrumental hip-hop": "Instrumental Hip-Hop",
    "trip hop": "Trip-Hop", "triphop": "Trip-Hop", "trip-hop": "Trip-Hop",
    "drum and bass": "Drum & Bass", "drum & bass": "Drum & Bass", "drum n bass": "Drum & Bass", "drum'n'bass": "Drum & Bass",
    "drum 'n' bass": "Drum & Bass", "dnb": "Drum & Bass", "d&b": "Drum & Bass", "jungle/drum'n'bass": ["Jungle", "Drum & Bass"],
    "uk garage": "UK Garage", "ukg": "UK Garage", "2-step": "UK Garage", "2 step": "UK Garage", "uk funky": "UK Funky",
    "idm": "IDM", "r&b": "R&B", "rnb": "R&B", "r'n'b": "R&B", "contemporary r&b": "R&B", "r&b/soul": ["R&B", "Soul"],
    "neo soul": "Neo Soul", "neo-soul": "Neo Soul",
    "electronica & dance": ["Electronica", "Dance"], "dance & electronic": ["Dance", "Electronic"],
    "electronic/dance": ["Electronic", "Dance"], "dance & dj": "Dance", "dance/electronic": ["Dance", "Electronic"],
    "jazz+funk": "Jazz-Funk", "jazz funk": "Jazz-Funk", "jazz-funk": "Jazz-Funk", "funknsoul": ["Funk", "Soul"],
    "funk/soul": ["Funk", "Soul"], "soul/funk": ["Soul", "Funk"], "funk & soul": ["Funk", "Soul"],
    "postrock": "Post-Rock", "post rock": "Post-Rock", "post-rock": "Post-Rock",
    "world music": "World", "worldwide": "World", "international": "World", "ethnic": "World", "world": "World",
    "latijnse muziek": "Latin", "musica latina": "Latin", "latin music": "Latin",
    "arabic music": "Arabic", "lo-fi": "Lo-Fi", "lofi": "Lo-Fi", "lo fi": "Lo-Fi", "lo-fi hip hop": ["Lo-Fi", "Hip-Hop"],
    "radio dj mix": "DJ Mix", "live dj mix": "DJ Mix", "dj mix": "DJ Mix", "mixtape": "DJ Mix",
    "library": "Library Music", "library music": "Library Music", "alt rock": "Alternative Rock",
    "alternative rock": "Alternative Rock", "alt-rock": "Alternative Rock", "breaks": "Breakbeat", "breakbeat": "Breakbeat",
    "electronic jazz": "Nu Jazz", "nu jazz": "Nu Jazz", "nu-jazz": "Nu Jazz", "future jazz": "Nu Jazz",
    "afropop": "Afro-Pop", "afro pop": "Afro-Pop", "afro-pop": "Afro-Pop", "afro beat": "Afrobeat", "afro-beat": "Afrobeat",
    "afrobeats": "Afrobeats", "afro rock": "Afro Rock", "afro-rock": "Afro Rock", "afro funk": "Afro-Funk",
    "chill out": "Chillout", "chill-out": "Chillout", "chillout": "Chillout", "chill": "Chillout",
    "easy listening": "Easy Listening", "new age": "New Age", "bossanova": "Bossa Nova", "bossa-nova": "Bossa Nova",
    "electro house": "Electro House", "soundtrack": "Soundtrack", "score": "Soundtrack", "ost": "Soundtrack",
    "singer/songwriter": "Singer-Songwriter", "singer-songwriter": "Singer-Songwriter", "classical": "Classical",
    "dub step": "Dubstep", "dubstep": "Dubstep", "techno": "Techno", "house": "House", "deep house": "Deep House",
}
VIDEO_SYNONYMS: dict[str, Any] = {
    "diy": "DIY", "science-fiction": "Sci-fi", "science fiction": "Sci-fi", "sci-fi": "Sci-fi", "scifi": "Sci-fi",
    "sci-fi & fantasy": ["Sci-fi", "Fantasy"], "action & adventure": ["Action", "Adventure"], "sports": "Sport",
    "children": "Kids", "family": None, "tv movie": None, "kids": "Kids", "anime": "Animation", "animation": "Animation",
    "war & politics": ["War", "Politics"], "medical": "Science", "supernatural": "Fantasy", "legal": "Crime",
    "true crime": "Crime", "reality": "Reality", "reality-tv": "Reality", "game show": "Game show", "talk show": "Talk show",
    "documentary": None, "documentaries": None, "nature": "Nature", "wildlife": "Nature", "espionage": "Thriller",
    "music": "Music", "food": "Food", "cooking": "Food", "travel": "Travel", "history": "History",
}

# family -> genres in it
MUSIC_FAMILIES: dict[str, list[str]] = {
    "Electronic": ["Electronic", "Electronica", "Dance", "House", "Deep House", "Tech House", "Acid House", "Electro House",
                   "Progressive House", "Funky House", "Garage House", "Microhouse", "Techno", "Detroit Techno", "Deep Techno",
                   "Dubstep", "Drum & Bass", "Jungle", "UK Garage", "UK Funky", "Garage", "Breakbeat", "Broken Beat", "Bass",
                   "Vocal Bass", "Electro", "IDM", "Glitch Hop", "Rave", "Leftfield", "Experimental", "DJ Mix", "Trance",
                   "Disco House", "Grime", "Footwork"],
    "Hip-Hop & Rap": ["Hip-Hop", "Rap", "Abstract Hip-Hop", "Jazz-Hop", "Instrumental Hip-Hop", "Instrumental Beats",
                      "Turntablism", "Boom Bap", "Trap"],
    "Chill & Ambient": ["Downtempo", "Trip-Hop", "Lo-Fi", "Ambient", "Lounge", "Chillout", "Chillwave", "New Age",
                        "Easy Listening", "Exotica"],
    "Jazz": ["Jazz", "Acid Jazz", "Jazz-Funk", "Nu Jazz", "Big Band", "Swing", "Cool Jazz", "Ethio-Jazz", "Arabic Jazz",
             "Bebop", "Fusion", "Spiritual Jazz"],
    "Soul & Funk": ["Soul", "Funk", "Neo Soul", "R&B", "Disco", "Boogie", "Afro-Funk", "Gospel"],
    "Reggae & Dub": ["Reggae", "Roots Reggae", "Dub", "Rocksteady", "Ska", "Roots", "Dancehall", "Lovers Rock"],
    "Latin": ["Latin", "Bossa Nova", "Cumbia", "Cumbia Dub", "Mambo", "Descarga", "Cuban", "Afro-Cuban", "Batucada",
              "Salsa", "Samba", "Tropicalia", "MPB", "Boogaloo"],
    "World": ["World", "Afrobeat", "Afrobeats", "Afro-Pop", "Afro Rock", "Highlife", "Desert Blues", "African Traditions",
              "Arabic", "Arabic Pop", "Al-Jeel", "Kabyle Music", "Muzika Mizrahit", "Anatolian Rock", "Raï", "Flamenco"],
    "Rock & Indie": ["Rock", "Alternative", "Alternative Rock", "Indie", "Indie Rock", "Post-Rock", "Folk Rock",
                     "Country Rock", "Neo-Psychedelia", "Psychedelic Rock", "Crossover", "Shibuya-Kei", "Punk", "Metal"],
    "Pop": ["Pop", "Vocal", "Singer-Songwriter", "Synth-Pop"],
    "Blues, Folk & Country": ["Blues", "Folk", "Country", "Americana"],
    "Classical & Soundtrack": ["Classical", "Soundtrack", "Library Music", "Instrumental", "Opera"],
    "Spoken word": ["Audiobook", "Podcast", "Spoken Word", "Comedy"],
}
VIDEO_FAMILIES: dict[str, list[str]] = {
    "Kids": ["Kids"],               # kids' things have their own area in the Library and on the TV
    "Animation": ["Animation"],
    "Nature & science": ["Nature", "Ocean", "Space", "Science"],
    "History & society": ["History", "War", "Politics", "Biography", "Society"],
    "Comedy": ["Comedy"],
    "Drama & crime": ["Drama", "Crime", "Mystery", "Thriller", "Horror", "Action", "Romance", "Western"],
    "Sci-fi & fantasy": ["Sci-fi", "Fantasy"],
    "Travel & lifestyle": ["Travel", "Adventure", "Food", "DIY", "Art", "Reality", "Game show", "Talk show"],
    "Sport": ["Sport"],
    "Music": ["Music"],
    "Calm": ["Calm"],
}
_FAM = {"audio": {g.lower(): f for f, gs in MUSIC_FAMILIES.items() for g in gs},
        "video": {g.lower(): f for f, gs in VIDEO_FAMILIES.items() for g in gs}}
_CANON_NAME = {"audio": {g.lower(): g for gs in MUSIC_FAMILIES.values() for g in gs},
               "video": {g.lower(): g for gs in VIDEO_FAMILIES.values() for g in gs}}
# a genre we don't know yet still gets a family from its words
_FAMILY_HINTS = {"audio": [(r"house|techno|garage|step|electr|rave|trance|bass|jungle|breaks?\b", "Electronic"),
                           (r"hip.?hop|\brap\b|beats\b", "Hip-Hop & Rap"), (r"jazz", "Jazz"), (r"soul|funk|disco", "Soul & Funk"),
                           (r"reggae|\bdub\b|ska\b", "Reggae & Dub"), (r"latin|cumbia|salsa|samba|cuban|bossa", "Latin"),
                           (r"afro|arab|african|world|balkan|turkish|indian", "World"), (r"rock|indie|punk|metal", "Rock & Indie"),
                           (r"ambient|chill|lounge|downtempo", "Chill & Ambient"), (r"folk|blues|country", "Blues, Folk & Country"),
                           (r"\bpop\b", "Pop"), (r"classical|soundtrack|score", "Classical & Soundtrack")],
                 "video": []}
_SMALL = {"and", "of", "the", "in", "on", "a", "&"}
_UPPER = {"uk", "us", "dj", "idm", "r&b", "diy", "mpb", "ost", "edm"}


def _kind(kind: str | None) -> str:
    return "audio" if kind in ("audio", "music", "Music") else "video"


def _titlecase(s: str) -> str:
    words = re.split(r"(\s+|-)", s.strip())
    out = []
    for i, w in enumerate(words):
        lw = w.lower()
        if lw in _UPPER:
            out.append(lw.upper())
        elif i and lw in _SMALL:
            out.append(lw)
        else:
            out.append(w[:1].upper() + w[1:].lower() if w.isupper() or w.islower() else w)
    return "".join(out)


def _one(name: str, kind: str) -> list[str]:
    s = re.sub(r"\s+", " ", str(name or "")).strip().strip(".,;")
    low = s.lower()
    if low in DROP or (kind == "audio" and low == "music") or len(s) > 40 or re.fullmatch(r"[\d\W_]+", s or "-"):
        return []
    syn = (MUSIC_SYNONYMS if kind == "audio" else VIDEO_SYNONYMS)
    if low in syn:
        v = syn[low]
        return [] if v is None else list(v) if isinstance(v, list) else [v]
    if low in _CANON_NAME[kind]:
        return [_CANON_NAME[kind][low]]
    # "Jazz - Funk - Disco - Soul", "Rock/Pop", "Funk; Soul": several genres in one tag
    parts = [p for p in re.split(r"\s*(?:/|;|\s-\s|\|)\s*", s) if p.strip()]
    if len(parts) > 1:
        return [g for p in parts for g in _one(p, kind)]
    return [_titlecase(s)]


def canon(genres: Iterable[str] | str | None, kind: str | None = "video", limit: int = 6) -> list[str]:
    """The library's genre list for an item, tidied: one spelling each, compounds split, junk gone, order kept."""
    if isinstance(genres, str):
        try:
            genres = json.loads(genres)
        except ValueError:
            genres = [genres]
    k, out = _kind(kind), []
    for g in genres or []:
        for c in _one(g, k):
            if c and c not in out:
                out.append(c)
    return out[:limit]


def family(genre: str, kind: str | None = "video") -> str | None:
    k = _kind(kind)
    f = _FAM[k].get((genre or "").lower())
    if f:
        return f
    for pat, fam in _FAMILY_HINTS[k]:
        if re.search(pat, (genre or "").lower()):
            return fam
    return None


def families(genres: Iterable[str], kind: str | None = "video") -> list[str]:
    out = []
    for g in genres or []:
        f = family(g, kind)
        if f and f not in out:
            out.append(f)
    return out


def members(name: str, kind: str | None = None) -> list[str]:
    """The genre itself plus, when it names a family (or shares a name with one), every genre in that family."""
    out = [name]
    for k in (["audio", "video"] if kind is None else [_kind(kind)]):
        fams = MUSIC_FAMILIES if k == "audio" else VIDEO_FAMILIES
        for fam, gs in fams.items():
            if name.lower() == fam.lower():
                out += [g for g in gs if g not in out]
    return out


def decade_of(year: Any) -> int | None:
    try:
        y = int(year)
    except (TypeError, ValueError):
        return None
    return (y // 10) * 10 if 1880 <= y <= 2100 else None


def decade_words(year: Any) -> str:
    d = decade_of(year)
    if d is None:
        return ""
    return f"{d}s {str(d)[2:]}s {year}"


def decade_from_text(q: str) -> int | None:
    """"1990s", "90s", "the 90s", "decade:1990" -> 1990."""
    m = re.fullmatch(r"(?i)\s*(?:decade:\s*|the\s+)?((?:18|19|20)\d0|\d0)'?s?\s*", q or "")
    if not m:
        return None
    v = m.group(1)
    if len(v) == 2:
        v = ("20" if int(v) <= 20 else "19") + v
    return int(v)


TYPE_WORDS = {"Film": "film films movie movies", "TV series": "tv series show shows", "Documentary": "documentary documentaries doc docs",
              "Music": "music", "Podcast": "podcast podcasts", "Home video": "home video",
              "Other video": ""}


def search_words(it: dict[str, Any]) -> str:
    """Extra words for the search index, so categories can be searched for, not only names."""
    kind = it.get("kind") or "video"
    try:
        genres = json.loads(it.get("genres") or "[]") if isinstance(it.get("genres"), str) else list(it.get("genres") or [])
    except ValueError:
        genres = []
    words = [TYPE_WORDS.get(it.get("type") or "", ""), decade_words(it.get("year"))]
    words += families(genres, kind)
    if kind == "video":
        h = it.get("height") or 0
        words.append("4k uhd" if h >= 2000 else "hd 1080p" if h >= 1000 else "hd 720p" if h >= 700 else "")
    return " ".join(w for w in words if w)


def from_labels(labels: Iterable[str]) -> list[str]:
    """Genre names from free text such as Wikidata genres ("nature documentary", "comedy-drama television series")."""
    rules = [(r"\b(nature|wildlife|animals?|environment\w*)\b", "Nature"), (r"\b(comedy|comedic|sitcom|satir\w*|stand-up)\b", "Comedy"),
             (r"\bdrama\b", "Drama"), (r"\b(crime|detective|police|heist|gangster)\b", "Crime"), (r"\bthriller\b", "Thriller"),
             (r"\bmystery\b", "Mystery"), (r"\bhorror\b", "Horror"), (r"\b(science fiction|sci-fi)\b", "Sci-fi"),
             (r"\bfantasy\b", "Fantasy"), (r"\b(animated|animation|anime|cartoon)\b", "Animation"),
             (r"\b(children'?s|preschool|kids)\b|\bfamily film\b", "Kids"), (r"\b(history|historical|archaeolog\w*)\b", "History"),
             (r"\bwar\b", "War"), (r"\b(travel|travelogue)\b", "Travel"), (r"\b(cooking|culinary|food)\b", "Food"),
             (r"\b(music|musical|concert)\b", "Music"), (r"\b(sports?|climbing|surfing|football|mountaineering)\b", "Sport"),
             (r"\b(space|astronomy|cosmolog\w*)\b", "Space"), (r"\b(science|scientific)\b", "Science"),
             (r"\b(romance|romantic)\b", "Romance"), (r"\baction\b", "Action"), (r"\badventure\b", "Adventure"),
             (r"\bwestern\b", "Western"), (r"\breality\b", "Reality"), (r"\bbiograph\w*", "Biography"),
             (r"\bpolitic\w*", "Politics"), (r"\b(art|arts|painting)\b", "Art"), (r"\b(ocean|marine|underwater)\b", "Ocean"),
             (r"\b(game show|quiz)\b", "Game show"), (r"\btalk show\b", "Talk show"), (r"\b(diy|home improvement|renovation)\b", "DIY")]
    out: list[str] = []
    for text in labels or []:
        t = (text or "").lower()
        if "science fiction" in t:
            t = t.replace("science fiction", "sci-fi")
        for pat, g in rules:
            if re.search(pat, t) and g not in out:
                out.append(g)
    return out


# ---------------------------------------------------------------- tidying what is already there

def normalise_all() -> dict[str, int]:
    """Tidy every genre list in the library once: tracks, videos and albums. Your own edits are left alone.
    Also refreshes the search index's category words when the vocabulary changes."""
    import media_hub
    changed = {"items": 0, "albums": 0, "indexed": 0}
    with media_hub._conn() as conn:
        rows = conn.execute("SELECT id, kind, genres FROM media_items WHERE user_locked = 0").fetchall()
        for r in rows:
            new = json.dumps(canon(r["genres"], r["kind"]))
            if new != (r["genres"] or "[]"):
                conn.execute("UPDATE media_items SET genres = ? WHERE id = ?", (new, r["id"]))
                full = dict(conn.execute("SELECT * FROM media_items WHERE id = ?", (r["id"],)).fetchone())
                media_hub._fts_put(conn, r["id"], full)
                changed["items"] += 1
        try:
            for r in conn.execute("SELECT id, genres FROM music_albums WHERE user_locked = 0").fetchall():
                new = json.dumps(canon(r["genres"], "audio", 4))
                if new != (r["genres"] or "[]"):
                    conn.execute("UPDATE music_albums SET genres = ? WHERE id = ?", (new, r["id"]))
                    changed["albums"] += 1
        except Exception:
            pass  # no music yet
        # the index carries the category words: rebuild it once when this version changes
        ver = conn.execute("SELECT value FROM hub_settings WHERE key = 'cat_index_version'").fetchone()
        if not ver or ver[0] != INDEX_VERSION:
            for r in conn.execute("SELECT * FROM media_items").fetchall():
                media_hub._fts_put(conn, r["id"], dict(r))
                changed["indexed"] += 1
            conn.execute("INSERT INTO hub_settings(key, value) VALUES('cat_index_version', ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (INDEX_VERSION,))
    if any(changed.values()):
        log.info("Categories tidied: %s", changed)
    return changed


INDEX_VERSION = "1"
