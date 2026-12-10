"""
MediaLab playback at full picture quality.

The TV and phones get the original file whenever they can play it (MediaLab never shrinks a picture).
Only when a device can't, the file is converted on the fly by ffmpeg, as little as possible:

  remux    the picture is copied untouched (same pixels, same resolution), only the wrapper changes,
           e.g. MKV -> MP4, and the sound is made AAC if the device can't play it (DTS, TrueHD…)
  convert  for pictures the device can't decode at all (old AVI/DivX, MPEG-2, VC-1, or HEVC on a phone
           that lacks it): H.264 at the original resolution, high quality (CRF 17, or the graphics chip's
           encoder when it's known to work), AAC sound. transcode.py keeps one conversion per device.

The page decides which one using what the device says it can play (see /app/play.js).

Adds /api/hub/play/{item_id}.
"""

from __future__ import annotations

import mimetypes
import shutil
import subprocess
import threading

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

import media_hub
import transcode

router = APIRouter(prefix="/api/hub", tags=["playback"])

# so the original files go out labelled properly (Windows doesn't always know these)
for ext, typ in ((".mkv", "video/x-matroska"), (".webm", "video/webm"), (".m4v", "video/mp4"), (".mov", "video/quicktime"),
                 (".ts", "video/mp2t"), (".m2ts", "video/mp2t"), (".avi", "video/x-msvideo"), (".flac", "audio/flac"),
                 (".opus", "audio/ogg"), (".m4a", "audio/mp4")):
    mimetypes.add_type(typ, ext)

COPY_AUDIO = {"aac", "mp3", "opus"}  # sound every browser plays inside MP4


@router.get("/play/{item_id}")
def play(item_id: int, request: Request, mode: str = Query("remux", pattern="^(remux|convert)$"),
         t: float = Query(0, ge=0), audio_ok: str = Query("", max_length=200)):
    """A fragmented MP4 stream of the item from second t; see the module notes for the two modes."""
    ff = shutil.which("ffmpeg")
    if not ff:
        raise HTTPException(status_code=501, detail="Converting needs ffmpeg (winget install Gyan.FFmpeg).")
    r, p = media_hub._item_path(item_id)
    acodec = (r.get("acodec") or "").lower()
    can_copy_audio = acodec in COPY_AUDIO or (acodec and acodec in {a.strip().lower() for a in audio_ok.split(",") if a.strip()})
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-nostdin"]
    if t > 0:
        cmd += ["-ss", f"{t:.2f}"]
    cmd += ["-i", str(p), "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]
    if mode == "remux":
        cmd += ["-c:v", "copy"]
        if (r.get("vcodec") or "").lower() in ("hevc", "h265"):
            cmd += ["-tag:v", "hvc1"]  # what Safari and TVs look for
    else:
        # original resolution, high quality; 10-bit sources become 8-bit so every device can show them
        # (the graphics chip's encoder once Photos has shown it works here: keeps up with 4K where the CPU can't)
        cmd += [*transcode.full_quality_encoder(), "-profile:v", "high"]
    cmd += (["-c:a", "copy"] if can_copy_audio else ["-c:a", "aac", "-b:a", "320k", "-ac", "2"])
    cmd += ["-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"]
    job = transcode.start(cmd, request.client.host if request.client else None)
    body = transcode.stream(job, 256 * 1024)
    return StreamingResponse(body, media_type="video/mp4",
                             headers={"Cache-Control": "no-store", "X-MediaLab-Mode": mode})
