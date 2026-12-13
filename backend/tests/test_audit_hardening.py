"""The path-containment and keypoint-shape rules are stricter than what the
data was written under. This read-only audit says, before a deploy, exactly
which stored records the new rules would start leaving out of exports — the
answer on healthy data is "none"."""

from __future__ import annotations

from pathlib import Path

from app.core import storage
from app.core.config import settings

_GOOD = [[10 + i, 20 + i, 2] for i in range(17)]


def _project(pid: int) -> None:
    storage.save_project(
        {
            "id": pid,
            "name": f"p{pid}",
            "type": "pose_detection",
            "keypoint_schema": "infant",
            "owner_id": 1,
            "created_at": "2026-01-01T00:00:00+00:00",
            "labels": [],
        }
    )


def _item(pid: int, iid: int, image_url: str | None) -> None:
    storage.save_item(
        {
            "id": iid,
            "project_id": pid,
            "payload": {} if image_url is None else {"image_url": image_url},
            "status": "pending",
            "created_at": "2026-01-01T00:00:00+00:00",
            "assigned_to": None,
        }
    )


def _annotation(pid: int, iid: int, uid: int, keypoints) -> None:
    storage.save_annotation(
        pid,
        {
            "id": storage.next_id("annotations"),
            "item_id": iid,
            "annotator_id": uid,
            "value": {"keypoints": keypoints},
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        },
    )


def test_healthy_data_reports_nothing():
    from scripts import audit_hardening

    _project(1)
    _item(1, 10, "/files/projects/1/frames/clip/f_000001.jpg")
    _item(1, 11, "https://example.com/external.jpg")  # never was a local file
    _item(1, 12, None)  # a text item
    _annotation(1, 10, 7, _GOOD)

    assert audit_hardening.scan() == {"stray_frames": [], "malformed_annotations": []}


def test_reports_frames_that_point_outside_their_own_project():
    from scripts import audit_hardening

    _project(1)
    _project(2)
    _item(1, 10, "/files/projects/2/frames/clip/f_000001.jpg")
    _item(1, 11, "/files/users.json")
    _item(2, 20, "/files/projects/2/frames/clip/f_000001.jpg")

    assert audit_hardening.scan()["stray_frames"] == [
        {
            "project_id": 1,
            "item_id": 10,
            "image_url": "/files/projects/2/frames/clip/f_000001.jpg",
        },
        {"project_id": 1, "item_id": 11, "image_url": "/files/users.json"},
    ]


def test_reports_annotations_the_exporters_would_now_skip():
    from scripts import audit_hardening

    _project(1)
    _item(1, 10, "/files/projects/1/frames/clip/f_000001.jpg")
    _item(1, 11, "/files/projects/1/frames/clip/f_000002.jpg")
    _annotation(1, 10, 7, _GOOD)
    _annotation(1, 11, 7, [[1, 2]] * 17)

    found = audit_hardening.scan()["malformed_annotations"]

    assert [(m["project_id"], m["item_id"], m["annotator_id"]) for m in found] == [(1, 11, 7)]
    assert found[0]["problem"].startswith("keypoints[0]")


def test_the_audit_writes_nothing(tmp_path):
    from scripts import audit_hardening

    _project(1)
    _item(1, 10, "/files/users.json")
    _annotation(1, 10, 7, [[1, 2]] * 17)
    before = {p: p.read_bytes() for p in Path(settings.DATA_DIR).rglob("*") if p.is_file()}

    audit_hardening.scan()

    after = {p: p.read_bytes() for p in Path(settings.DATA_DIR).rglob("*") if p.is_file()}
    assert after == before
