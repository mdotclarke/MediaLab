# MediaLab

A self-hosted home media server for the films, shows, music and photos on your own drives. One Python
process serves a library, a music player, a photo timeline with smart search, a file organiser, and a
10-foot TV interface that works with a remote, to any browser in the house.

![Library](docs/screenshots/library.png)

| Music | Photos |
|---|---|
| ![Music](docs/screenshots/library-music.png) | ![Photos](docs/screenshots/library-photos.png) |

| TV view | Phone as TV remote |
|---|---|
| ![TV](docs/screenshots/tv.png) | ![TV remote](docs/screenshots/library-remote.png) |

![Settings](docs/screenshots/settings.png)

*Screenshots use the generated demo library (`tools/make_demo_library.py`): test patterns, tones and
gradients with made-up titles.*

## What it does

- **Library**: point it at drives or folders and it catalogues every video and song, cleans up messy file
  names into titles, groups episodes into shows and seasons, and sorts everything by type and genre. Drives
  that are unplugged are remembered and come back when plugged in again; nothing is deleted while a drive
  is away.
- **TV and films**: show, season and episode details from TVmaze and, with your own key, TMDB. Matches are
  used straight away only when they are unambiguous; otherwise you pick from a short list.
- **Music**: albums and artists from your tags and folders, with missing covers, years and genres filled in
  from MusicBrainz / Cover Art Archive and other open sources. Generated playlists (genre, decade, mood,
  most played) and your own.
- **Photos**: a timeline from EXIF dates, favourites, tags, hidden folders and slideshows. Optional smart
  search ("dog on the beach, snow 2023"), places and near-duplicate detection run **locally** with a CLIP
  model on ONNX Runtime; no photo leaves the computer.
- **Tidy-up**: renames and moves files into a clean Shows / Films / Music layout, always with a preview first
  and a full Undo log.
- **Playback**: plays the original file when the device can; otherwise remuxes (copies the picture
  untouched into a container the device accepts) or, only when needed, transcodes with ffmpeg, using the
  hardware encoder when one is available. Live conversions are capped and stopped when nobody is watching.
- **TV view** (`/tv`): a remote-friendly interface with Continue watching, one-press mixes, show pages and
  watch progress shared across every device.
- **Phone as a remote** (`/library/remote`): see what the TV is playing, pause, seek, skip, and queue things
  to play now, next or last. The TV long-polls for commands; nothing is stored.
- **Phones and TV on the home network**: off by default. When on, only private (home) network addresses are
  served, and an optional PIN is needed before another device can change anything.
- **Reliability**: a nightly SQLite online backup of the database (newest 7 kept), a Status page with
  background jobs, free disk space and recent problems.

## How it is built

- **Backend**: Python 3.11+, FastAPI, SQLite (WAL mode). `core.py` holds the app and database; each feature
  is a module with its own router (`media_hub`, `music_hub`, `photos`, `tv_hub`, `organiser`, `playback`,
  ...), wired together in `medialab.py`.
- **Background work**: drive detection, scanning, metadata lookup and thumbnailing run in worker threads
  that pause while something is being watched and stop cleanly on shutdown.
- **Frontend**: dependency-free HTML, CSS and JavaScript pages served by the same process; no build step.
  One shared theme (`app/theme.css`) with self-hosted Fraunces and Inter fonts.
- **Security**: a Host-header check against DNS rebinding, same-origin checks on every request that changes
  something, no CORS, a private-address guard for home-network mode, and PBKDF2-hashed PINs.
- **Media**: ffmpeg / ffprobe for probing, remuxing and transcoding; Pillow (and pillow-heif) for photos.

## Run it

Requirements: Python 3.11 or newer and [ffmpeg](https://ffmpeg.org/) on your PATH.

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt        # Windows: .venv\Scripts\pip install -r requirements.txt
python medialab.py                                # then open http://127.0.0.1:8000
```

To try it without your own media:

```bash
python tools/make_demo_library.py demo-media
```

then add the `demo-media/Videos`, `demo-media/Music` and `demo-media/Photos` folders in
**Library → Drives & folders**.

Tests: `pip install pytest httpx && pytest`.

### Settings

| Variable | Default | What it does |
|---|---|---|
| `MEDIALAB_PORT` | `8000` | Port to listen on |
| `MEDIALAB_HOST` | `127.0.0.1` | Address to listen on (overrides the Phones and TV setting) |
| `MEDIALAB_DB_PATH` | `app.db` | The SQLite database |
| `MEDIALAB_BACKUP_DIR` / `MEDIALAB_BACKUP_KEEP` | `backups/`, `7` | Nightly database backups |
| `MEDIALAB_CONTACT` | | Contact text sent in the User-Agent to MusicBrainz, as their API asks |

API keys for TMDB, Discogs, Last.fm and AcoustID are optional and are entered in Settings; they are stored
only in the local database.

## Data sources and credits

MediaLab looks up metadata from public APIs. Only show, film, album and artist names are sent, never files.
Each service has its own terms; use your own keys where they are needed.

- Show details: [TVmaze](https://www.tvmaze.com/api) (CC BY-SA).
- Film and show details: [TMDB](https://www.themoviedb.org/). *This product uses the TMDB API but is not
  endorsed or certified by TMDB.*
- Music: [MusicBrainz](https://musicbrainz.org/) and [Cover Art Archive](https://coverartarchive.org/),
  iTunes Search, Deezer, TheAudioDB, Wikidata, and optionally Discogs, Last.fm and AcoustID.
- Smart photo search: the [CLIP ViT-B/32](https://huggingface.co/Xenova/clip-vit-base-patch32) ONNX model
  (downloaded on first use, not included here) and place names from [GeoNames](https://www.geonames.org/)
  (CC BY 4.0).

MediaLab is for media you own. It does not download, stream or share media from the internet.

## Licence

[MIT](LICENSE). Dependencies, data sources and models are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
