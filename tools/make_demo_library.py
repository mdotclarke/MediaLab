"""Make a small demo library of generated media, so MediaLab can be tried (and screenshotted) without
anyone's real films, music or photos.

    python tools/make_demo_library.py demo-media

Needs ffmpeg on PATH (for the videos and songs) and Pillow (for the photos and covers). Everything it makes
is generated here: test patterns, sine tones and gradients, with made-up titles.
"""
from __future__ import annotations

import colorsys
import random
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

SHOWS = {"Harbour Lights": 2, "The Quiet Workshop": 1}          # show -> seasons (3 episodes each)
FILMS = ["Northern Line (2019)", "A Field of Lanterns (2021)", "Paper Boats (2016)"]
DOCS = ["Rivers of Stone (2020)"]
ALBUMS = {("The Example Ensemble", "Blue Hours", 2018): ["Morning Tide", "Glasshouse", "Long Way Round", "Lamplight"],
          ("Mara Vell", "Slow Signals", 2022): ["Northern Static", "Paper Moon", "Copper Wire"],
          ("Kettle & Pine", "Weekend Radio", 2015): ["Saturday", "Driftwood", "Kitchen Dance", "Sunday Late"]}
PHOTO_COUNT = 18


def ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def video(path: Path, label: str, seconds: int = 6) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    hue = random.random()
    r, g, b = (int(c * 255) for c in colorsys.hsv_to_rgb(hue, 0.45, 0.55))
    ff("-f", "lavfi", "-i", f"color=c=0x{r:02x}{g:02x}{b:02x}:s=1280x720:d={seconds}",
       "-f", "lavfi", "-i", f"sine=frequency={220 + int(hue * 440)}:duration={seconds}",
       "-vf", "drawgrid=w=80:h=80:t=1:c=white@0.12", "-shortest",
       "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-metadata", f"title={label}", str(path))


def cover(path: Path, title: str, artist: str) -> None:
    hue = random.random()
    img = Image.new("RGB", (600, 600))
    d = ImageDraw.Draw(img)
    for y in range(600):
        r, g, b = colorsys.hsv_to_rgb((hue + y / 2400) % 1, 0.5, 0.35 + y / 1500)
        d.line([(0, y), (600, y)], fill=(int(r * 255), int(g * 255), int(b * 255)))
    font = ImageFont.load_default(size=44) if hasattr(ImageFont, "load_default") else None
    d.text((40, 440), title, fill="white", font=font)
    d.text((40, 500), artist, fill=(235, 225, 210), font=ImageFont.load_default(size=28))
    img.save(path, quality=90)


def song(path: Path, artist: str, album: str, year: int, n: int, title: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ff("-f", "lavfi", "-i", f"sine=frequency={180 + n * 55}:duration=20", "-c:a", "libmp3lame", "-q:a", "6",
       "-metadata", f"title={title}", "-metadata", f"artist={artist}", "-metadata", f"album_artist={artist}",
       "-metadata", f"album={album}", "-metadata", f"date={year}", "-metadata", f"track={n}",
       "-metadata", "genre=Indie", str(path))


def photo(path: Path, when: datetime, i: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    hue = (i * 0.137) % 1
    img = Image.new("RGB", (1600, 1067))
    d = ImageDraw.Draw(img)
    for y in range(1067):
        r, g, b = colorsys.hsv_to_rgb(hue, 0.35 + y / 4000, 0.9 - y / 1800)
        d.line([(0, y), (1600, y)], fill=(int(r * 255), int(g * 255), int(b * 255)))
    for _ in range(6):
        x, y, s = random.randint(0, 1500), random.randint(500, 1000), random.randint(80, 300)
        d.ellipse([x, y, x + s, y + s // 2], fill=(30, 40, 35))
    exif = Image.Exif()
    exif[0x0132] = when.strftime("%Y:%m:%d %H:%M:%S")     # DateTime
    img.save(path, quality=85, exif=exif)


def main(out: Path) -> None:
    if not shutil.which("ffmpeg"):
        raise SystemExit("ffmpeg is needed: install it and try again.")
    random.seed(7)
    for show, seasons in SHOWS.items():
        for s in range(1, seasons + 1):
            for e in range(1, 4):
                video(out / "Videos" / "Shows" / show / f"Season {s}" / f"{show} S{s:02d}E{e:02d}.mp4", f"{show} {s}x{e}")
    for f in FILMS:
        video(out / "Videos" / "Films" / f / f"{f}.mp4", f)
    for f in DOCS:
        video(out / "Videos" / "Documentaries" / f"{f}.mp4", f)
    for (artist, album, year), tracks in ALBUMS.items():
        folder = out / "Music" / artist / f"{album} ({year})"
        for n, t in enumerate(tracks, 1):
            song(folder / f"{n:02d} - {t}.mp3", artist, album, year, n, t)
        cover(folder / "cover.jpg", album, artist)
    start = datetime(2024, 6, 1, 10, 0)
    for i in range(PHOTO_COUNT):
        when = start + timedelta(days=i * 9, hours=i)
        photo(out / "Photos" / f"{when:%Y}" / f"{when:%Y-%m}" / f"IMG_{1000 + i}.jpg", when, i)
    print(f"Demo library made in {out.resolve()}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "demo-media"))
