"""A pose annotation is read back by the exporters, the outlier scan and the
rotate transform, all of which unpack `[x, y, v]` triples. One malformed save
used to turn every YOLO/COCO export of the project into a 500, so the shape is
checked where it is written — and the exporters skip what is already on disk.
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from app.core.config import settings

_GOOD = [[50 + i * 5, 60 + i * 5, 2] for i in range(17)]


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


@pytest.fixture
def project(client, auth_headers) -> dict:
    r = client.post(
        "/api/v1/projects",
        json={"name": "P", "type": "pose_detection"},
        headers=auth_headers,
    )
    return r.json()


def _frame_item(client, headers, pid: int, stem: str) -> int:
    rel = f"projects/{pid}/frames/vid/{stem}.jpg"
    path = Path(settings.DATA_DIR) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_tiny_jpeg(640, 480))
    before = {
        i["id"]
        for i in client.get(f"/api/v1/projects/{pid}/items", headers=headers).json()["items"]
    }
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={"items": [{"payload": {"image_url": f"/files/{rel}"}}]},
        headers=headers,
    )
    after = {
        i["id"]
        for i in client.get(f"/api/v1/projects/{pid}/items", headers=headers).json()["items"]
    }
    (iid,) = after - before
    return iid


def _with(index: int, keypoint) -> list:
    kps = [list(k) for k in _GOOD]
    kps[index] = keypoint
    return kps


@pytest.mark.parametrize(
    "value",
    [
        pytest.param({"keypoints": [[1, 2]] * 17}, id="two-numbers-per-keypoint"),
        pytest.param({"keypoints": _with(3, [1, 2, 2, 9])}, id="four-numbers-in-one-keypoint"),
        pytest.param({"keypoints": _with(3, 7)}, id="keypoint-is-a-bare-number"),
        pytest.param({"keypoints": _with(3, {"x": 1, "y": 2, "v": 2})}, id="keypoint-is-an-object"),
        pytest.param({"keypoints": _with(3, ["a", 2, 2])}, id="x-is-a-string"),
        pytest.param({"keypoints": _with(3, [1, None, 2])}, id="y-is-null"),
        pytest.param({"keypoints": _with(3, [True, 2, 2])}, id="x-is-a-boolean"),
        pytest.param({"keypoints": _with(3, [1, 2, 3])}, id="visibility-outside-0-1-2"),
        pytest.param({"keypoints": _with(3, [1, 2, "2"])}, id="visibility-is-a-string"),
        pytest.param({"keypoints": "0,0,2"}, id="keypoints-is-a-string"),
        pytest.param({"keypoints": {"0": [1, 2, 2]}}, id="keypoints-is-an-object"),
        pytest.param(
            {"keypoints": _GOOD, "out_of_frame": [False] * 16}, id="out-of-frame-wrong-length"
        ),
        pytest.param(
            {"keypoints": _GOOD, "out_of_frame": ["no"] * 17}, id="out-of-frame-not-booleans"
        ),
        pytest.param({"keypoints": _GOOD, "out_of_frame": "none"}, id="out-of-frame-is-a-string"),
    ],
)
def test_malformed_pose_annotation_is_rejected_and_not_stored(client, auth_headers, project, value):
    iid = _frame_item(client, auth_headers, project["id"], "f_000001")

    r = client.put(f"/api/v1/items/{iid}/annotation", json={"value": value}, headers=auth_headers)

    assert r.status_code == 422, r.text
    item = client.get(f"/api/v1/items/{iid}", headers=auth_headers).json()
    assert item["annotation"] is None
    assert item["status"] == "pending"


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_coordinates_are_rejected(client, auth_headers, project, literal):
    """Python's json module accepts these three bare words, so they reach the
    handler as floats and would be written straight into a YOLO label."""
    iid = _frame_item(client, auth_headers, project["id"], "f_000001")
    triples = ", ".join(["[10, 10, 2]"] * 16)
    body = f'{{"value": {{"keypoints": [[{literal}, 10, 2], {triples}]}}}}'

    r = client.put(
        f"/api/v1/items/{iid}/annotation",
        content=body,
        headers={**auth_headers, "Content-Type": "application/json"},
    )

    assert r.status_code == 422, r.text


@pytest.mark.parametrize(
    "value",
    [
        pytest.param({"keypoints": _GOOD}, id="integers"),
        pytest.param(
            {"keypoints": _with(0, [10.5, 20.25, 1]), "out_of_frame": [False] * 17}, id="floats"
        ),
        pytest.param(
            {"keypoints": _with(16, [0, 0, 0]), "out_of_frame": [False] * 16 + [True]},
            id="out-of-frame-keypoint",
        ),
        pytest.param({"keypoints": [[0, 0, 0]] * 17}, id="nothing-placed-yet"),
        pytest.param({"keypoints": []}, id="empty"),
    ],
)
def test_well_formed_pose_annotation_is_stored_unchanged(client, auth_headers, project, value):
    iid = _frame_item(client, auth_headers, project["id"], "f_000001")

    r = client.put(f"/api/v1/items/{iid}/annotation", json={"value": value}, headers=auth_headers)

    assert r.status_code == 200, r.text
    assert r.json()["value"] == value


def test_a_rejected_save_keeps_the_previous_annotation(client, auth_headers, project):
    iid = _frame_item(client, auth_headers, project["id"], "f_000001")
    client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": _GOOD}},
        headers=auth_headers,
    )

    r = client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": [[1, 2]] * 17}},
        headers=auth_headers,
    )

    assert r.status_code == 422
    item = client.get(f"/api/v1/items/{iid}", headers=auth_headers).json()
    assert item["annotation"]["value"] == {"keypoints": _GOOD}
    assert item["status"] == "done"


@pytest.mark.parametrize("fmt", ["yolo", "yolo_split", "coco", "coco_split"])
def test_exports_skip_a_malformed_annotation_already_on_disk(client, auth_headers, project, fmt):
    """Data saved before the write-side check existed must not keep every
    export of the project broken."""
    from app.core import storage

    pid = project["id"]
    good = _frame_item(client, auth_headers, pid, "f_000001")
    bad = _frame_item(client, auth_headers, pid, "f_000002")
    client.put(
        f"/api/v1/items/{good}/annotation",
        json={"value": {"keypoints": _GOOD}},
        headers=auth_headers,
    )
    storage.save_annotation(
        pid,
        {
            "id": storage.next_id("annotations"),
            "item_id": bad,
            "annotator_id": 1,
            "value": {"keypoints": [[1, 2]] * 17},
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        },
    )

    r = client.get(f"/api/v1/projects/{pid}/export?format={fmt}", headers=auth_headers)

    assert r.status_code == 200, r.text
