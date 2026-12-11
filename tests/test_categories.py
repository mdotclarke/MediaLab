"""Categories: genre tidying, families, decades and cleaner show names. Offline; no database needed.

Run:  python -m pytest tests/test_categories.py
"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import categories as C  # noqa: E402


def test_spellings_become_one():
    assert C.canon(["Hip Hop", "Hiphop", "Hip-Hop"], "audio") == ["Hip-Hop"]
    assert C.canon(["Uk Garage", "Idm", "Jazz+Funk"], "audio") == ["UK Garage", "IDM", "Jazz-Funk"]
    assert C.canon(["Trip Hop", "Drum And Bass"], "audio") == ["Trip-Hop", "Drum & Bass"]


def test_compound_tags_split_and_junk_dropped():
    assert C.canon(["Hip-Hop/Rap"], "audio") == ["Hip-Hop", "Rap"]
    assert C.canon(["Jazz - Funk - Disco - Soul"], "audio") == ["Jazz", "Funk", "Disco", "Soul"]
    assert C.canon(["Other", "Misc", "Genres", "Tru Thoughts", "Music"], "audio") == []
    assert C.canon(["Music", "Diy"], "video") == ["Music", "DIY"]  # Music is a real genre for videos


def test_families():
    assert C.family("Deep House", "audio") == "Electronic"
    assert C.family("Roots Reggae", "audio") == "Reggae & Dub"
    assert C.family("Some New Techno Thing", "audio") == "Electronic"  # unknown genres get a family from their words
    assert C.family("Ocean", "video") == "Nature & science"
    assert "Deep House" in C.members("Electronic", "audio")
    assert C.members("Kids", "video") == ["Kids"]  # kids' things are their own area
    assert C.members("Comedy", "video") == ["Comedy"]


def test_decades():
    assert C.decade_of(1997) == 1990 and C.decade_of(None) is None
    assert C.decade_from_text("90s") == 1990 and C.decade_from_text("1980s") == 1980
    assert C.decade_from_text("the 00s") == 2000 and C.decade_from_text("jazz") is None
    words = C.search_words({"kind": "video", "type": "Film", "year": 1979, "genres": '["Sci-fi"]', "height": 2160})
    for w in ("1970s", "70s", "1979", "movie", "Sci-fi & fantasy", "4k"):
        assert w in words


def test_genres_from_wikidata_labels():
    assert C.from_labels(["nature documentary"]) == ["Nature"]
    assert set(C.from_labels(["comedy-drama television series"])) == {"Comedy", "Drama"}
    assert C.from_labels(["Star Wars fan film"]) == []  # "war" only as a word
    assert C.from_labels(["family sitcom"]) == ["Comedy"]  # family viewing is not children's TV
    assert C.from_labels(["family film"]) == ["Kids"]


def test_show_name_variants():
    import media_enrich as E
    assert E.name_variants("GBBO")[0] == "The Great British Bake Off"
    assert "Lost Land of the Jaguar" in E.name_variants("BBC Lost Land of the Jaguar")
    assert E.name_variants("Louie - The Complete Season 4")[0] == "Louie"
    assert "Rise of Animals: Triumph of the Vertebrates" in E.name_variants("Rise of Animals; Triumph of the Vertebrates")
