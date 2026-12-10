"""
A PIN for changes made from phones and the TV.

The laptop itself never asks. Other devices on the home network can watch, browse and send photos from a
phone freely, but anything that changes MediaLab (settings, Tidy-up, drives, edits) needs the PIN,
entered once per device. The device then gets a cookie that keeps it unlocked for a year, until "Forget
unlocked devices" in Settings -> Phones and TV.

  - Until a PIN is set, other devices can't change anything; set it on the laptop in Settings -> Phones and TV.
  - Five wrong tries from one device lock it out for five minutes.
  - The PIN is stored salted and hashed (PBKDF2) in app.db; device keys are stored hashed too.

Imported by medialab.py (installed by security.py's middleware order: after the Host check).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
import socket
import time
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import music_hub

router = APIRouter(prefix="/api/pin", tags=["pin"])
COOKIE = "medialab_device"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

# Watching, browsing and phone uploads stay open: these change only playback state, or send a phone's photos.
OPEN = [
    ("POST", re.compile(r"^/api/tv/progress/\d+$")),
    ("POST", re.compile(r"^/api/tv/remote/tv/[A-Za-z0-9_-]+/(state|bye)$")),  # a screen saying what it's playing (phones' commands need the PIN)
    ("POST", re.compile(r"^/api/music/played/\d+$")),
    ("POST", re.compile(r"^/api/photos/slideshow$")),         # a search, sent as POST
    ("POST", re.compile(r"^/api/photos/smooth/\d+$")),        # asks for a smooth copy to play
    ("POST", re.compile(r"^/api/photos/upload/file$")),       # From your phone
    ("POST", re.compile(r"^/api/photos/upload/check$")),      # From your phone: which are backed up (a lookup)
    ("POST", re.compile(r"^/api/videos/details$")),           # a lookup, sent as POST
    ("POST", re.compile(r"^/api/pin/unlock$")),
]

_fails: dict[str, list[float]] = {}
_own: set[str] = set()


def _conn():
    return music_hub._conn()


def ensure_schema() -> None:
    with _conn() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS pin_devices (
            key_hash TEXT PRIMARY KEY, name TEXT, ip TEXT, unlocked_at TEXT NOT NULL, last_seen TEXT)""")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hash_pin(pin: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, 200_000).hex()


def pin_is_set() -> bool:
    return bool(music_hub.setting("lan_pin_hash", ""))


def _check_pin(pin: str) -> bool:
    stored, salt = music_hub.setting("lan_pin_hash", ""), music_hub.setting("lan_pin_salt", "")
    if not stored or not salt:
        return False
    return hmac.compare_digest(_hash_pin(pin, bytes.fromhex(salt)), stored)


def _own_addresses() -> set[str]:
    if not _own:
        _own.update({"127.0.0.1", "::1"})
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None):
                _own.add(info[4][0])
        except OSError:
            pass
    return _own


def is_laptop(request: Request) -> bool:
    host = request.client.host if request.client else ""
    if not host or host in ("testclient",):
        return True
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if ip.is_loopback:
            return True
        return str(ip) in _own_addresses()
    except ValueError:
        return False


def _device_ok(request: Request) -> bool:
    key = request.cookies.get(COOKIE)
    if not key:
        return False
    h = hashlib.sha256(key.encode()).hexdigest()
    with _conn() as conn:
        row = conn.execute("SELECT 1 FROM pin_devices WHERE key_hash = ?", (h,)).fetchone()
        if row:
            conn.execute("UPDATE pin_devices SET last_seen = ? WHERE key_hash = ?", (_now(), h))
    return bool(row)


def needs_pin(request: Request) -> bool:
    if request.method in SAFE_METHODS or is_laptop(request):
        return False
    path = request.url.path
    if any(m == request.method and rx.match(path) for m, rx in OPEN):
        return False
    return not _device_ok(request)


def refusal() -> JSONResponse:
    if pin_is_set():
        return JSONResponse({"detail": "Enter the MediaLab PIN on this device to make changes.", "pin": "needed"}, status_code=401)
    return JSONResponse({"detail": "Changes can only be made on the laptop until a PIN is set there (Settings → Phones and TV).",
                         "pin": "not_set"}, status_code=403)


# ---------------------------------------------------------------- API

class UnlockBody(BaseModel):
    pin: str


class SetBody(BaseModel):
    pin: str


@router.get("")
def get_pin(request: Request):
    ensure_schema()
    laptop = is_laptop(request)
    out = {"set": pin_is_set(), "laptop": laptop, "unlocked": laptop or _device_ok(request)}
    if laptop:
        with _conn() as conn:
            out["devices"] = [dict(r) for r in conn.execute(
                "SELECT name, ip, unlocked_at, last_seen FROM pin_devices ORDER BY unlocked_at DESC")]
    return out


@router.post("/unlock")
def unlock(body: UnlockBody, request: Request):
    ensure_schema()
    ip = request.client.host if request.client else "?"
    now = time.time()
    recent = [t for t in _fails.get(ip, []) if now - t < 300]
    _fails[ip] = recent
    if len(recent) >= 5:
        raise HTTPException(status_code=429, detail="Too many wrong tries. Wait five minutes and try again.")
    if not pin_is_set():
        raise HTTPException(status_code=403, detail="No PIN is set yet. Set one on the laptop in Settings → Phones and TV.")
    if not _check_pin(body.pin.strip()):
        recent.append(now)
        raise HTTPException(status_code=403, detail="That PIN isn't right.")
    key = secrets.token_urlsafe(32)
    ua = (request.headers.get("user-agent") or "")[:200]
    with _conn() as conn:
        conn.execute("INSERT INTO pin_devices(key_hash, name, ip, unlocked_at, last_seen) VALUES(?, ?, ?, ?, ?)",
                     (hashlib.sha256(key.encode()).hexdigest(), ua, ip, _now(), _now()))
    res = JSONResponse({"unlocked": True})
    res.set_cookie(COOKIE, key, max_age=365 * 24 * 3600, httponly=True, samesite="strict", path="/")
    return res


def _laptop_only(request: Request) -> None:
    if not is_laptop(request):
        raise HTTPException(status_code=403, detail="The PIN can only be set or cleared on the laptop.")


@router.post("")
def set_pin(body: SetBody, request: Request):
    _laptop_only(request)
    pin = body.pin.strip()
    if not re.fullmatch(r"\d{4,8}", pin):
        raise HTTPException(status_code=400, detail="Use 4 to 8 digits.")
    salt = secrets.token_bytes(16)
    music_hub.set_setting("lan_pin_salt", salt.hex())
    music_hub.set_setting("lan_pin_hash", _hash_pin(pin, salt))
    return {"set": True}


@router.delete("/devices")
def forget_devices(request: Request):
    _laptop_only(request)
    ensure_schema()
    with _conn() as conn:
        n = conn.execute("DELETE FROM pin_devices").rowcount
    return {"forgotten": n}
