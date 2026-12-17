"""GET /files/... is served from the app's own origin, where the SPA keeps the
session token in localStorage. A video upload is stored under whatever suffix
the file came with, so the route must never hand a browser something it would
render as a document. (Who may call it at all: test_media_access.py.)"""

from __future__ import annotations

import io
from pathlib import Path

import pytest


@pytest.fixture
def media_root(tmp_path, monkeypatch) -> Path:
    # main.py binds its media root once, at import time.
    monkeypatch.setattr("app.main._data_dir", tmp_path)
    return tmp_path


@pytest.fixture
def project_1(client, admin_headers) -> None:
    r = client.post(
        "/api/v1/projects", json={"name": "p", "type": "pose_detection"}, headers=admin_headers
    )
    assert r.json()["id"] == 1


def _put(root: Path, rel: str, content: bytes) -> None:
    path = root / "projects" / "1" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


@pytest.mark.parametrize(
    "rel",
    [
        "_videos/x.html",
        "_videos/x.svg",
        "_videos/x.xml",
        "_videos/x.js",
        "_videos/noext",
        "frames/clip/f_000001.html",
        "frames/clip/f_000001.svg",
    ],
)
def test_anything_a_browser_could_render_as_a_document_is_a_download(
    client, admin_headers, media_root, project_1, rel
):
    _put(media_root, rel, b"<script>alert(document.domain)</script>")

    r = client.get(f"/files/projects/1/{rel}", headers=admin_headers)

    assert r.status_code == 200
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    ("rel", "media_type"),
    [
        ("frames/clip/f_000001.jpg", "image/jpeg"),
        ("frames/clip/f_000001.JPG", "image/jpeg"),
        ("frames/clip/f_000001.png", "image/png"),
        ("_videos/clip.mp4", "video/mp4"),
        ("_videos/clip.mov", "video/quicktime"),
        ("_videos/clip.webm", "video/webm"),
    ],
)
def test_frames_and_videos_keep_their_media_type_and_stay_inline(
    client, admin_headers, media_root, project_1, rel, media_type
):
    _put(media_root, rel, b"bytes")

    r = client.get(f"/files/projects/1/{rel}", headers=admin_headers)

    assert r.status_code == 200
    assert r.headers["content-type"] == media_type
    assert "content-disposition" not in r.headers
    assert r.headers["x-content-type-options"] == "nosniff"


def test_an_upload_ffmpeg_cannot_read_leaves_no_original_behind(tmp_path):
    """The original is written to disk before ffmpeg ever looks at it. If it
    is not a video, keeping it would leave an arbitrary file web-reachable."""
    from app.services import video as video_service

    with pytest.raises(RuntimeError):
        video_service.extract_frames(
            1, io.BytesIO(b"<script>alert(1)</script>"), "page.html", fps=1
        )

    assert list((tmp_path / "projects" / "1" / "_videos").iterdir()) == []
