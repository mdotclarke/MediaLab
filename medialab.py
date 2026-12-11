"""MediaLab: one home media server for the films, shows, music and photos on your own drives.

    python medialab.py            ->  http://127.0.0.1:8000

  /                 the Library (a TV's browser is sent to /tv)
  /library          films, shows and other videos, by type and genre, with search
  /library/music    albums with covers, artists, genres and playlists
  /library/photos   photos by date, favourites, tags, slideshows and smart search
  /library/organise tidy the files on a drive into Shows / Films / Music, with a preview and Undo
  /tv               a 10-foot view for the television, driven by arrow keys and OK
  /library/remote   the phone as a remote for the TV view: what's playing, controls and a queue
  /settings         drives, metadata sources, phones and TV, status and backups
  /api/...          the JSON API used by the pages above (see /docs)

core.py holds the app and the database; each feature module adds its own router here.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import core
import media_hub
import music_hub
import music_art
import music_playlists
import video_meta
import media_enrich  # categories: tidy genres, families, decades
import tv_hub
import tv_remote
import music_check
import playback
import network
import organiser
import photos
import photo_smart
import security
import db_backup
import status
import transcode  # noqa: F401  (starts the conversion watchdog)

try:
    import device_pin   # optional: a PIN that phones and the TV need before they can change anything
except ImportError:
    device_pin = None

BASE_DIR = Path(__file__).resolve().parent
HUB_DIR = BASE_DIR / "hub"
APP_DIR = BASE_DIR / "app"

app = core.app

_TV_AGENTS = re.compile(r"(?i)tizen|smart-?tv|smarttv|web0s|webos|netcast|hbbtv|bravia|crkey|googletv|android tv|"
                        r"aftb|aftm|afts|aftt|roku|viera|philipstv|vidaa")


def _page(name: str):
    return FileResponse(HUB_DIR / name, headers={"Cache-Control": "no-store"})


def _install() -> None:
    if getattr(app.state, "medialab_installed", False):
        return
    app.state.medialab_installed = True

    # every module's tables, created up front (the library's first, the others refer to it)
    for module in (media_hub, music_hub, music_art, music_playlists, video_meta, organiser, photos, photo_smart, device_pin):
        if module is not None and hasattr(module, "ensure_schema"):
            module.ensure_schema()

    @app.get("/", include_in_schema=False)
    def home(request: Request):
        if _TV_AGENTS.search(request.headers.get("user-agent", "")):
            return RedirectResponse("/tv", status_code=302)
        return RedirectResponse("/library", status_code=302)

    pages = {"/library": "library.html", "/library/videos": "library.html", "/tv": "tv.html",
             "/library/photos": "photos.html", "/library/organise": "organise.html",
             "/library/music": "music.html", "/settings": "settings.html"}
    for path, name in pages.items():
        app.add_api_route(path, (lambda n=name: _page(n)), methods=["GET"], include_in_schema=False)

    @app.get("/library/remote", include_in_schema=False)
    def remote_page():
        return FileResponse(APP_DIR / "remote.html", headers={"Cache-Control": "no-store"})

    @app.get("/remote", include_in_schema=False)
    def remote_short():
        return RedirectResponse("/library/remote", status_code=302)

    # tv_remote before tv_hub: its /api/tv/remote/... routes must win over tv_hub's /api/tv/{...} ones
    for module in (media_hub, music_hub, music_art, music_playlists, video_meta, media_enrich, tv_remote, tv_hub, music_check,
                   playback, network):
        app.include_router(module.router)
    network.install(app)
    security.install(app)
    if device_pin is not None:
        app.include_router(device_pin.router)
        if hasattr(device_pin, "install"):
            device_pin.install(app)

    # Anything streaming a file to a viewer pauses the background disk work (thumbnails, moves, details)
    play_paths = ("/api/hub/stream/", "/api/hub/play/", "/api/photos/file/", "/api/photos/play/", "/api/photos/smooth/")

    @app.middleware("http")
    async def mark_playing(request, call_next):
        p = request.url.path
        if p.startswith(play_paths) and not p.endswith("/thumbnail"):
            media_hub.PLAYING["at"] = time.time()
        if p.startswith(("/api/hub/stream/", "/api/hub/play/")):
            tv_remote.note_stream(request)   # so the phone remote knows what each screen is playing
        else:
            tv_remote.note_request(request)  # and which page each screen has open
        return await call_next(request)

    for module in (organiser, photo_smart, photos, db_backup, status):
        app.include_router(module.router)
    if APP_DIR.is_dir():
        app.mount("/app", StaticFiles(directory=APP_DIR), name="app")
    if HUB_DIR.is_dir():
        app.mount("/hub", StaticFiles(directory=HUB_DIR), name="hub")

    if os.getenv("MEDIALAB_NO_BACKGROUND") != "1":   # tests set this to keep the scanners quiet
        for module in (media_hub, music_hub, music_art, music_playlists, video_meta, media_enrich, photos, photo_smart,
                       db_backup):
            module.start_background()


_install()


def main() -> None:
    import uvicorn

    status.ensure_log_file()
    host = network.bind_host()   # 0.0.0.0 when "Phones and TV" is on in Settings
    port = int(os.getenv("MEDIALAB_PORT", "8000"))
    network.RUNNING.update(host=host, port=port)
    if core._port_is_taken(host, port):
        print(f"\nMediaLab is already running on {host}:{port}. Close it first, then start this again.\n", flush=True)
        raise SystemExit(1)
    print(f"[MediaLab] Library at http://{host}:{port}/library   TV view at http://{host}:{port}/tv", flush=True)
    uvicorn.run(app, host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
