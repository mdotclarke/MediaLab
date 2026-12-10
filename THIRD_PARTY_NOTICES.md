# Third-party notices

This repository contains MediaLab's own code, documentation and screenshots, plus two open-source fonts
(below). No other third-party code, images, models or data files are bundled in it.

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

## Fonts (bundled in `app/fonts/`)

| Font | Copyright | Licence |
|---|---|---|
| Fraunces (latin and latin-ext subsets, WOFF2) | The Fraunces Project Authors | SIL Open Font License 1.1, [OFL-Fraunces.txt](app/fonts/OFL-Fraunces.txt) |
| Inter (latin and latin-ext subsets, WOFF2) | The Inter Project Authors | SIL Open Font License 1.1, [OFL-Inter.txt](app/fonts/OFL-Inter.txt) |

The fonts are unmodified apart from subsetting, and are not sold on their own. Some pages also name system
fonts (Georgia, Palatino, Segoe UI, Roboto, system-ui), which are not bundled.

## Screenshots

`docs/screenshots/` shows a library made by `tools/make_demo_library.py`: generated test patterns, tones and
gradients with made-up titles. They contain no real films, music, photos or artwork.
