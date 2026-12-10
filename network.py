"""
MediaLab on the home network: phones, tablets and the TV.

Off by default: MediaLab answers only this laptop (127.0.0.1). Switch "Phones and TV" on in Settings and
restart MediaLab, and it listens on the home network too. Even then it only answers devices on private
home-network addresses (192.168.x.x, 10.x.x.x and the like); anything else gets a polite no.

Windows also needs one firewall rule letting other devices in, on private (home) networks only.
allow-medialab-on-home-network.bat adds it; it asks for administrator rights.

Adds /api/network.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import music_hub

router = APIRouter(prefix="/api/network", tags=["network"])
RULE_NAME = "MediaLab (home network)"


def lan_wanted() -> bool:
    return music_hub.setting("lan_access", "0") == "1"


def bind_host() -> str:
    """What to listen on: MEDIALAB_HOST wins; otherwise the setting."""
    env = os.getenv("MEDIALAB_HOST", "").strip()
    if env:
        return env
    return "0.0.0.0" if lan_wanted() else "127.0.0.1"


RUNNING = {"host": None, "port": None}


# adapters a phone can't reach MediaLab through: virtual machines, containers and VPN tunnels
_VIRTUAL = re.compile(r"(?i)virtualbox|vmware|hyper-v|vethernet|wsl|docker|loopback|tap-|tap |tun\b|wintun|wireguard|openvpn|"
                      r"tailscale|zerotier|hamachi|npcap|proton|nordlynx|nordvpn|expressvpn|mullvad|surfshark|cisco anyconnect|"
                      r"fortinet|globalprotect|pangp|juniper|vpn|bluetooth|host-only")


def _windows_interfaces() -> list[dict[str, Any]]:
    ps = ("Get-NetIPConfiguration | ForEach-Object { [pscustomobject]@{ alias = $_.InterfaceAlias; desc = $_.InterfaceDescription; "
          "ip = @($_.IPv4Address | ForEach-Object { $_.IPAddress }); gw = [bool]$_.IPv4DefaultGateway; "
          "media = [string]$_.NetAdapter.PhysicalMediaType; up = ([string]$_.NetAdapter.Status -eq 'Up') } } | ConvertTo-Json -Compress")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(r.stdout or "[]")
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    out = []
    for d in data:
        ips = d.get("ip") or []
        if isinstance(ips, str):
            ips = [ips]
        for ip in ips:
            out.append({"ip": ip, "name": d.get("alias") or "", "desc": d.get("desc") or "", "gateway": bool(d.get("gw")),
                        "media": d.get("media") or "", "up": d.get("up", True)})
    return out


def lan_interfaces() -> list[dict[str, Any]]:
    """This computer's home-network addresses, best first, each with the adapter it belongs to.

    The Wi-Fi or Ethernet adapter that has a router (default gateway) comes first. VirtualBox/VMware/Hyper-V
    adapters and VPN tunnels are marked virtual: a phone can't reach MediaLab through them.
    """
    found: list[dict[str, Any]] = _windows_interfaces() if sys.platform == "win32" else []
    if not found:
        ips: set[str] = set()
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ips.add(info[4][0])
        except OSError:
            pass
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("192.0.2.1", 80))  # TEST-NET: nothing is sent
            ips.add(s.getsockname()[0])
            s.close()
        except OSError:
            pass
        found = [{"ip": a, "name": "", "desc": "", "gateway": False, "media": "", "up": True} for a in ips]
    out = []
    for f in found:
        try:
            ip = ipaddress.ip_address(f["ip"])
        except ValueError:
            continue
        if not ip.is_private or ip.is_loopback or ip.is_link_local:
            continue
        label = f"{f['name']} {f['desc']}"
        f["virtual"] = bool(_VIRTUAL.search(label)) or f["ip"].startswith("192.168.56.")  # VirtualBox's usual range
        media = (f["media"] or "").lower()
        f["kind"] = "Wi-Fi" if "802.11" in media or "wi-fi" in label.lower() or "wireless" in label.lower() else \
                    "Ethernet" if "802.3" in media or "ethernet" in f["name"].lower() else "Other"
        out.append(f)
    out.sort(key=lambda f: (f["virtual"], not f.get("up", True), not f["gateway"], f["kind"] == "Other",
                            not f["ip"].startswith("192.168."), f["ip"]))
    chosen = music_hub.setting("lan_address", "")
    if chosen:
        out.sort(key=lambda f: f["ip"] != chosen)
    return out


def lan_addresses() -> list[str]:
    """What a phone would type: the real home-network addresses, best first (virtual adapters left out)."""
    ifs = lan_interfaces()
    good = [f["ip"] for f in ifs if not f["virtual"]]
    return good or [f["ip"] for f in ifs]


def firewall_rule_present() -> bool | None:
    if sys.platform != "win32":
        return None
    try:
        r = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", f"name={RULE_NAME}"],
                           capture_output=True, text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode == 0 and RULE_NAME in (r.stdout or "")
    except Exception:
        return None


def network_is_private() -> bool | None:
    """Windows treats a network as Public or Private; the rule only opens Private (home) networks."""
    if sys.platform != "win32":
        return None
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", "(Get-NetConnectionProfile).NetworkCategory"],
                           capture_output=True, text=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        cats = [c.strip() for c in (r.stdout or "").splitlines() if c.strip()]
        return any(c in ("Private", "DomainAuthenticated") for c in cats) if cats else None
    except Exception:
        return None


# ---------------------------------------------------------------- only home-network devices

def _allowed(client: str | None) -> bool:
    if not client:
        return True
    try:
        ip = ipaddress.ip_address(client.split("%")[0])
    except ValueError:
        return client in ("testclient", "localhost")
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_private or ip.is_link_local


def install(app) -> None:
    @app.middleware("http")
    async def home_network_only(request: Request, call_next):
        client = request.client.host if request.client else None
        if not _allowed(client):
            return JSONResponse({"detail": "MediaLab only answers devices on your home network."}, status_code=403)
        return await call_next(request)


# ---------------------------------------------------------------- API

@router.get("")
def get_network(request: Request):
    port = RUNNING["port"] or int(os.getenv("MEDIALAB_PORT", "8000"))
    host = RUNNING["host"] or bind_host()
    listening_lan = host in ("0.0.0.0", "::")
    ifs = lan_interfaces()
    addrs = [f["ip"] for f in ifs if not f["virtual"]] or [f["ip"] for f in ifs]
    return {
        "interfaces": ifs,
        "chosen": music_hub.setting("lan_address", ""),
        "lan_wanted": lan_wanted(),
        "listening_on_lan": listening_lan,
        "restart_needed": lan_wanted() != listening_lan and not os.getenv("MEDIALAB_HOST"),
        "set_by_env": bool(os.getenv("MEDIALAB_HOST")),
        "port": port,
        "addresses": addrs,
        "urls": [f"http://{a}:{port}/" for a in addrs],
        "tv_urls": [f"http://{a}:{port}/tv" for a in addrs],
        "firewall_rule": firewall_rule_present(),
        "network_private": network_is_private(),
        "windows": sys.platform == "win32",
        "you_are": request.client.host if request.client else None,
    }


class NetBody(BaseModel):
    lan: bool | None = None
    address: str | None = None  # the address to show on the QR code ("" = pick automatically)


@router.post("")
def set_network(body: NetBody, request: Request):
    if body.lan is not None:
        music_hub.set_setting("lan_access", "1" if body.lan else "0")
    if body.address is not None:
        a = body.address.strip()
        if a and a not in {f["ip"] for f in lan_interfaces()}:
            raise HTTPException(status_code=400, detail="That isn't one of this computer's addresses.")
        music_hub.set_setting("lan_address", a)
    return get_network(request)
