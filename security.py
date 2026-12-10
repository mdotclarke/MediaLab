"""
Only MediaLab's own pages can use MediaLab.

Two checks, on every request:

1. The Host header must be this computer: an address typed as numbers (127.0.0.1, 192.168.1.20, [::1]),
   "localhost", or this computer's own name (with .local, .lan or .home). This stops "DNS rebinding", where a web
   page on some other site's name is quietly pointed at 127.0.0.1 to read MediaLab. More names can be added
   with MEDIALAB_ALLOWED_HOSTS (comma-separated).
2. A request that changes something (POST, PUT, PATCH, DELETE) must come from a MediaLab page. Browsers say
   where a request came from in the Origin and Sec-Fetch-Site headers; a request sent by a page on another site
   is turned down. Tools that send neither header (scripts, curl) still work from this computer.

The engine used to allow every website through CORS (allow_origins=["*"]). medialab.py removes that, so other
sites can no longer read MediaLab's answers either.

"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse

log = logging.getLogger("medialab.security")

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_SUFFIXES = ("", ".local", ".lan", ".home", ".localdomain")


def _own_names() -> set[str]:
    names = {"localhost", "testserver"}   # testserver: FastAPI's test client
    try:
        h = socket.gethostname().lower()
        names |= {h + s for s in _SUFFIXES}
        short = h.split(".")[0]
        names |= {short + s for s in _SUFFIXES}
    except OSError:
        pass
    extra = os.getenv("MEDIALAB_ALLOWED_HOSTS") or ""
    names |= {x.strip().lower() for x in extra.split(",") if x.strip()}
    return names


OWN_NAMES = _own_names()


def _split_host(value: str) -> str:
    """'192.168.1.5:8000' -> '192.168.1.5'; '[::1]:8000' -> '::1'; 'Desktop:8000' -> 'desktop'."""
    v = (value or "").strip().lower()
    if v.startswith("["):
        return v[1:v.find("]")] if "]" in v else v[1:]
    if v.count(":") == 1:
        v = v.split(":")[0]
    return v.rstrip(".")


def host_allowed(host_header: str) -> bool:
    host = _split_host(host_header)
    if not host:
        return True   # HTTP/1.0 clients without a Host header
    try:
        ipaddress.ip_address(host)
        return True   # an address typed as numbers can't be re-pointed by someone else's DNS
    except ValueError:
        pass
    return host in OWN_NAMES or host.endswith(".localhost")


def origin_allowed(request: Request) -> bool:
    """For requests that change something: did a MediaLab page send it?"""
    site = (request.headers.get("sec-fetch-site") or "").lower()
    if site == "cross-site":
        return False
    origin = request.headers.get("origin")
    if origin is None:
        # No Origin: an old TV browser, or a script on this computer. Sec-Fetch-Site (above) still catches
        # modern browsers on other sites.
        return True
    if origin == "null":
        return False
    parts = urlsplit(origin)
    return bool(parts.netloc) and parts.netloc.lower() == (request.headers.get("host") or "").lower()


def install(app) -> None:
    @app.middleware("http")
    async def own_pages_only(request: Request, call_next):
        if not host_allowed(request.headers.get("host", "")):
            log.warning("Turned down a request for host %r", request.headers.get("host"))
            return JSONResponse({"detail": "MediaLab only answers its own address."}, status_code=403)
        if request.method not in SAFE_METHODS and not origin_allowed(request):
            log.warning("Turned down %s %s from %r", request.method, request.url.path, request.headers.get("origin"))
            return JSONResponse({"detail": "Only MediaLab's own pages can change things in MediaLab."}, status_code=403)
        if request.method not in SAFE_METHODS:
            import device_pin   # phones and the TV need the PIN for changes; the laptop never does
            if device_pin.needs_pin(request):
                return device_pin.refusal()
        return await call_next(request)
