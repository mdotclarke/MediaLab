# Third-party notices

This repository contains only MediaLab's own code, documentation and screenshots. No third-party code,
fonts, images, models or data files are bundled in it.

## Python packages (installed by you from `requirements.txt`, not included here)

| Package | Licence |
|---|---|
| FastAPI | MIT |
| Uvicorn | BSD-3-Clause |
| Pydantic | MIT |
| python-multipart | Apache-2.0 |
| Pillow | MIT-CMU (HPND) |
| pillow-heif | BSD-3-Clause (its wheels include libheif, LGPL-3.0) |
| NumPy | BSD-3-Clause |
| ONNX Runtime | MIT |
| Tokenizers | Apache-2.0 |

## External programs (installed by you, called as separate programs)

- **FFmpeg / ffprobe**: LGPL-2.1+ or GPL depending on the build. MediaLab runs them as separate programs and
  does not include or link them.
- **fpcalc (Chromaprint)**, optional: LGPL-2.1+.

## Downloaded on first use (only if you turn on smart photo search)

- **CLIP ViT-B/32** in ONNX form, from `huggingface.co/Xenova/clip-vit-base-patch32`. CLIP is released by
  OpenAI under the MIT licence.
- **GeoNames** place names (`download.geonames.org`), CC BY 4.0. © GeoNames.

## Online metadata services (only names are sent; each has its own terms)

TVmaze (data CC BY-SA 4.0), TMDB (*this product uses the TMDB API but is not endorsed or certified by TMDB*),
MusicBrainz and Cover Art Archive, iTunes Search API, Deezer API, TheAudioDB, Wikidata (CC0), and optionally
Discogs, Last.fm and AcoustID with your own keys. Artwork and details fetched from them are stored only in
your local database and cache, never in this repository.

## Fonts

None are bundled. The pages name system fonts (Iowan Old Style, Palatino, Georgia, Segoe UI, Roboto,
system-ui) and use whatever the viewing device already has.

## Screenshots

`docs/screenshots/` shows a library made by `tools/make_demo_library.py`: generated test patterns, tones and
gradients with made-up titles. They contain no real films, music, photos or artwork.
