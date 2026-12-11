"""The David Attenborough channel finds his programmes under their many names, and nobody else's. Offline.

Run:  python -m pytest tests/test_attenborough.py
"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import attenborough as A  # noqa: E402


def w(path, show=None, title=None, year=None, duration=3000):
    return A.which_work({"rel_path": path, "show": show, "title": title, "year": year, "duration": duration})


def test_his_programmes_under_other_names():
    assert w("Videos/BBC.Asia.1of7.Beneath.the.Waves.1080p.HDTV.x265.AAC.MVGroup.org.mkv", "Asia", year=2024) == "Asia"
    assert w("Videos/BBC Earth - Africa/BBC Earth - Africa 1-Kalahari.mkv", "Earth") == "Africa"
    assert w("Videos/David.Attenboroughs.Kingdom.of.Plants.Part.2.1080p.HDTV.x264-FiSH.mkv") == "Kingdom of Plants"
    assert w("D/Seven Worlds One Planet (2019) IMDB 9.3 Silence/S01E01 Antarctica.mkv", "Seven Worlds, One Planet") \
        == "Seven Worlds, One Planet"
    assert w("D/Galapagos 3D (2013) IMDB 8.6/S01E01 Origin IMDB 8.5.mkv", "Galapagos with David Attenborough") == "Galapagos"
    assert w("D/Mammals (2024) IMDB 8.6 NTb/S01E01 Dark IMDB 8.7.mkv", "The Life of Mammals") == "Mammals"
    assert w("Videos/Natures.Most.Amazing.Events.2009.E01.mkv") == "Nature's Great Events"


def test_not_his():
    assert w("Videos/BBC.Galapagos.with.Liz.Bonnin.1of3.Cauldron.of.Life.720p.mkv", "Galapagos", year=2017) is None
    assert w("Videos/BBC.Lost.Kingdoms.of.South.America.4of4.Kingdom.of.the.Desert.720p.mkv",
             "Lost Kingdoms of South America", "Kingdom of the Desert", 2013) is None
    assert w("Videos/BBC.Life.in.the.Snow.1080p.HDTV.x264.AAC.MVGroup.org.mkv", title="BBC Life in the Snow") is None
    assert w("Videos/Wild.Australia.with.Ray.Mears.E01.Reef.mkv", "Wild Australia with Ray Mears",
             "The Great Barrier Reef", 2016) is None
    assert w("Videos/ITV.Wild.Britain.with.Ray.Mears.Series.1.1of6.Deciduous.Forest.avi", "Wild Britain with Ray Mears") is None
    assert w("Films/Gandhi (1982) dir Richard Attenborough/Gandhi.mkv") is None
    assert w("Videos/Nature S44E04 Jaguar Beach 1080p.mkv", "Nature", year=2025) is None


def test_short_clips_left_out():
    assert w("D/David Attenborough; A Life on Our Planet (2020)/Featurettes/Photo Galary.mkv", duration=120) is None
