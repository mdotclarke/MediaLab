"""Start the whole app against an empty, temporary database and check every page and the main APIs answer."""
import importlib
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("medialab")
    os.environ.update(MEDIALAB_DB_PATH=str(tmp / "app.db"), MEDIALAB_CACHE_DIR=str(tmp / "cache"),
                      MEDIALAB_BACKUP_DIR=str(tmp / "backups"), MEDIALAB_NO_BACKGROUND="1", MEDIALAB_NO_DRIVE_WATCH="1")
    sys.path.insert(0, str(ROOT))
    from fastapi.testclient import TestClient
    medialab = importlib.import_module("medialab")
    with TestClient(medialab.app) as c:
        yield c


PAGES = ["/library", "/library/music", "/library/photos", "/library/organise", "/library/remote", "/tv", "/settings",
         "/app/menu.js", "/app/theme.css", "/app/fonts/inter-latin.woff2"]
APIS = ["/api/health", "/api/hub/sources", "/api/hub/items", "/api/tv/home", "/api/music/albums", "/api/music/playlists",
        "/api/photos/status", "/api/network", "/api/medialab/status", "/api/backup", "/api/video/settings",
        "/api/tv/remote/state", "/api/categories", "/api/hub/categories", "/api/hub/attenborough"]


@pytest.mark.parametrize("path", PAGES + APIS)
def test_answers(client, path):
    assert client.get(path).status_code == 200


def test_home_redirects(client):
    assert client.get("/", follow_redirects=False).headers["location"] == "/library"
    tv = client.get("/", headers={"user-agent": "Mozilla/5.0 (SMART-TV; Tizen 6.0)"}, follow_redirects=False)
    assert tv.headers["location"] == "/tv"


def test_add_folder_source(client, tmp_path):
    (tmp_path / "Films" / "Example (2020)").mkdir(parents=True)
    r = client.post("/api/hub/sources", json={"path": str(tmp_path), "label": "Test", "scan": False})
    assert r.status_code == 201
    assert any(s["label"] == "Test" for s in client.get("/api/hub/sources").json()["sources"])


def test_other_sites_cannot_change_things(client):
    r = client.post("/api/backup", headers={"origin": "https://example.org", "sec-fetch-site": "cross-site"})
    assert r.status_code in (401, 403)
