"""Library: working out what a file is from its name and folder: type, genres, show, season and episode,
clean titles for films and web videos, and your catalogue rules.

Split out of media_hub.py, which imports everything here back, so media_hub.<name> still works.
"""
from __future__ import annotations
import json
import re
import unicodedata
import sqlite3
from pathlib import Path
from typing import Any, Iterable


# ---------------------------------------------------------------- cataloguing

# word -> genre. Matched as whole words against folder names, file names, tags and
# online categories, case-insensitively. Your own rules and edits always win.
GENRE_WORDS: dict[str, list[str]] = {
    "Nature": ["nature", "wildlife", "animals", "animal", "planet earth", "blue planet", "frozen planet",
               "our planet", "attenborough", "bbc earth", "natgeo", "national geographic", "safari",
               "rainforest", "jungle", "savanna", "savannah", "birds", "insects", "species", "habitat"],
    "Ocean": ["ocean", "oceans", "sea", "marine", "underwater", "reef", "whales", "sharks", "deep sea"],
    "Space": ["space", "universe", "cosmos", "nasa", "astronomy", "galaxy", "planets", "solar system", "mars"],
    "Science": ["science", "physics", "chemistry", "biology", "nova", "new scientist", "kurzgesagt",
                "veritasium", "evolution", "dinosaur", "dinosaurs", "neanderthal", "neanderthals"],
    "History": ["history", "historical", "ancient", "war", "ww2", "wwii", "medieval", "empire",
                "egypt", "rome", "roman", "vikings", "gulag", "soviet"],
    "Travel": ["travel", "journey", "expedition", "island", "islands", "abandoned", "explore", "exploring"],
    "Food": ["food", "cooking", "recipe", "chef", "kitchen", "baking"],
    "Kids": ["kids", "children", "cartoon", "cartoons", "animated", "disney", "pixar", "nursery", "bluey",
             "peppa", "sesame"],
    "Comedy": ["comedy", "stand-up", "standup", "sitcom", "funny"],
    "Drama": ["drama"],
    "Crime": ["crime", "true crime", "detective", "murder", "mystery"],
    "Action": ["action", "thriller"],
    "Horror": ["horror"],
    "Sci-fi": ["sci-fi", "scifi", "science fiction", "star trek", "star wars"],
    "Music": ["concert", "live at", "music video", "unplugged"],
    "Sport": ["sport", "sports", "football", "soccer", "f1", "formula 1", "rugby", "cricket", "tennis", "climbing"],
    "Calm": ["relaxing", "ambient", "ambience", "fireplace", "rain sounds", "sleep", "meditation", "lofi", "lo-fi"],
}
DOC_WORDS = ["documentary", "documentaries", "docs", "doc", "docuseries", "bbc", "pbs", "nova",
             "national geographic", "natgeo", "attenborough", "planet earth", "frontline", "horizon"]
PODCAST_WORDS = ["podcast", "podcasts", "radiolab", "audiobook", "audiobooks"]
MUSIC_VIDEO_WORDS = ["full album", "official audio", "official music video", "music video", "live set", "boiler room", "lyrics"]
GENERIC_FOLDERS = {"music", "my music", "podcasts", "podcast", "audio", "mp3", "mp3s", "flac", "audiobooks", "various",
                   "various artists", "va", "unknown artist", "unknown album", "compilations", "compilation", "soundtracks",
                   "soundtrack", "ost", "singles", "misc", "random", "albums", "downloads", "new music", "itunes", "itunes media",
                   "itunes music", "media", "library", "collection", "music library", "lossless", "zune", "amazon mp3"}
HOME_WORDS = ["home video", "home videos", "family", "camera", "dcim", "phone", "gopro", "holiday", "wedding",
              "birthday", "christmas"]
FILM_WORDS = ["movie", "movies", "film", "films", "cinema"]
TV_WORDS = ["tv", "tv shows", "series", "shows", "season"]

_WORD_CACHE: dict[str, re.Pattern] = {}


def _has(text: str, word: str) -> bool:
    pat = _WORD_CACHE.get(word)
    if pat is None:
        pat = _WORD_CACHE[word] = re.compile(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])")
    return bool(pat.search(text))


def _any(text: str, words: Iterable[str]) -> bool:
    return any(_has(text, w) for w in words)


def genres_from_text(text: str) -> list[str]:
    t = text.lower().replace("_", " ").replace(".", " ")
    return [g for g, words in GENRE_WORDS.items() if _any(t, words)]


_SXXEYY = re.compile(r"(?i)\bs(\d{1,2})(?:\s*[._-]\s*|\s+)?e(\d{1,3})\b|\b(\d{1,2})x(\d{2,3})\b|\[(\d{1,2})\.(\d{2,3})\]")
_YEAR = re.compile(r"[\(\[ ._-]((?:19|20)\d{2})[\)\] ._-]")
_YT_ID = re.compile(r"\s*\[[A-Za-z0-9_-]{11}\]$")
JUNK = (r"2160p|1440p|1080p|1080i|720p|576p|480p|4k|8k|uhd|fhd|hdr10\+?|hdr10|hdr|dolby[ .]?vision|dovi|sdr|"
        r"x26[45]|h[ .]?26[45]|hevc|avc|xvid|divx|av1|vp9|10[ -]?bit|8[ -]?bit|hi10p|"
        r"web[ .-]?dl|web[ .-]?rip|webrip|bluray|blu[ .-]ray|bdrip|brrip|bdremux|dvdrip|dvdscr|hdtv|hdrip|hdcam|remux|"
        r"aac(?:[ .]?[25]\.[01])?|e?ac3|ddp?(?:[ .]?[57]\.1)?|dd\+|dts(?:[ .-]?hd)?(?:[ .-]?ma)?|truehd|atmos|"
        r"[257]\.[01]ch|[57]\.1|2\.0|proper|repack|rerip|extended(?:[ .]cut)?|unrated|uncut|remastered|internal|limited|"
        r"multi|dual[ .-]?audio|subbed|dubbed|esubs?|hc|amzn|nf|dsnp|hmax|atvp|hulu|pcok|"
        r"60fps|50fps|30fps|hfr|imax|ultra[ .]?hd|full[ .]?hd|hd")
_JUNK_TOKEN = re.compile(r"(?i)(?<![a-z0-9])(?:" + JUNK + r")(?![a-z0-9])")
_BRACKET = re.compile(r"[\[\(\{]([^\]\)\}]*)[\]\)\}]")
_SITE = re.compile(r"(?i)^(?:www\.)?[a-z0-9-]+\.(?:com|org|net|to|mx|me|cc|tv|ag|se|io|co)\s*[-–_ ]\s*")
_LEAD_GROUP = re.compile(r"^\[[^\]]{1,30}\]\s*")
_TRAIL_GROUP = re.compile(r"-[A-Za-z0-9]{2,15}$")

# Web-style title parts that say nothing about the video itself
_FILLER = re.compile(r"(?i)^(?:\(?\[?\s*)?(?:full|complete|entire|whole)\s+(?:episode|documentary|doc|film|movie|album|season|series|show|ep)"
                     r"(?:\s*(?:#|no\.?)?\s*\d+)?(?:\s*[\)\]])?$|^mega\s+episode$|^official\s+(?:video|audio|music\s+video|visualizer|lyric\s+video)$"
                     r"|^(?:coming|premieres?|streaming|now\s+streaming|out\s+now|available|watch\s+now|new\s+episodes?|only\s+on|stream\s+on|subscribe)\b.*$"
                     r"|^(?:documentary|doc|podcast|full\s+hd|free\s+documentary|free\s+movie)$")
_EPISODE_PART = re.compile(r"(?i)^(?:full\s+)?(?:episode|ep\.?|part|pt\.?)\s*(\d{1,3})$")
_TRAILER = re.compile(r"(?i)^(?:official\s+)?(?:teaser\s+)?trailer(?:\s*\d)?$")
_TRAIL_FILLER = re.compile(r"(?i)\s*[-–:]\s*(?:full|complete)\s+(?:episode|documentary|doc|film|movie)(?:\s*\d+)?\s*$"
                          r"|\s*[\(\[]\s*(?:full|complete)\s+(?:episode|documentary|doc|film|movie|album)(?:\s*\d+)?\s*[\)\]]"
                          r"|\s+(?:mega\s+episode|full\s+episode)$")
_BRANDS = {"nat geo": "national geographic", "natgeo": "national geographic", "nat geo wild": "national geographic",
           "bbc": "bbc earth", "pbs": "nova pbs official", "nova": "nova pbs official"}


def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", (t or "").lower()).strip()


def tidy_online_title(title: str, channel: str | None = None) -> tuple[str, str | None, int | None]:
    """Split "Title | Series | Full Episode 3 | Channel" into the title, the series and the episode.
    Drops the channel's own name, promo text (Coming Wednesday, Full Episode, Official Video) and the like."""
    ch = _norm(channel or "")
    s = _TRAIL_FILLER.sub("", title).strip()
    parts = [p.strip() for p in re.split(r"\s+[|｜•]\s+|\s*\|\s*", s) if p.strip()]
    if len(parts) == 1:
        return parts[0] if parts else title, None, None
    keep: list[str] = []
    episode = None
    trailer = False
    for i, p in enumerate(parts):
        n = _norm(p)
        if ch and i > 0 and (n == ch or n in ch.split(" podcast")[0] or ch.startswith(n) or _BRANDS.get(n) == ch
                             or (_BRANDS.get(n) and ch.startswith(_BRANDS[n].split()[0]))
                             or n.replace(" podcast", "") == ch.replace(" podcast", "")):
            continue
        m = _EPISODE_PART.match(p) if i > 0 else None
        if m:
            episode = int(m.group(1))
            continue
        if _TRAILER.match(p):
            trailer = True
            continue
        if i > 0 and (_FILLER.match(p) or n in _BRANDS or n in _BRANDS.values()):
            continue
        p = _TRAIL_FILLER.sub("", p).strip()
        if p:
            keep.append(p)
    if not keep:
        return title, None, episode
    main = keep[0]
    if trailer:
        main += " (Trailer)"
    series = keep[1] if len(keep) > 1 and len(keep[1].split()) <= 8 else None
    return main, series, episode


_IMDB = re.compile(r"(?i)\s*[\(\[]?\b(?:i?j?m?db|imbd|imdb)\s*(?:rating\s*)?\d+(?:[.,]\d)?(?:\s*/\s*10)?[\)\]]?")


def clean_title(stem: str, channel: str | None = None) -> str:
    """A title fit to show: no release tags, codecs, resolutions, groups, site names, dots or underscores."""
    orig = stem
    s = _YT_ID.sub("", stem).strip()
    m = re.fullmatch(r"(?i)(img|vid|pxl|mvimg|video)[_-]?(\d{4})(\d{2})(\d{2})[_-]?(\d{2})(\d{2})\d*.*", s)
    if m:
        import datetime as _dt
        try:
            d = _dt.datetime(int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)), int(m.group(6)))
            return ("Photo " if m.group(1).lower() in ("img", "pxl", "mvimg") else "Video ") + f"{d.day} {d:%b %Y, %H:%M}"
        except ValueError:
            pass
    scene = (" " not in s.strip()) or s.count(".") >= 3 or s.count("_") >= 2 or len(_JUNK_TOKEN.findall(s)) >= 3
    s = _SITE.sub("", s)
    s = _LEAD_GROUP.sub("", s) if scene or _JUNK_TOKEN.search(s[:40] or "") else s
    # bracketed bits that are only junk: [1080p] (WEBRip x264) [4K HDR]
    def br(m):
        inner = m.group(1).strip()
        n_junk = len(_JUNK_TOKEN.findall(inner))
        left = _JUNK_TOKEN.sub("", inner).strip(" .,-_+&/|")
        if re.fullmatch(r"(?i)web", left) or (n_junk >= 2 and len(left.split()) <= 1):
            return ""
        return "" if not left or re.fullmatch(r"(?i)[a-z0-9.\- ]*\.(?:mx|com|to|org|me|ag)", inner) else m.group(0)
    s = _BRACKET.sub(br, s)
    if scene:
        s = re.sub(r"[._]+", " ", s)
        s = re.sub(r"(?<=\d) (?=\d\b)", ".", s)  # keep "5.1"-like? (rare in titles) 
        m = _JUNK_TOKEN.search(s)
        if m and m.start() > 1:
            s = s[:m.start()]
        s = _TRAIL_GROUP.sub("", s.strip())
        s = re.sub(r"\s((?:19|20)\d{2})$", r" (\1)", s.strip())
    else:
        # spaced titles (web videos etc.): drop junk words standing alone or after a separator
        s = re.sub(r"(?i)\s*[|•\-–]\s*(?:" + JUNK + r")(?:\s+(?:" + JUNK + r"))*\s*$", "", s)
        s = re.sub(r"(?i)\s+(?:in\s+)?(?:" + JUNK + r")(?:\s+(?:" + JUNK + r"))*\s*$", "", s)
        s = re.sub(r"(?i)^(?:" + JUNK + r")(?:\s+(?:" + JUNK + r"))*\s*[|:\-–]?\s+(?=\S)", "", s)
        s = tidy_online_title(s, channel)[0]
    s = _IMDB.sub("", s)
    s = re.sub(r"\s*[\(\[]\s*[\)\]]", "", s)
    s = re.sub(r"(?i)\s+(?:in|at|on|with|and)$", "", s.strip(" -._|–"))
    s = re.sub(r"\s{2,}", " ", s).strip(" -._|–")
    return s or orig


_MUSIC_JUNK = re.compile(r"(?i)\s*[\[\(\{]\s*(?:\d{2,4}\s*k(?:bps)?|v0|v2|flac|mp3|aac|m4a|ogg|opus|alac|wav|"
                         r"cbr|vbr|lossless|hi-?res|24[ -]?bit(?:[ /-]\d+(?:\.\d)?\s*k?hz)?|16[ -]?bit|\d+(?:\.\d)?\s*khz|web|cd|"
                         r"vinyl|remaster(?:ed)?|official\s+(?:audio|video|music\s+video|lyric\s+video|visualizer)|"
                         r"lyrics?|audio|hq|hd|explicit|clean|www\.[^\]\)\}]+|[a-z0-9-]+\.(?:com|net|org|ru|to))"
                         r"(?:[ ,/+&-]+(?:\d{2,4}\s*k(?:bps)?|flac|mp3|web|cd|lossless|24[ -]?bit|16[ -]?bit|\d+(?:\.\d)?\s*khz))*\s*[\]\)\}]")


_FORMAT_WORD = (r"(?:flac|mp3|aac|alac|m4a|ogg|opus|wav|web(?:-?dl|rip)?|lossless|hi-?res|cd(?:rip)?|vinyl(?:rip)?|"
                r"\d{3}\s*kbps|\d{3}k|v0|v2|24[ -]?bits?(?:[ /-]\d+(?:\.\d+)?\s*k?hz)?|16[ -]?bits?(?:[ /-]\d+(?:\.\d+)?\s*k?hz)?|"
                r"\d+(?:\.\d+)?\s*khz)")
_TRAIL_FORMAT = re.compile(r"(?i)\s*[-–_]?\s*\b" + _FORMAT_WORD + r"\s*$")
_TRAIL_RELEASER = re.compile(r"\s*[\[\{](?!(?:EP|LP|OST)\])[A-Z0-9][A-Za-z0-9 ._-]{1,19}[\]\}]\s*$")  # "[PMEDIA]", "[FLAC]"
_LEAD_RELEASER = re.compile(r"^\s*[\[\{][A-Z0-9][A-Za-z0-9 ._-]{1,19}[\]\}]\s*")


def _strip_symbols(s: str) -> str:
    """No emoji, stars or other pictographs in names."""
    return "".join(ch for ch in s if not (unicodedata.category(ch) in ("So", "Sk", "Cs", "Co")
                                          or 0xFE00 <= ord(ch) <= 0xFE0F or ord(ch) in (0x200D, 0x20E3)))


def clean_music_name(name: str) -> str:
    """Track and album names: no bitrates, formats, "(Official Audio)", releaser or site tags, or emoji.
    Keeps (Live), (Remix), [EP] etc."""
    s = _strip_symbols(_SITE.sub("", (name or "").strip()))
    s = _LEAD_RELEASER.sub("", s)
    for _ in range(4):  # "… (2021) [24Bit-44.1kHz] FLAC [PMEDIA]": peel junk off the end until nothing changes
        before = s
        s = _MUSIC_JUNK.sub("", s).rstrip()
        s = _TRAIL_RELEASER.sub("", s) if re.search(r"[a-z]", s[: max(0, len(s) - 22)] or "x") else s
        s = _TRAIL_FORMAT.sub("", s)
        s = re.sub(r"(?i)\s+[-–]\s+(?:\d{3}\s*kbps|flac|mp3|web|lossless)$", "", s)
        s = s.strip(" -._–")
        if s == before:
            break
    s = re.sub(r"\s{2,}", " ", s).strip(" -._–")
    return s or (name or "").strip()


def one_artist(s: str | None) -> str:
    """Tags that list artists twice or with separators: 'A & B;A & B' -> 'A & B', 'A;B' -> 'A, B'."""
    parts, seen = [], set()
    for p in re.split(r"\s*(?:;|\x00|/(?=\S))\s*" if ";" in (s or "") or "\x00" in (s or "") else r"\s*;\s*", (s or "").strip()):
        if p and p.lower() not in seen:
            seen.add(p.lower()); parts.append(p)
    return ", ".join(parts)


def split_artist_album(folder: str) -> tuple[str | None, str]:
    """'Quantic, Nidia Góngora - Almas Conectadas (2021) [24Bit] FLAC' -> ('Quantic, Nidia Góngora', 'Almas Conectadas').
    '1973 - The Dark Side of the Moon' stays one album name (that's a year, not an artist)."""
    m = re.match(r"^(.+?)\s+[-–]\s+(.+)$", folder or "")
    if not m:
        return None, folder
    left = clean_music_name(m.group(1))
    if not left or re.fullmatch(r"[\d\s.()\[\]#-]+", left) or left.lower() in GENERIC_FOLDERS:
        return None, folder
    return left, m.group(2)


_SEASON_FOLDER = re.compile(r"(?i)^(?:season|series|staffel|saison|temporada|s)\s*0*(\d{1,2})(?:\b.*)?$")
_EP_ONLY = re.compile(r"(?i)(?<![a-z0-9])(?:e|ep|episode|part|pt|chapter)\.?\s*0*(\d{1,3})(?![0-9])")


_SEASON_TOKEN = re.compile(r"(?i)(?:^|(?<![-–])(?<![-–]\s)[\s._(\[]|(?<![\ds])-)(?:s|season|series)[\s._]?0*(\d{1,2})(?!\d)(?![\s._-]*e\d)(?!\s*[-–]\s*s?\d)")
_CATEGORY_FOLDERS = {"videos", "video", "my videos", "clips", "tv", "tv shows", "shows", "series", "movies", "films",
                     "documentaries", "documentary", "docs", "downloads", "kids", "cartoons", "new", "misc", "other"}
_EXTRA_FOLDERS = {"sample", "samples", "extras", "extra", "featurettes", "featurette", "trailers", "trailer", "bonus",
                  "behind the scenes", "deleted scenes", "specials", "special"}


def _initials(name: str | None) -> set[str]:
    """'The Great British Bake Off' -> {'tgbbo', 'gbbo'}."""
    words = re.findall(r"[A-Za-z0-9]+", name or "")
    if len(words) < 2:
        return set()
    out = {"".join(w[0] for w in words).lower()}
    if words[0].lower() == "the":
        out.add("".join(w[0] for w in words[1:]).lower())
    return out


def season_of(folder: str) -> int | None:
    """'Season 2', 'S02', 'Series 3', 'GBBO S04 (2013 360p)', 'Octonauts.Above.And.Beyond.S02.1080p', '08' -> the season."""
    f = (folder or "").strip()
    m = _SEASON_FOLDER.match(f)
    if m:
        return int(m.group(1))
    if re.fullmatch(r"0*\d{1,2}", f):
        return int(f)
    m = _SEASON_TOKEN.search(f)
    return int(m.group(1)) if m else None


def _season_prefix(folder: str) -> str:
    """'Octonauts.Above.And.Beyond.S02.1080p' -> 'Octonauts.Above.And.Beyond'."""
    m = _SEASON_TOKEN.search(folder or "")
    return folder[:m.start()].strip(" ._-([") if m else ""


def _meaningful_folder(name: str | None) -> bool:
    low = (name or "").strip().lower()
    return bool(low) and low not in GENERIC_FOLDERS and low not in _CATEGORY_FOLDERS and low not in _EXTRA_FOLDERS \
        and not any(low == w for w in DOC_WORDS + FILM_WORDS + TV_WORDS + HOME_WORDS)


def tidy_show(name: str | None) -> str | None:
    """'the.office.us.2005' -> 'The Office US'; 'Wildlife On One (1977) IMDB 8.4 Just the Attenborough Episodes QM'
    -> 'Wildlife On One'; 'TheWoodwrightsShop' -> 'The Woodwrights Shop'. Keeps names that already have capitals."""
    if not name:
        return None
    n = clean_title(name) if re.search(r"[._]", name) else name.strip()
    n = re.sub(r"(?i)\s*\b(?:i?j?m?db|imbd)\s*\d.*$|\s*\bimdb\b.*$", "", n)  # "… IMDB 8.4 Just the …", "IJMDB 8.4"
    n = re.sub(r"(?i)\s+s\d{1,2}\s*[-–]\s*s?\d{1,2}\b.*$", "", n)   # "… S01-S13 (2010-)"
    cut = re.search(r"\s*[\(\[]?\b(?:19|20)\d{2}\b(?:\s*[-–]\s*(?:(?:19|20)\d{2})?)?[\)\]]?", n)
    if cut and cut.start() >= 3 and (cut.group().strip().startswith(("(", "[")) or "-" in cut.group() or "–" in cut.group()
                                     or not n[cut.end():].strip()):
        n = n[:cut.start()]                                       # "Louis Theroux 2001-2018", "Show (1977) more"
    n = re.sub(r"\s*[\[\(\{][^\]\)\}]*$", "", n)          # "The Simpsons [" -> "The Simpsons"
    n = re.sub(r"(?i)\s+(?:the\s+)?complete(?:\s+(?:collection|series|box\s*set|season(?:s)?))?$|\s+(?:collection|box\s*set)$", "", n)
    n = re.sub(r"\s*[\(\[]?(?:19|20)\d{2}[\)\]]?\s*$", "", n).strip(" -._[](){}")
    if n.strip().lower() in _CATEGORY_FOLDERS or n.strip().lower() in GENERIC_FOLDERS:
        return None                                            # "Videos" is a folder, not a show
    if n and " " not in n and len(re.findall(r"[A-Z]", n)) >= 2:  # "TheWoodwrightsShop"
        n = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", n)
    if _SEASON_FOLDER.match(n) or re.fullmatch(r"(?i)(?:season|series|disc|disk|cd|part)\s*\d*|s\d{1,2}(?:e\d+)?|\d+", n or ""):
        return None                                            # "Season 9" is not a show
    if n and n == n.lower():
        n = " ".join(w.upper() if len(w) <= 2 and w in ("us", "uk") else w.capitalize() for w in n.split())
    return n or None


def classify(rel_path: str, kind: str, tags: dict[str, str]) -> dict[str, Any]:
    """Best guess at type, genres, show/episode or artist/album, from what is on disk."""
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    stem = Path(parts[-1]).stem if parts else rel_path
    folders = parts[:-1]
    path_text = " / ".join(parts).lower().replace("_", " ")
    folder_text = " / ".join(folders).lower().replace("_", " ")
    out: dict[str, Any] = {"title": clean_title(stem), "genres": [], "tags": []}
    tag_genre = (tags.get("genre") or "").strip()

    if kind == "audio":
        usable = [f for f in folders if f.lower() not in GENERIC_FOLDERS
                  and not re.fullmatch(r"(?i)(?:cd|disc|disk)\s*\d+", f.strip())]
        disc_folder = next((f for f in folders if re.fullmatch(r"(?i)(?:cd|disc|disk)\s*\d+", f.strip())), None)
        album_artist = (tags.get("album_artist") or tags.get("albumartist") or tags.get("album artist")
                        or tags.get("band") or "").strip()
        folder_artist = usable[-2] if len(usable) >= 2 else None
        folder_album = usable[-1] if usable else None
        named, rest = split_artist_album(folder_album or "")
        if named:  # "Artist - Album (Year)" folders name their artist, whatever folder they sit in
            folder_artist, folder_album = named, rest
        elif not folder_artist:  # a lone folder ("Random", "Bob's mix") is not an album
            folder_album = None
        if folder_album:
            fy = re.search(r"[\(\[]((?:19|20)\d{2})[\)\]]|^((?:19|20)\d{2})\s*-\s*", folder_album)
            if fy:
                out["year"] = int(fy.group(1) or fy.group(2))
            folder_album = re.sub(r"\s*[\(\[](?:19|20)\d{2}[\)\]]", "", folder_album)
            folder_album = clean_music_name(re.sub(r"^(?:19|20)\d{2}\s*-\s*", "", folder_album))
        album_artist = one_artist(album_artist)
        out["artist"] = one_artist(tags.get("artist") or album_artist or folder_artist or "") or None
        out["album_artist"] = album_artist or folder_artist or out["artist"]
        out["album"] = (tags.get("album") or "").strip() or folder_album
        raw = tags.get("title") or ""
        if not raw:  # "01 - Artist - Title [320kbps]" -> "Title"
            raw = re.sub(r"^\d{1,3}(?:[-.]\d{1,3})?[ .\-_]+", "", stem.replace("_", " "))
            for who in filter(None, (out["artist"], out["album_artist"])):
                raw = re.sub(r"(?i)^" + re.escape(who) + r"\s*[-–]\s*", "", raw)
        out["title"] = clean_music_name(raw) or out["title"]
        tr = re.match(r"\d+", tags.get("track") or tags.get("tracknumber") or "")
        if not tr:
            tr = re.match(r"(?:\d-)?(\d{1,3})(?=[ .\-_])", stem)
            out["track"] = int(tr.group(1)) if tr else None
        else:
            out["track"] = int(tr.group())
        dm = re.match(r"\d+", tags.get("disc") or tags.get("discnumber") or "")
        out["disc"] = int(dm.group()) if dm else (int(re.search(r"\d+", disc_folder).group()) if disc_folder else None)
        ym = re.search(r"(?:19|20)\d{2}", tags.get("originaldate") or tags.get("original_year") or tags.get("date")
                       or tags.get("year") or tags.get("tdor") or tags.get("tdrc") or "")
        if ym:
            out["year"] = int(ym.group())
        if _any(path_text, PODCAST_WORDS) or "podcast" in tag_genre.lower():
            out["type"] = "Podcast"
            out["show"] = out["album"]
            out["artist"] = tags.get("artist") or None
        else:
            out["type"] = "Music"
        if tag_genre:
            out["genres"] = [g.strip().title() for g in re.split(r"[;/,]", tag_genre) if g.strip()][:3]
        return out

    m = _SXXEYY.search(stem)
    y = _YEAR.search(" " + stem + " ")
    genres = genres_from_text(path_text + " " + tag_genre.lower())
    if _SXXEYY.search(stem) or (folders and season_of(folders[-1]) is not None):
        genres = genres_from_text(folder_text + " " + tag_genre.lower())
    is_doc = _any(path_text, DOC_WORDS) or "documentary" in tag_genre.lower()
    # what the file's own tags say (MP4/MKV often carry show, season and episode)
    tag_show = (tags.get("show") or tags.get("tvshow") or tags.get("series") or "").strip()
    tsm = re.match(r"\d+", tags.get("season_number") or tags.get("season") or "")
    tem = re.match(r"\d+", tags.get("episode_sort") or tags.get("episode") or tags.get("episode_id") or "")
    # "Show/Season 2/05 - Title.mkv": the season folder and the folder above it
    sf = next((i for i in range(len(folders) - 1, -1, -1) if season_of(folders[i]) is not None
               and (not re.fullmatch(r"\s*\d{1,2}\s*", folders[i]) or (i > 0 and _meaningful_folder(folders[i - 1])))), None)
    folder_season = season_of(folders[sf]) if sf is not None else None
    folder_show = None
    if sf is not None:
        parent = folders[sf - 1] if sf > 0 else None
        if parent and _meaningful_folder(parent) and tidy_show(parent):
            folder_show = parent
        elif tidy_show(_season_prefix(folders[sf])):
            folder_show = _season_prefix(folders[sf])

    if m:
        season = int(m.group(1) or m.group(3) or m.group(5))
        episode = int(m.group(2) or m.group(4) or m.group(6))
        show = clean_title(stem[:m.start()]) if m.start() > 0 else ""
        if re.fullmatch(r"[A-Z]{2,6}", show.strip()):  # "GBBO S04E01" inside "The Great British Bake Off …"
            show = next((f for f in reversed(folders) if _initials(tidy_show(f)) and show.strip().lower() in _initials(tidy_show(f))), show)
        if not tidy_show(show) and folders:
            show = folder_show or (folders[-2] if re.match(r"(?i)season|series|s\d", folders[-1]) and len(folders) >= 2 else folders[-1])
        out.update(show=tidy_show(tag_show or show) or None, season=season, episode=episode)
        rest = clean_title(re.sub(r"^[\s\]\)\}\-–_.:]+", "", stem[m.end():]))
        if rest:
            out["title"] = rest
        out["type"] = "Documentary" if is_doc or "Nature" in genres else "TV series"
    elif tag_show or folder_show:
        em = _EP_ONLY.search(stem) or (re.match(r"^\s*0*(\d{1,3})(?=\s*[-._ ]\s*\D|\s*$)", stem) if folder_show else None)
        out.update(show=tidy_show(tag_show or folder_show), season=int(tsm.group()) if tsm else folder_season,
                   episode=int(tem.group()) if tem else (int(em.group(1)) if em else None))
        if em:
            rest = clean_title((stem[:em.start()] + " " + stem[em.end():]).strip(" -._"))
            rest = re.sub(r"(?i)^" + re.escape(out["show"] or "") + r"\s*[-–:]*\s*", "", rest) if out["show"] else rest
            rest = re.sub(r"(?i)^(?:\w{2,8}\s+)?s\d{1,2}\s*[-–:]?\s*(?=\S)", "", rest.strip(" -–:."))  # "GBBO S04 Cakes"
            rest = rest.strip(" -–:.")
            out["title"] = rest or f"Episode {out['episode']}"
        out["type"] = "Documentary" if is_doc or "Nature" in genres else "TV series"
    elif is_doc:
        out["type"] = "Documentary"
        if folders and not _any(folders[-1].lower(), DOC_WORDS + FILM_WORDS + TV_WORDS):
            out["show"] = tidy_show(folders[-1]) if _meaningful_folder(folders[-1]) else None
    elif _any(path_text, HOME_WORDS) or re.match(r"(?i)^(img|vid|mov|dsc|pxl|gopr|dji)[_-]?\d", stem):
        out["type"] = "Home video"
    elif y or _any(folder_text, FILM_WORDS):
        out["type"] = "Film"
    elif _any(folder_text, TV_WORDS) and len(folders) >= 2:
        out["type"] = "TV series"
        out["show"] = tidy_show(folders[-1])
    else:
        out["type"] = "Other video"

    if y:
        out["year"] = int(y.group(1))
        if out["type"] == "Film":
            out["title"] = clean_title(stem[:max(0, y.start(1) - 1)].rstrip(" ([{-._")) or out["title"]
    if out.get("show") and out.get("episode") is None:
        em = _EP_ONLY.search(stem)
        if em:
            out["episode"] = int(em.group(1))
    if tag_show and (tags.get("title") or "").strip():
        out["title"] = clean_title(tags["title"]) or out["title"]
    if out["type"] == "Documentary" and "Nature" not in genres and _any(path_text, GENRE_WORDS["Ocean"]):
        genres.append("Nature")
    out["genres"] = genres
    return out


def _apply_rules(conn: sqlite3.Connection, source_id: int | None, rel_path: str, info: dict[str, Any]) -> None:
    rules = conn.execute("SELECT * FROM catalog_rules WHERE source_id IS ? OR source_id IS NULL "
                         "ORDER BY length(path_prefix)", (source_id,)).fetchall()
    rp = rel_path.replace("\\", "/").lower()
    for r in rules:  # shortest first, so the most specific folder rule wins
        pre = (r["path_prefix"] or "").strip("/").lower()
        if pre and not (rp == pre or rp.startswith(pre + "/")):
            continue
        if r["type"]:
            info["type"] = r["type"]
        g = json.loads(r["genres"] or "[]")
        if g:
            info["genres"] = list(dict.fromkeys(g + [x for x in info.get("genres", []) if x not in g]))
        if r["collection"]:
            info["collection"] = r["collection"]
