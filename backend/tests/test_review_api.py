"""POST /items/{id}/review — admin/owner curation workflow."""
import pytest


@pytest.fixture
def project(client, auth_headers) -> dict:
    r = client.post(
        "/api/v1/projects",
        json={"name": "P-review", "type": "pose_detection"},
        headers=auth_headers,
    )
    return r.json()


def _full_kps(n: int = 17) -> list[list[int]]:
    return [[i * 10, i * 10, 2] for i in range(n)]


def _make_done_item(client, project_id: int, headers: dict) -> int:
    """Bulk-create one item, annotate it fully, return its id (status=done)."""
    client.post(
        f"/api/v1/projects/{project_id}/items/bulk",
        json={"items": [{"payload": {"image_url": "/x.jpg"}}]},
        headers=headers,
    )
    iid = client.get(
        f"/api/v1/projects/{project_id}/items", headers=headers
    ).json()["items"][0]["id"]
    client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": _full_kps()}},
        headers=headers,
    )
    return iid


def test_approve_marks_reviewed(client, auth_headers, project):
    iid = _make_done_item(client, project["id"], auth_headers)
    r = client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "approve"},
        headers=auth_headers,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "reviewed"
    assert body["review_note"] is None


def test_send_back_marks_in_progress_with_note(client, auth_headers, project):
    iid = _make_done_item(client, project["id"], auth_headers)
    r = client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "send_back", "note": "left ear off"},
        headers=auth_headers,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "in_progress"
    assert body["review_note"] == "left ear off"


def test_send_back_preserves_annotation(client, auth_headers, project):
    iid = _make_done_item(client, project["id"], auth_headers)
    client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "send_back", "note": "redo nose"},
        headers=auth_headers,
    )
    # Annotation should still be there — assignee refines, not redoes.
    detail = client.get(f"/api/v1/items/{iid}", headers=auth_headers).json()
    assert detail["annotation"] is not None
    assert detail["annotation"]["value"]["keypoints"] == _full_kps()


def test_approve_clears_prior_note(client, auth_headers, project):
    iid = _make_done_item(client, project["id"], auth_headers)
    client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "send_back", "note": "fix it"},
        headers=auth_headers,
    )
    # Re-save to bring back to done so approve is allowed.
    client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": _full_kps()}},
        headers=auth_headers,
    )
    r = client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "approve"},
        headers=auth_headers,
    )
    assert r.json()["status"] == "reviewed"
    assert r.json()["review_note"] is None


def test_send_back_with_no_note_clears_existing(client, auth_headers, project):
    iid = _make_done_item(client, project["id"], auth_headers)
    client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "send_back", "note": "first attempt"},
        headers=auth_headers,
    )
    # Send back again, without a note — old note should be cleared, not retained.
    client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": _full_kps()}},
        headers=auth_headers,
    )
    r = client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "send_back"},
        headers=auth_headers,
    )
    assert r.json()["review_note"] is None


def test_approve_blocked_when_not_done(client, auth_headers, project):
    """Can't sign off on an item that isn't done yet."""
    client.post(
        f"/api/v1/projects/{project['id']}/items/bulk",
        json={"items": [{"payload": {"image_url": "/x.jpg"}}]},
        headers=auth_headers,
    )
    iid = client.get(
        f"/api/v1/projects/{project['id']}/items", headers=auth_headers
    ).json()["items"][0]["id"]
    r = client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "approve"},
        headers=auth_headers,
    )
    assert r.status_code == 409


def test_owner_can_review(client, auth_headers, project):
    """Project owner (alice here, even though she's an annotator role) can curate her own project."""
    iid = _make_done_item(client, project["id"], auth_headers)
    r = client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "approve"},
        headers=auth_headers,
    )
    assert r.status_code == 200
    assert r.json()["status"] == "reviewed"


def test_admin_can_review_any_project(client, auth_headers, admin_headers, project):
    iid = _make_done_item(client, project["id"], auth_headers)
    r = client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "approve"},
        headers=admin_headers,
    )
    assert r.status_code == 200
    assert r.json()["status"] == "reviewed"


def test_non_owner_non_admin_cannot_review(
    client, auth_headers, second_user_headers, project
):
    iid = _make_done_item(client, project["id"], auth_headers)
    r = client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "approve"},
        headers=second_user_headers,
    )
    # Owner-gate returns 404 (hides existence) for unauthorized users.
    assert r.status_code == 404


def test_assignee_save_after_send_back_clears_note(client, auth_headers, project):
    """When annotator brings the item back to 'done' after a kickback, the
    review_note disappears — the feedback loop is closed."""
    iid = _make_done_item(client, project["id"], auth_headers)
    client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "send_back", "note": "wrong shoulder"},
        headers=auth_headers,
    )
    assert client.get(
        f"/api/v1/projects/{project['id']}/items", headers=auth_headers
    ).json()["items"][0]["review_note"] == "wrong shoulder"

    # Annotator re-saves complete keypoints → status=done, note cleared.
    client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": _full_kps()}},
        headers=auth_headers,
    )
    items = client.get(
        f"/api/v1/projects/{project['id']}/items", headers=auth_headers
    ).json()["items"]
    assert items[0]["status"] == "done"
    assert items[0]["review_note"] is None


def test_unapprove_reverts_reviewed_to_done(client, auth_headers, project):
    iid = _make_done_item(client, project["id"], auth_headers)
    client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "approve"},
        headers=auth_headers,
    )
    r = client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "unapprove"},
        headers=auth_headers,
    )
    assert r.status_code == 200
    assert r.json()["status"] == "done"
    # Annotation untouched.
    detail = client.get(f"/api/v1/items/{iid}", headers=auth_headers).json()
    assert detail["annotation"]["value"]["keypoints"] == _full_kps()


def test_unapprove_blocked_when_not_reviewed(client, auth_headers, project):
    """Can't unapprove an item that wasn't approved."""
    iid = _make_done_item(client, project["id"], auth_headers)
    r = client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "unapprove"},
        headers=auth_headers,
    )
    assert r.status_code == 409


def test_approve_all_done_marks_only_done(client, auth_headers, project):
    """Bulk approve sweeps every 'done' item and skips others (pending,
    in_progress, already-reviewed)."""
    pid = project["id"]
    # 3 items: leave one pending, fully annotate two.
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={
            "items": [
                {"payload": {"image_url": "/a.jpg"}},
                {"payload": {"image_url": "/b.jpg"}},
                {"payload": {"image_url": "/c.jpg"}},
            ]
        },
        headers=auth_headers,
    )
    items = client.get(
        f"/api/v1/projects/{pid}/items", headers=auth_headers
    ).json()["items"]
    # Annotate first two fully, leave third pending.
    for it in items[:2]:
        client.put(
            f"/api/v1/items/{it['id']}/annotation",
            json={"value": {"keypoints": _full_kps()}},
            headers=auth_headers,
        )

    r = client.post(
        f"/api/v1/projects/{pid}/items/approve-all-done",
        headers=auth_headers,
    )
    assert r.status_code == 200
    assert r.json() == {"approved": 2}

    statuses = sorted(
        i["status"]
        for i in client.get(
            f"/api/v1/projects/{pid}/items", headers=auth_headers
        ).json()["items"]
    )
    assert statuses == ["pending", "reviewed", "reviewed"]


def test_approve_all_done_filtered_by_source_video(client, auth_headers, project):
    pid = project["id"]
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={
            "items": [
                {"payload": {"image_url": "/v1-1.jpg", "source_video": "v1.mp4"}},
                {"payload": {"image_url": "/v1-2.jpg", "source_video": "v1.mp4"}},
                {"payload": {"image_url": "/v2-1.jpg", "source_video": "v2.mp4"}},
            ]
        },
        headers=auth_headers,
    )
    items = client.get(
        f"/api/v1/projects/{pid}/items", headers=auth_headers
    ).json()["items"]
    for it in items:
        client.put(
            f"/api/v1/items/{it['id']}/annotation",
            json={"value": {"keypoints": _full_kps()}},
            headers=auth_headers,
        )

    r = client.post(
        f"/api/v1/projects/{pid}/items/approve-all-done?source_video=v1.mp4",
        headers=auth_headers,
    )
    assert r.json() == {"approved": 2}

    by_video = {
        i["payload"]["source_video"]: i["status"]
        for i in client.get(
            f"/api/v1/projects/{pid}/items", headers=auth_headers
        ).json()["items"]
    }
    # v1 frames are reviewed, v2 stays at done.
    assert by_video["v1.mp4"] == "reviewed"
    assert by_video["v2.mp4"] == "done"


def test_approve_all_done_requires_owner_or_admin(
    client, auth_headers, second_user_headers, project
):
    iid = _make_done_item(client, project["id"], auth_headers)
    assert iid  # silence unused var
    r = client.post(
        f"/api/v1/projects/{project['id']}/items/approve-all-done",
        headers=second_user_headers,
    )
    assert r.status_code == 404


def _coco_kps() -> list[list[int]]:
    """17 keypoints with left_*.x > right_*.x — COCO anatomical convention
    for a frontal/supine subject (subject's left = viewer's right)."""
    # nose centered; eyes/ears we leave at center (skipped by classifier)
    base = [[100, 50, 2], [100, 45, 2], [100, 45, 2], [100, 48, 2], [100, 48, 2]]
    pairs = [
        # (left_x, right_x, y) for shoulder, elbow, wrist, hip, knee, ankle
        (140, 60, 100),  # shoulder
        (150, 50, 130),  # elbow
        (160, 40, 160),  # wrist
        (130, 70, 200),  # hip
        (130, 70, 250),  # knee
        (130, 70, 300),  # ankle
    ]
    rest = []
    for lx, rx, y in pairs:
        rest.append([lx, y, 2])
        rest.append([rx, y, 2])
    return base + rest


def _mirror_kps() -> list[list[int]]:
    """Same shape but with the L/R sides swapped — should be flagged."""
    kps = _coco_kps()
    # Swap each left/right pair (5↔6, 7↔8, ..., 15↔16).
    for left_id, right_id in [(5, 6), (7, 8), (9, 10), (11, 12), (13, 14), (15, 16)]:
        kps[left_id], kps[right_id] = kps[right_id], kps[left_id]
    return kps


def _kinds(item: dict) -> list[str]:
    return [o["kind"] for o in item.get("outliers", [])]


def test_outliers_flags_full_mirror_only(client, auth_headers, project):
    """An item with all six pairs mirrored gets flagged; a clean COCO item
    doesn't."""
    pid = project["id"]
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={"items": [{"payload": {"image_url": "/a.jpg"}}, {"payload": {"image_url": "/b.jpg"}}]},
        headers=auth_headers,
    )
    items = client.get(
        f"/api/v1/projects/{pid}/items", headers=auth_headers
    ).json()["items"]
    iid_clean, iid_mirror = items[0]["id"], items[1]["id"]
    client.put(
        f"/api/v1/items/{iid_clean}/annotation",
        json={"value": {"keypoints": _coco_kps()}},
        headers=auth_headers,
    )
    client.put(
        f"/api/v1/items/{iid_mirror}/annotation",
        json={"value": {"keypoints": _mirror_kps()}},
        headers=auth_headers,
    )

    r = client.get(
        f"/api/v1/projects/{pid}/items/outliers", headers=auth_headers
    )
    assert r.status_code == 200, r.text
    body = r.json()
    flagged_ids = [it["id"] for it in body["items"]]
    assert iid_mirror in flagged_ids
    assert iid_clean not in flagged_ids
    flagged = next(it for it in body["items"] if it["id"] == iid_mirror)
    assert "lr_swap" in _kinds(flagged)
    swap = next(o for o in flagged["outliers"] if o["kind"] == "lr_swap")
    assert swap["details"]["score"] == "6/6"
    assert set(swap["details"]["mirror_pairs"]) == {
        "shoulder", "elbow", "wrist", "hip", "knee", "ankle",
    }


def test_outliers_flags_out_of_image(client, auth_headers, project):
    """A keypoint outside the frame's width/height bounds is flagged."""
    pid = project["id"]
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={"items": [{"payload": {"image_url": "/x.jpg", "width": 640, "height": 640}}]},
        headers=auth_headers,
    )
    iid = client.get(
        f"/api/v1/projects/{pid}/items", headers=auth_headers
    ).json()["items"][0]["id"]
    bad = _coco_kps()
    bad[9] = [700, 100, 2]   # left_wrist past the right edge (640)
    bad[16] = [50, -20, 2]   # right_ankle above the top edge
    client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": bad}},
        headers=auth_headers,
    )
    flagged = client.get(
        f"/api/v1/projects/{pid}/items/outliers", headers=auth_headers
    ).json()["items"]
    assert len(flagged) == 1 and flagged[0]["id"] == iid
    ooi = next(o for o in flagged[0]["outliers"] if o["kind"] == "out_of_image")
    names = {b["name"] for b in ooi["details"]["bad_keypoints"]}
    assert names == {"left_wrist", "right_ankle"}


def test_outliers_skip_out_of_image_when_dims_missing(client, auth_headers, project):
    """No width/height in payload → out_of_image isn't checked at all."""
    pid = project["id"]
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={"items": [{"payload": {"image_url": "/x.jpg"}}]},
        headers=auth_headers,
    )
    iid = client.get(
        f"/api/v1/projects/{pid}/items", headers=auth_headers
    ).json()["items"][0]["id"]
    bad = _coco_kps()
    bad[9] = [99999, 99999, 2]
    client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": bad}},
        headers=auth_headers,
    )
    flagged = client.get(
        f"/api/v1/projects/{pid}/items/outliers", headers=auth_headers
    ).json()["items"]
    # The wild keypoint will trigger anatomy or lr_swap, but never out_of_image.
    if flagged:
        assert "out_of_image" not in _kinds(flagged[0])


def test_outliers_flags_impossible_anatomy(client, auth_headers, project):
    """Hip placed above shoulders along the head→ankle axis flips the order
    and is flagged as impossible_anatomy."""
    pid = project["id"]
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={"items": [{"payload": {"image_url": "/x.jpg"}}]},
        headers=auth_headers,
    )
    iid = client.get(
        f"/api/v1/projects/{pid}/items", headers=auth_headers
    ).json()["items"][0]["id"]
    # Build a head-up subject (nose at y=50, ankles at y=300) but place hips
    # ABOVE the shoulders — head→ankle order becomes nose, hip, shoulder, knee,
    # ankle, which violates the expected progression.
    kps = _coco_kps()
    # shoulders at y=200, hips at y=120 (above shoulders)
    kps[5] = [140, 200, 2]; kps[6] = [60, 200, 2]
    kps[11] = [130, 120, 2]; kps[12] = [70, 120, 2]
    client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": kps}},
        headers=auth_headers,
    )
    flagged = client.get(
        f"/api/v1/projects/{pid}/items/outliers", headers=auth_headers
    ).json()["items"]
    assert len(flagged) == 1
    assert "impossible_anatomy" in _kinds(flagged[0])


def test_outliers_clean_subject_passes_anatomy(client, auth_headers, project):
    """A normal head-up supine subject doesn't trigger impossible_anatomy."""
    pid = project["id"]
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={"items": [{"payload": {"image_url": "/x.jpg", "width": 640, "height": 640}}]},
        headers=auth_headers,
    )
    iid = client.get(
        f"/api/v1/projects/{pid}/items", headers=auth_headers
    ).json()["items"][0]["id"]
    client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": _coco_kps()}},
        headers=auth_headers,
    )
    flagged = client.get(
        f"/api/v1/projects/{pid}/items/outliers", headers=auth_headers
    ).json()["items"]
    assert flagged == []


def test_outliers_ignores_pending_and_partial(client, auth_headers, project):
    """Outlier scan only considers items the annotator has finished."""
    pid = project["id"]
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={"items": [{"payload": {"image_url": "/a.jpg"}}]},
        headers=auth_headers,
    )
    iid = client.get(
        f"/api/v1/projects/{pid}/items", headers=auth_headers
    ).json()["items"][0]["id"]
    # Save partial mirror (only first 5 keypoints) — status stays in_progress.
    partial = [[0, 0, 0]] * 17
    partial[5] = [60, 100, 2]
    partial[6] = [140, 100, 2]
    client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": partial}},
        headers=auth_headers,
    )
    r = client.get(
        f"/api/v1/projects/{pid}/items/outliers", headers=auth_headers
    )
    assert r.json()["items"] == []


def test_outliers_threshold_3_of_6(client, auth_headers, project):
    """An item with exactly 3 mirror pairs is flagged; with 2, it isn't."""
    pid = project["id"]
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={
            "items": [
                {"payload": {"image_url": "/a.jpg"}},
                {"payload": {"image_url": "/b.jpg"}},
            ]
        },
        headers=auth_headers,
    )
    items = client.get(
        f"/api/v1/projects/{pid}/items", headers=auth_headers
    ).json()["items"]

    # 3 mirror pairs: shoulder, elbow, wrist swapped — rest stay COCO.
    three = _coco_kps()
    for lid, rid in [(5, 6), (7, 8), (9, 10)]:
        three[lid], three[rid] = three[rid], three[lid]
    client.put(
        f"/api/v1/items/{items[0]['id']}/annotation",
        json={"value": {"keypoints": three}},
        headers=auth_headers,
    )

    # 2 mirror pairs: shoulder, elbow only.
    two = _coco_kps()
    for lid, rid in [(5, 6), (7, 8)]:
        two[lid], two[rid] = two[rid], two[lid]
    client.put(
        f"/api/v1/items/{items[1]['id']}/annotation",
        json={"value": {"keypoints": two}},
        headers=auth_headers,
    )

    flagged = client.get(
        f"/api/v1/projects/{pid}/items/outliers", headers=auth_headers
    ).json()["items"]
    flagged_ids = [it["id"] for it in flagged]
    assert items[0]["id"] in flagged_ids
    assert items[1]["id"] not in flagged_ids


def test_outliers_requires_owner_or_admin(
    client, auth_headers, second_user_headers, project
):
    iid = _make_done_item(client, project["id"], auth_headers)
    assert iid
    r = client.get(
        f"/api/v1/projects/{project['id']}/items/outliers",
        headers=second_user_headers,
    )
    assert r.status_code == 404


def _seed_two_mirror_videos(client, headers, pid):
    """Two source videos, one mirrored (flag-worthy) item each. Returns the
    item dicts keyed by source_video."""
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={
            "items": [
                {"payload": {"image_url": "/v1.jpg", "source_video": "v1.mp4"}},
                {"payload": {"image_url": "/v2.jpg", "source_video": "v2.mp4"}},
            ]
        },
        headers=headers,
    )
    items = client.get(
        f"/api/v1/projects/{pid}/items", headers=headers
    ).json()["items"]
    by_video = {i["payload"]["source_video"]: i for i in items}
    for it in items:
        client.put(
            f"/api/v1/items/{it['id']}/annotation",
            json={"value": {"keypoints": _mirror_kps()}},
            headers=headers,
        )
    return by_video


def test_outliers_no_filter_scans_all_videos(client, auth_headers, project):
    pid = project["id"]
    by_video = _seed_two_mirror_videos(client, auth_headers, pid)
    flagged = client.get(
        f"/api/v1/projects/{pid}/items/outliers", headers=auth_headers
    ).json()["items"]
    flagged_ids = {it["id"] for it in flagged}
    assert by_video["v1.mp4"]["id"] in flagged_ids
    assert by_video["v2.mp4"]["id"] in flagged_ids


def test_outliers_filtered_by_source_video(client, auth_headers, project):
    pid = project["id"]
    by_video = _seed_two_mirror_videos(client, auth_headers, pid)
    flagged = client.get(
        f"/api/v1/projects/{pid}/items/outliers?source_video=v1.mp4",
        headers=auth_headers,
    ).json()["items"]
    flagged_ids = {it["id"] for it in flagged}
    assert flagged_ids == {by_video["v1.mp4"]["id"]}


def test_outliers_filtered_by_assigned_to(
    client, auth_headers, second_user_headers, admin_headers, project
):
    pid = project["id"]
    by_video = _seed_two_mirror_videos(client, auth_headers, pid)
    # Reassign v1's frames to bob; learn his id from the reassigned item.
    bob_id = client.get("/api/v1/auth/me", headers=second_user_headers).json()["id"]
    r = client.patch(
        f"/api/v1/projects/{pid}/videos/v1.mp4/assign",
        json={"assignee_id": bob_id},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text

    flagged = client.get(
        f"/api/v1/projects/{pid}/items/outliers?assigned_to={bob_id}",
        headers=auth_headers,
    ).json()["items"]
    flagged_ids = {it["id"] for it in flagged}
    assert flagged_ids == {by_video["v1.mp4"]["id"]}


def test_outliers_filtered_unassigned(
    client, auth_headers, second_user_headers, admin_headers, project
):
    pid = project["id"]
    by_video = _seed_two_mirror_videos(client, auth_headers, pid)
    bob_id = client.get("/api/v1/auth/me", headers=second_user_headers).json()["id"]
    # v1 → bob, v2 stays unassigned.
    r = client.patch(
        f"/api/v1/projects/{pid}/videos/v1.mp4/assign",
        json={"assignee_id": bob_id},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text

    flagged = client.get(
        f"/api/v1/projects/{pid}/items/outliers?unassigned=true",
        headers=auth_headers,
    ).json()["items"]
    flagged_ids = {it["id"] for it in flagged}
    assert flagged_ids == {by_video["v2.mp4"]["id"]}


def test_partial_save_after_send_back_keeps_note(client, auth_headers, project):
    """A partial save (still in_progress) shouldn't drop the note — annotator
    is mid-fix, the prompt should stay until they finish."""
    iid = _make_done_item(client, project["id"], auth_headers)
    client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "send_back", "note": "redo eye"},
        headers=auth_headers,
    )
    partial = [[0, 0, 0]] * 17
    partial[0] = [10, 10, 2]
    client.put(
        f"/api/v1/items/{iid}/annotation",
        json={"value": {"keypoints": partial}},
        headers=auth_headers,
    )
    items = client.get(
        f"/api/v1/projects/{project['id']}/items", headers=auth_headers
    ).json()["items"]
    assert items[0]["status"] == "in_progress"
    assert items[0]["review_note"] == "redo eye"


def test_item_detail_carries_the_send_back_note(client, auth_headers, project):
    """The annotate page loads the frame through GET /items/{id}; without the
    note there, the curator's reason for sending it back never reaches the
    annotator's screen."""
    iid = _make_done_item(client, project["id"], auth_headers)
    client.post(
        f"/api/v1/items/{iid}/review",
        json={"action": "send_back", "note": "left ear off"},
        headers=auth_headers,
    )

    detail = client.get(f"/api/v1/items/{iid}", headers=auth_headers).json()

    assert detail["status"] == "in_progress"
    assert detail["review_note"] == "left ear off"


def test_outlier_scan_lists_the_annotations_directory_once(
    client, auth_headers, project, monkeypatch
):
    """The scan looked each item's annotation up with its own directory glob,
    so its cost grew with the square of the project — 735 frames took over a
    second. One listing serves the whole scan, and the newest annotation of
    an item still wins."""
    from pathlib import Path

    from app.core import storage

    pid = project["id"]
    client.post(
        f"/api/v1/projects/{pid}/items/bulk",
        json={"items": [{"payload": {"image_url": f"/{n}.jpg"}} for n in range(8)]},
        headers=auth_headers,
    )
    ids = [
        i["id"]
        for i in client.get(f"/api/v1/projects/{pid}/items", headers=auth_headers).json()["items"]
    ]
    for iid in ids:
        kps = _mirror_kps() if iid == ids[-1] else _coco_kps()
        client.put(
            f"/api/v1/items/{iid}/annotation", json={"value": {"keypoints": kps}}, headers=auth_headers
        )
    # A second, older annotation file for the mirrored item — clean, and
    # filed under another annotator. It must not be the one the scan reads.
    storage.save_annotation(
        pid,
        {
            "item_id": ids[-1],
            "annotator_id": 999,
            "value": {"keypoints": _coco_kps()},
            "updated_at": "2020-01-01T00:00:00+00:00",
        },
    )

    listings: list[str] = []
    real_glob = Path.glob

    def counting(self, pattern, **kwargs):
        if self.name == "annotations":
            listings.append(pattern)
        return real_glob(self, pattern, **kwargs)

    monkeypatch.setattr(Path, "glob", counting)
    r = client.get(f"/api/v1/projects/{pid}/items/outliers", headers=auth_headers)

    assert r.status_code == 200, r.text
    assert [it["id"] for it in r.json()["items"]] == [ids[-1]]
    assert listings == ["*.json"]
