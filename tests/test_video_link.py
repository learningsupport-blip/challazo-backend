"""YouTube and Google Drive links for Resources."""

import pytest

from app.utils.video_link import parse_video_link

YT_ID = "dQw4w9WgXcQ"
DRIVE_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz"


@pytest.mark.parametrize(
    "url, expected",
    [
        (f"https://www.youtube.com/watch?v={YT_ID}", ("youtube", YT_ID)),
        (f"https://youtube.com/watch?v={YT_ID}&t=42s", ("youtube", YT_ID)),
        (f"https://m.youtube.com/watch?feature=share&v={YT_ID}", ("youtube", YT_ID)),
        (f"https://youtu.be/{YT_ID}", ("youtube", YT_ID)),
        (f"https://youtu.be/{YT_ID}?si=abc123", ("youtube", YT_ID)),
        (f"https://www.youtube.com/shorts/{YT_ID}", ("youtube", YT_ID)),
        (f"https://youtube.com/shorts/{YT_ID}/", ("youtube", YT_ID)),
        (f"https://www.youtube.com/embed/{YT_ID}", ("youtube", YT_ID)),
        (f"  https://www.youtube.com/watch?v={YT_ID}  ", ("youtube", YT_ID)),
        (f"https://drive.google.com/file/d/{DRIVE_ID}/view", ("drive", DRIVE_ID)),
        (f"https://drive.google.com/file/d/{DRIVE_ID}/view?usp=sharing", ("drive", DRIVE_ID)),
        (f"https://drive.google.com/file/d/{DRIVE_ID}/preview", ("drive", DRIVE_ID)),
        (f"https://drive.google.com/file/d/{DRIVE_ID}", ("drive", DRIVE_ID)),
        (f"https://drive.google.com/open?id={DRIVE_ID}", ("drive", DRIVE_ID)),
    ],
)
def test_good_links(url, expected):
    assert parse_video_link(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        None,
        "not a link",
        f"http://www.youtube.com/watch?v={YT_ID}",
        f"javascript:alert('{YT_ID}')",
        f"ftp://youtu.be/{YT_ID}",
        # Look-alike and wrong hosts
        f"https://youtube.com.evil.com/watch?v={YT_ID}",
        f"https://evil.com/youtube.com/watch?v={YT_ID}",
        f"https://notyoutube.com/watch?v={YT_ID}",
        f"https://youtu.be.evil.com/{YT_ID}",
        f"https://drive.google.com.evil.com/file/d/{DRIVE_ID}/view",
        f"https://docs.google.com/file/d/{DRIVE_ID}/view",
        f"https://www.youtube.com@evil.com/watch?v={YT_ID}",
        f"https://user@www.youtube.com/watch?v={YT_ID}",
        f"https://www.youtube.com:8443/watch?v={YT_ID}",
        f"https://vimeo.com/{YT_ID}",
        # Right host, not a single video
        "https://www.youtube.com/",
        "https://www.youtube.com/watch",
        "https://www.youtube.com/watch?v=short",
        "https://www.youtube.com/@somechannel",
        "https://www.youtube.com/playlist?list=PL1234567890",
        "https://youtu.be/",
        f"https://youtu.be/{YT_ID}/extra",
        f"https://drive.google.com/drive/folders/{DRIVE_ID}",
        "https://drive.google.com/open",
        "https://drive.google.com/file/d//view",
    ],
)
def test_bad_links(url):
    assert parse_video_link(url) is None
