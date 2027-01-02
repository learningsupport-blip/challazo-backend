"""YouTube and Google Drive video links for the Resources section."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

VIDEO_LINK_ERROR = "Enter a YouTube or Google Drive video link."

_YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com"})
_YOUTUBE_SHORT_HOST = "youtu.be"
_DRIVE_HOST = "drive.google.com"

_YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{10,}$")
# /shorts/<id> and /embed/<id>
_YOUTUBE_PATH = re.compile(r"^/(?:shorts|embed)/([^/]+)/?$")
# /file/d/<id>, /file/d/<id>/view, /file/d/<id>/preview ...
_DRIVE_FILE_PATH = re.compile(r"^/file/d/([^/]+)(?:/[^/]*)?/?$")


def parse_video_link(value: str | None) -> tuple[str, str] | None:
    """``(provider, video_id)`` for a YouTube or Drive video link, else None."""
    text = (value or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme.lower() != "https":
        return None
    host = (parts.hostname or "").lower()
    # No user, password or port: the whole netloc must be the host.
    if parts.netloc.lower() != host:
        return None
    query = parse_qs(parts.query)

    if host in _YOUTUBE_HOSTS:
        if parts.path.rstrip("/") == "/watch":
            video_id = (query.get("v") or [""])[0]
        else:
            match = _YOUTUBE_PATH.match(parts.path)
            video_id = match.group(1) if match else ""
        return ("youtube", video_id) if _YOUTUBE_ID.match(video_id) else None

    if host == _YOUTUBE_SHORT_HOST:
        video_id = parts.path.strip("/")
        return ("youtube", video_id) if _YOUTUBE_ID.match(video_id) else None

    if host == _DRIVE_HOST:
        if parts.path.rstrip("/") == "/open":
            file_id = (query.get("id") or [""])[0]
        else:
            match = _DRIVE_FILE_PATH.match(parts.path)
            file_id = match.group(1) if match else ""
        return ("drive", file_id) if _DRIVE_ID.match(file_id) else None

    return None
