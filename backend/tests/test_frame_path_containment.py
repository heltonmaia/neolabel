"""`payload.image_url` is caller-supplied: `POST /projects/{id}/items/bulk`
stores any JSON, and any signed-in user can create a project of their own to
call it on. So every place that turns an `image_url` into a path on disk has
to stay inside that project's own `frames/` directory — otherwise an
annotator can read (export) or delete arbitrary files on the server.
"""

from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path

import pytest

from app.core.config import settings


def _tiny_jpeg(width: int, height: int) -> bytes:
    sof0 = (
        b"\xff\xc0"
        + struct.pack(">H", 11)
        + b"\x08"
        + struct.pack(">H", height)
        + struct.pack(">H", width)
        + b"\x01\x01\x11\x00"
    )
    return b"\xff\xd8" + sof0 + b"\xff\xd9"


def _create_project(client, headers, name: str = "P") -> int:
    r = client.post(
        "/api/v1/projects",
        json={"name": name, "type": "pose_detection"},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _add_items(client, headers, pid: int, urls: list[str]) -> list[int]:
    r = client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={"items": [{"payload": {"image_url": u}} for u in urls]},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    items = client.get(f"/api/v1/projects/{pid}/items?limit=500", headers=headers).json()["items"]
    return [i["id"] for i in items]


def _write_frame(pid: int, video: str, stem: str) -> Path:
    path = Path(settings.DATA_DIR) / "projects" / str(pid) / "frames" / video / f"{stem}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_tiny_jpeg(640, 480))
    return path


def _zip_names(response) -> list[str]:
    assert response.status_code == 200, response.text
    return sorted(zipfile.ZipFile(io.BytesIO(response.content)).namelist())


@pytest.fixture
def outside_file(tmp_path_factory) -> Path:
    """A file that lives outside DATA_DIR altogether."""
    f = tmp_path_factory.mktemp("outside") / "secret.txt"
    f.write_text("outside DATA_DIR")
    return f


def _escaping_urls(outside_file: Path) -> list[str]:
    data_dir = Path(settings.DATA_DIR)
    # how many ".." it takes to climb from DATA_DIR to the filesystem root
    climb = "../" * len(data_dir.resolve().parts)
    return [
        "/files/users.json",  # inside DATA_DIR, outside any frames/
        f"/files/{climb}{str(outside_file).lstrip('/')}",  # dot-dot out of DATA_DIR
        f"/files/{outside_file}",  # absolute path: "<root> / '/abs'" discards the root
    ]


def test_bundle_export_ignores_image_urls_outside_the_projects_frames(
    client, auth_headers, outside_file
):
    pid = _create_project(client, auth_headers)
    urls = _escaping_urls(outside_file)
    _add_items(client, auth_headers, pid, urls)

    r = client.get(f"/api/v1/projects/{pid}/export?format=bundle", headers=auth_headers)

    assert _zip_names(r) == ["README.txt", "annotations.json"]


def test_bundle_export_ignores_another_projects_frames(client, auth_headers, second_user_headers):
    theirs = _create_project(client, second_user_headers, "theirs")
    _write_frame(theirs, "vid", "f_000001")
    mine = _create_project(client, auth_headers, "mine")
    _add_items(client, auth_headers, mine, [f"/files/projects/{theirs}/frames/vid/f_000001.jpg"])

    r = client.get(f"/api/v1/projects/{mine}/export?format=bundle", headers=auth_headers)

    assert _zip_names(r) == ["README.txt", "annotations.json"]


def test_bundle_export_still_includes_the_projects_own_frames(client, auth_headers):
    pid = _create_project(client, auth_headers)
    _write_frame(pid, "vid", "f_000001")
    (iid,) = _add_items(
        client, auth_headers, pid, [f"/files/projects/{pid}/frames/vid/f_000001.jpg"]
    )

    r = client.get(f"/api/v1/projects/{pid}/export?format=bundle", headers=auth_headers)

    assert _zip_names(r) == [
        "README.txt",
        "annotations.json",
        f"images/{iid:06d}_f_000001.jpg",
    ]


def test_yolo_export_ignores_another_projects_frames(client, auth_headers, second_user_headers):
    theirs = _create_project(client, second_user_headers, "theirs")
    _write_frame(theirs, "vid", "f_000001")
    mine = _create_project(client, auth_headers, "mine")
    (iid,) = _add_items(
        client, auth_headers, mine, [f"/files/projects/{theirs}/frames/vid/f_000001.jpg"]
    )
    kps = [[50 + i * 5, 60 + i * 5, 2] for i in range(17)]
    r = client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": kps}},
        headers=auth_headers,
    )
    assert r.status_code == 200, r.text

    r = client.get(f"/api/v1/projects/{mine}/export?format=yolo", headers=auth_headers)

    assert [n for n in _zip_names(r) if n.endswith(".jpg")] == []


def test_deleting_an_item_never_unlinks_a_file_outside_the_projects_frames(
    client, auth_headers, second_user_headers, outside_file
):
    theirs = _create_project(client, second_user_headers, "theirs")
    their_frame = _write_frame(theirs, "vid", "f_000001")
    inside_data_dir = Path(settings.DATA_DIR) / "keep.txt"
    inside_data_dir.write_text("inside DATA_DIR, not a frame")
    data_dir = Path(settings.DATA_DIR)
    climb = "../" * len(data_dir.resolve().parts)
    mine = _create_project(client, auth_headers, "mine")
    iids = _add_items(
        client,
        auth_headers,
        mine,
        [
            "/files/keep.txt",
            f"/files/{climb}{str(outside_file).lstrip('/')}",
            f"/files/{outside_file}",
            f"/files/projects/{theirs}/frames/vid/f_000001.jpg",
        ],
    )

    for iid in iids:
        r = client.delete(f"/api/v1/items/{iid}", headers=auth_headers)
        assert r.status_code == 204, r.text

    assert inside_data_dir.exists()
    assert outside_file.exists()
    assert their_frame.exists()


def test_deleting_an_item_still_unlinks_its_own_frame(client, auth_headers):
    pid = _create_project(client, auth_headers)
    frame = _write_frame(pid, "vid", "f_000001")
    (iid,) = _add_items(
        client, auth_headers, pid, [f"/files/projects/{pid}/frames/vid/f_000001.jpg"]
    )

    r = client.delete(f"/api/v1/items/{iid}", headers=auth_headers)

    assert r.status_code == 204
    assert not frame.exists()


# ---------- source_video names that are not a plain directory name ----------


def _seed_video(pid: int, video: str = "clip") -> tuple[Path, Path]:
    """One frame-item of `video` plus its original under `_videos/`."""
    from app.core import storage
    from app.schemas.item import ItemStatus

    frame = _write_frame(pid, video, "f_000001")
    storage.save_item(
        {
            "id": storage.next_id("items"),
            "project_id": pid,
            "payload": {
                "image_url": f"/files/projects/{pid}/frames/{video}/f_000001.jpg",
                "source_video": video,
                "frame_index": 1,
            },
            "status": ItemStatus.pending.value,
            "created_at": "2026-01-01T00:00:00Z",
            "assigned_to": None,
        }
    )
    original = Path(settings.DATA_DIR) / "projects" / str(pid) / "_videos" / f"{video}.mp4"
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(b"not really a video")
    return frame, original


@pytest.mark.parametrize("name", [".", "..", "*", "cl*", "clip/..", "a/b"])
def test_delete_video_with_a_name_that_is_not_a_plain_directory_deletes_nothing(
    client, admin_headers, name
):
    from app.services import item as item_service

    pid = _create_project(client, admin_headers)
    frame, original = _seed_video(pid)
    project_json = Path(settings.DATA_DIR) / "projects" / str(pid) / "project.json"

    deleted = item_service.delete_video(pid, name)

    assert deleted == 0
    assert frame.exists()
    assert original.exists()
    assert project_json.exists()


def test_delete_video_endpoint_with_a_dot_segment_deletes_nothing(client, admin_headers):
    pid = _create_project(client, admin_headers)
    frame, original = _seed_video(pid)

    r = client.delete(f"/api/v1/projects/{pid}/videos/%2E", headers=admin_headers)

    assert r.status_code == 404
    assert frame.exists()
    assert original.exists()


def test_delete_video_still_removes_frames_and_the_original(client, admin_headers):
    pid = _create_project(client, admin_headers)
    frame, original = _seed_video(pid)

    r = client.delete(f"/api/v1/projects/{pid}/videos/clip", headers=admin_headers)

    assert r.status_code == 200
    assert r.json() == {"deleted": 1}
    assert not frame.exists()
    assert not frame.parent.exists()
    assert not original.exists()


@pytest.mark.parametrize(
    "module", ["app.services.video", "app.services.image_import", "app.services.import_coco"]
)
@pytest.mark.parametrize("filename", ["..mp4", "...mp4", ".", "..", "...."])
def test_upload_names_made_only_of_dots_never_become_a_path_segment(module, filename):
    """`Path('...mp4').stem == '..'`: used as a directory name it would put the
    extracted frames in the project root instead of under frames/<name>/."""
    import importlib

    name = importlib.import_module(module)._safe_name(filename)

    assert name.strip(".") != ""
