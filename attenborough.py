"""
The David Attenborough channel: every Attenborough programme in the library, whatever its files are called.

A video counts as his when
  1. "Attenborough" is in its folder, file name, show or title (but not "Richard Attenborough"), or
  2. its show, title or a folder name starts with one of his programmes below, after the usual noise is
     taken off: "BBC", "BBC's", "David Attenborough's", "Attenborough's", "with (Sir) David Attenborough",
     "3D", years, release tags, dots and underscores. So "BBC.Asia.1of7.Beneath.the.Waves.1080p",
     "BBC Earth - Africa 1-Kalahari", "Seven Worlds One Planet (2019)" and "Galapagos 3D" all count.
     Titles that are ordinary words (Life, Africa, Asia, Mammals, The Hunt...) also need the right year
     (±1) or "BBC" in the name; a few (Galapagos, Japan, Wild Britain...) need the year, and anything
     "with <someone else>" (Galapagos with Liz Bonnin, Wild Britain with Ray Mears) never counts.
  Clips under 3 minutes (samples, photo galleries) are left out.

The list of his programmes is his filmography on Wikipedia ("David Attenborough filmography", read
2026-12-11): every series and one-off he wrote, presented or narrated. Shows where he only appeared as a
guest, and anthology strands where he narrated the odd episode (Natural World, Nature, Horizon, Omnibus,
Wildlife on One), are left out, so a whole strand isn't pulled in for one episode.

Used by media_hub (the "person" filter) and tv_hub (the "David Attenborough" mix).
GET /api/hub/attenborough lists what was found, per programme, and his notable programmes not in the library.
"""

from __future__ import annotations

import re
import threading
import time
import unicodedata
from typing import Any, Iterable

PERSON = "David Attenborough"
MIN_SECONDS = 180

# (title, year, alternative names, rule) - rule: "" any match; "bbc": also needs the year (±1) or "BBC"
# in the name; "year": also needs the year (±1); "his": only with "Attenborough" in the name (anthology
# strands where he made some episodes, not all). With a rule, the name must stand alone or be followed
# only by an episode number ("Africa 1-Kalahari" yes, "Kingdom of the Desert", "Life in the Snow" no).
WORKS: list[tuple[str, int, tuple[str, ...], str]] = [
    ("Zoo Quest", 1954, ("Zoo Quest to West Africa", "Zoo Quest to Guiana", "Zoo Quest for a Dragon",
                         "Zoo Quest in Paraguay", "Zoo Quest to Madagascar", "Zoo Quest in Colour"), ""),
    ("Quest for the Paradise Birds", 1957, (), ""),
    ("The People of Paradise", 1960, (), ""),
    ("Travellers' Tales", 1960, (), "year"),
    ("Adventure", 1961, (), "year"),
    ("Quest Under Capricorn", 1963, (), ""),
    ("Attenborough and Animals", 1963, (), ""),
    ("Zambezi", 1965, (), "year"),
    ("Life: East Africa", 1967, (), ""),
    ("The Miracle of Bali", 1969, (), ""),
    ("A Blank on the Map", 1971, (), ""),
    ("Eastwards with Attenborough", 1973, (), ""),
    ("Fabulous Animals", 1975, (), "year"),
    ("The Tribal Eye", 1975, (), ""),
    ("The Discoverers", 1976, (), "year"),
    ("Life on Earth", 1979, (), ""),
    ("The Spirit of Asia", 1980, (), ""),
    ("The Ark in South Kensington", 1981, (), ""),
    ("The Living Planet", 1984, (), ""),
    ("The Million Pound Bird Book", 1985, (), ""),
    ("World Safari", 1986, (), "year"),
    ("Wild Britain", 1986, (), "year"),
    ("Wildlife on One", 1977, (), "his"),
    ("Natural World", 1984, (), "his"),
    ("Wildlife Specials", 1995, ("BBC Wildlife Specials",), "his"),
    ("The First Eden", 1987, (), ""),
    ("Lost Worlds, Vanished Lives", 1989, (), ""),
    ("The Trials of Life", 1990, (), ""),
    ("Life in the Freezer", 1993, (), ""),
    ("Heart of a Nomad", 1994, (), ""),
    ("The Private Life of Plants", 1995, (), ""),
    ("Attenborough in Paradise", 1996, (), ""),
    ("Survival Island", 1996, (), "year"),
    ("Cities of the Wild", 1996, (), "year"),
    ("The Life of Birds", 1998, (), ""),
    ("The Origin of Species: An Illustrated Guide", 1998, (), ""),
    ("Sharks – The Truth", 1999, (), "year"),
    ("Satoyama", 1999, ("Japan's Secret Water Garden", "Japan's Secret Watergarden",
                        "Satoyama II", "Satoyama I"), ""),
    ("State of the Planet", 2000, (), ""),
    ("The Lost Gods of Easter Island", 2000, (), ""),
    ("Living with Dinosaurs", 2000, (), "year"),
    ("The Greatest Wildlife Show on Earth", 2000, (), ""),
    ("The Song of the Earth", 2000, (), ""),
    ("The Blue Planet", 2001, ("Blue Planet",), ""),
    ("Flying Casanovas", 2001, (), ""),
    ("Bowerbirds: The Art of Seduction", 2000, (), ""),
    ("The Amber Time Machine", 2004, (), ""),
    ("The Life of Mammals", 2002, (), ""),
    ("Great Natural Wonders of the World", 2002, (), ""),
    ("Life on Air", 2002, (), ""),
    ("Deep Blue", 2003, (), "year"),
    ("Animal Crime Scene", 2005, (), "year"),
    ("Life in the Undergrowth", 2005, (), ""),
    ("Planet Earth", 2006, ("Planet Earth Diaries", "The Planet Earth Diaries"), ""),
    ("The Truth about Climate Change", 2006, ("Are We Changing Planet Earth", "Can We Save Planet Earth",
                                              "Climate Control"), ""),
    ("Gorillas Revisited", 2006, (), ""),
    ("Climate Change: Britain Under Threat", 2007, (), ""),
    ("Tom Harrisson: The Barefoot Anthropologist", 2007, (), ""),
    ("Attenborough Explores... Our Fragile World", 2007, (), ""),
    ("The Battle to Save the Tiger", 2007, (), ""),
    ("Life in Cold Blood", 2008, (), ""),
    ("Humpbacks: From Fire to Ice", 2008, (), ""),
    ("Tiger: Spy in the Jungle", 2008, (), ""),
    ("Charles Darwin and the Tree of Life", 2009, (), ""),
    ("Nature's Great Events", 2009, ("Nature's Most Amazing Events",), ""),
    ("Uncovering Our Earliest Ancestor: The Link", 2009, (), ""),
    ("Life", 2009, (), "bbc"),
    ("First Life", 2010, (), ""),
    ("The Death of the Oceans?", 2010, ("Death of the Oceans",), ""),
    ("Flying Monsters", 2010, (), ""),
    ("Attenborough's Journey", 2010, (), "year"),
    ("David Attenborough Meets President Obama", 2015, ("Meets President Obama",), ""),
    ("Madagascar", 2011, (), "bbc"),
    ("Attenborough and the Giant Egg", 2011, (), ""),
    ("Desert Seas", 2011, (), "year"),
    ("Frozen Planet", 2011, (), ""),
    ("What a Wonderful World", 2011, (), "year"),
    ("The Bachelor King", 2011, (), "year"),
    ("Ocean Drifters", 2011, (), ""),
    ("The Penguin King", 2012, (), ""),
    ("Secrets of Wild India", 2012, (), ""),
    ("Superfish: Bluefin Tuna", 2012, ("Hot Tuna",), ""),
    ("Kingdom of Plants", 2012, (), ""),
    ("Attenborough's Ark", 2012, (), "year"),
    ("Attenborough: 60 Years in the Wild", 2012, (), ""),
    ("Hummingbirds: Jewelled Messengers", 2012, (), ""),
    ("Galapagos", 2013, (), "year"),
    ("Natural Curiosities", 2013, (), ""),
    ("Africa", 2013, ("Earth Africa",), "bbc"),
    ("Micro Monsters", 2013, (), ""),
    ("Wild Cameramen at Work", 2013, (), ""),
    ("Rise of Animals: Triumph of the Vertebrates", 2013, ("Rise of Animals", "Triumph of the Vertebrates"), ""),
    ("The Forgotten Story of Alfred Russel Wallace", 2013, (), ""),
    ("Wallace and the Birds of Paradise", 2013, (), ""),
    ("Natural History Museum Alive", 2014, (), ""),
    ("Life Story", 2014, (), "bbc"),
    ("Conquest of the Skies", 2015, (), ""),
    ("Paradise Birds", 2015, (), ""),
    ("Wild City", 2015, (), "year"),
    ("The Hunt", 2015, (), "bbc"),
    ("Great Barrier Reef", 2015, (), "bbc"),
    ("Deep Ocean", 2016, (), "year"),
    ("Attenborough and the Giant Dinosaur", 2016, ("Raising the Dinosaur Giant",), ""),
    ("Life That Glows", 2016, ("Light on Earth",), ""),
    ("Passion Projects", 2016, (), ""),
    ("Planet Earth II", 2016, (), ""),
    ("Plants Behaving Badly", 2017, (), ""),
    ("Blue Planet II", 2017, (), ""),
    ("Attenborough and the Giant Elephant", 2017, (), ""),
    ("Empire of the Ants", 2017, ("Attenborough and the Empire of the Ants",), ""),
    ("The Queen's Green Planet", 2018, (), ""),
    ("Attenborough and the Sea Dragon", 2018, (), ""),
    ("Tasmania", 2018, (), "year"),
    ("Dynasties", 2018, ("Meerkat: A Dynasties Special",), ""),
    ("Wild Karnataka", 2019, (), ""),
    ("Our Planet", 2019, (), ""),
    ("Climate Change – The Facts", 2019, (), ""),
    ("Seven Worlds, One Planet", 2019, (), ""),
    ("Hunt for the Giant Squid", 2019, (), "year"),
    ("Extinction: The Facts", 2020, (), ""),
    ("A Life on Our Planet", 2020, (), ""),
    ("A Perfect Planet", 2021, (), ""),
    ("Life in Colour", 2021, (), ""),
    ("Breaking Boundaries: The Science of Our Planet", 2021, (), ""),
    ("The Mating Game", 2021, (), ""),
    ("The Earthshot Prize: Repairing Our Planet", 2021, (), ""),
    ("The Year Earth Changed", 2021, (), ""),
    ("Attenborough and the Mammoth Graveyard", 2021, (), ""),
    ("Wonder of Song", 2022, (), ""),
    ("The Green Planet", 2022, (), ""),
    ("Dinosaurs: The Final Day", 2022, ("Dinosaur Apocalypse",), ""),
    ("Dynasties II", 2022, (), ""),
    ("Prehistoric Planet", 2022, (), ""),
    ("Frozen Planet II", 2022, (), ""),
    ("Wild Isles", 2023, (), "bbc"),
    ("Our Planet II", 2023, (), ""),
    ("Planet Earth III", 2023, (), ""),
    ("Secret World of Sound", 2024, (), ""),
    ("Mammals", 2024, (), "bbc"),
    ("Asia", 2024, (), "bbc"),
    ("Attenborough and the Giant Sea Monster", 2024, (), ""),
    ("Secret Lives of Orangutans", 2024, (), ""),
    ("Ocean", 2025, (), "year"),
    ("Parenthood", 2025, (), "year"),
    ("Kingdom", 2025, (), "bbc"),
    ("Deep Ocean: Kingdom of the Coelacanth", 2025, (), ""),
    ("Secret Garden", 2026, (), "bbc"),
    ("Blue Planet III", 2026, (), ""),
    ("Wild London", 2026, (), "bbc"),
    ("A Gorilla Story", 2026, (), ""),
]

# his best-known programmes, for "not in your library yet" (the rest of the list is mostly one-offs)
NOTABLE = {
    "Zoo Quest", "Life on Earth", "The Living Planet", "The Trials of Life", "Life in the Freezer",
    "The Private Life of Plants", "The Life of Birds", "The Blue Planet", "The Life of Mammals",
    "Life in the Undergrowth", "Planet Earth", "Life in Cold Blood", "Life", "First Life", "Frozen Planet",
    "Africa", "Life Story", "The Hunt", "Planet Earth II", "Blue Planet II", "Dynasties", "Our Planet",
    "Seven Worlds, One Planet", "A Life on Our Planet", "A Perfect Planet", "Life in Colour", "The Green Planet",
    "Frozen Planet II", "Dynasties II", "Prehistoric Planet", "Wild Isles", "Our Planet II", "Planet Earth III",
    "Mammals", "Asia", "Ocean", "Kingdom", "Parenthood", "Secret Garden", "Blue Planet III", "Wild London",
    "Madagascar", "Galapagos", "Kingdom of Plants", "Micro Monsters", "Great Barrier Reef", "Natural Curiosities",
    "Nature's Great Events", "Tiger: Spy in the Jungle", "Wild Karnataka", "Climate Change – The Facts",
    "Extinction: The Facts", "The Mating Game", "Secret World of Sound", "Deep Ocean",
}

_NOISE = re.compile(
    r"\b(?:bbc ?(?:s|earth|two|one|four)?|sir|3d|4k|uhd|hdr|imdb|with (?:sir )?david attenborough|"
    r"david attenboroughs?|attenboroughs)\b")
_RELEASE = re.compile(r"\b(?:\d{3,4}p|x26[45]|h ?26[45]|hevc|xvid|divx|web ?dl|webrip|bluray|bdrip|dvdrip|"
                      r"hdtv|s\d{1,2} ?e\d{1,3}|s\d{1,2}|\d{1,2} ?of ?\d{1,2}|e\d{1,3}|part \d+)\b.*$")
_RICHARD = re.compile(r"(?i)richard\W+attenborough")
_HIS = re.compile(r"(?i)attenborough")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("'", "").replace("’", "")
    s = re.sub(r"[\W_]+", " ", s)
    s = _RELEASE.sub(" ", s)
    s = re.sub(r"\b(?:18|19|20)\d\d\b", " ", s)
    s = _NOISE.sub(" ", s)
    s = re.sub(r"^\s*(?:the|a)\s+", " ", s)  # "The Blue Planet" = "Blue Planet"
    return re.sub(r"\s+", " ", s).strip()


def _key(title: str) -> str:
    return _norm(title)


# normalised name -> (work title, year, rule); longest names first, so "planet earth ii" beats "planet earth"
_NAMES: list[tuple[str, tuple[str, int, str]]] = sorted(
    {(_key(n), (t, y, rule)) for t, y, alts, rule in WORKS for n in (t, *alts) if _key(n)},
    key=lambda kv: -len(kv[0]))


def _years(*texts: Any) -> set[int]:
    out: set[int] = set()
    for t in texts:
        if isinstance(t, int):
            out.add(t)
        elif t:
            out.update(int(y) for y in re.findall(r"(?<!\d)((?:19|20)\d\d)(?!\d)", str(t)))
    return out


def which_work(item: dict[str, Any]) -> str | None:
    """The Attenborough programme this library item belongs to, or None."""
    if (item.get("duration") or MIN_SECONDS) < MIN_SECONDS:
        return None
    path = (item.get("rel_path") or "").replace("\\", "/")
    parts = [p for p in path.split("/") if p][-3:][::-1]  # file name, then its folders (most reliable first)
    show = item.get("show") or ""
    # an episode title says nothing on its own ("The Great Barrier Reef" in Wild Australia with Ray Mears)
    texts = parts + [show] + ([] if show else [item.get("title") or "", item.get("original_title") or ""])
    allt = texts + [item.get("title") or "", item.get("original_title") or ""]
    joined = " ".join(allt)
    his = bool(_HIS.search(joined)) and not _RICHARD.search(joined)
    years = _years(item.get("year"), *allt)
    bbc = bool(re.search(r"(?i)(?<![a-z])bbc", joined))
    for raw in texts:
        n = _norm(raw)
        if not n:
            continue
        for name, (title, year, rule) in _NAMES:
            if n != name and not n.startswith(name + " "):
                continue
            rest = n[len(name):].strip()
            if rest.startswith("with ") or rest.startswith("and "):
                break  # "Galapagos with Liz Bonnin", "Wild Britain with Ray Mears": someone else's
            if rule and rest and not rest[0].isdigit():
                break  # "Kingdom of the Desert" isn't Kingdom
            if rule == "his" and not his:
                break
            if rule in ("bbc", "year") and not any(abs(y - year) <= 1 for y in years) and not (rule == "bbc" and bbc):
                break
            return title
    if his:
        return "Other Attenborough programmes"
    return None


# ---------------------------------------------------------------- which library items are his (cached briefly)

_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "sig": None, "ids": {}}


def matches(conn) -> dict[int, str]:
    """{item id: programme} for every video of his in the library (including unplugged drives)."""
    sig = conn.execute("SELECT COUNT(*), MAX(id), MAX(mtime) FROM media_items WHERE kind = 'video'").fetchone()
    sig = tuple(sig)
    with _lock:
        if _cache["sig"] == sig and time.time() - _cache["at"] < 600:
            return _cache["ids"]
    ids: dict[int, str] = {}
    for r in conn.execute("SELECT id, rel_path, show, title, original_title, year, duration FROM media_items "
                          "WHERE kind = 'video' AND missing = 0"):
        w = which_work(dict(r))
        if w:
            ids[r["id"]] = w
    with _lock:
        _cache.update(at=time.time(), sig=sig, ids=ids)
    return ids


def item_ids(conn) -> list[int]:
    return list(matches(conn))


def report(conn) -> dict[str, Any]:
    """What was found, per programme, and his notable programmes that aren't in the library."""
    m = matches(conn)
    per: dict[str, int] = {}
    for w in m.values():
        per[w] = per.get(w, 0) + 1
    year = {t: y for t, y, _a, _r in WORKS}
    found = sorted(per.items(), key=lambda kv: (year.get(kv[0], 9999), kv[0]))
    missing = sorted((t for t in NOTABLE if t not in per), key=lambda t: year.get(t, 0))
    return {"person": PERSON, "videos": len(m),
            "programmes": [{"title": t, "year": year.get(t), "videos": n} for t, n in found],
            "not_in_library": [{"title": t, "year": year.get(t)} for t in missing]}
