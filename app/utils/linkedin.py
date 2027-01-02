"""LinkedIn post links for the ``linkedin_url`` requirement field."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

LINKEDIN_POST_ERROR = "Enter a LinkedIn post link, like https://www.linkedin.com/posts/..."

# linkedin.com, www.linkedin.com or a country site such as in.linkedin.com.
_HOST = re.compile(r"^(?:[a-z0-9-]+\.)?linkedin\.com$")
# "Copy link to post" gives /posts/<slug>; the feed gives /feed/update/urn:li:...:<id>.
_POST_PATH = re.compile(r"^/(?:posts/[^/\s]+|feed/update/urn:li:(?:activity|share|ugcPost):\d+)/?$")


def is_linkedin_post_url(value: str | None) -> bool:
    """True for a link to one LinkedIn post; profiles, pages and short links are not."""
    text = (value or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https"):
        return False
    host = (parts.hostname or "").lower()
    # No user, password or port: the whole netloc must be the host.
    if parts.netloc.lower() != host or not _HOST.match(host):
        return False
    return bool(_POST_PATH.match(unquote(parts.path)))
