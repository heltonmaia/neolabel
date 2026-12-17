import csv
import io
import json
import math
import random
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from app.core import storage
from app.schemas.item import (
    AnnotationRead,
    AnnotationUpsert,
    ItemCreate,
    ItemRead,
    ItemStatus,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def bulk_create(project_id: int, items: list[ItemCreate], assigned_to: int | None = None) -> int:
    count = 0
    for i in items:
        iid = storage.next_id("items")
        record = {
            "id": iid,
            "project_id": project_id,
            "payload": i.payload,
            "status": ItemStatus.pending.value,
            "created_at": _now(),
            "assigned_to": assigned_to,
        }
        storage.save_item(record)
        count += 1
    return count


def list_for_project(
    project_id: int,
    limit: int = 100,
    offset: int = 0,
    assigned_to: int | None = None,
) -> tuple[list[ItemRead], int]:
    all_items = storage.list_items(project_id)
    if assigned_to is not None:
        all_items = [i for i in all_items if i.get("assigned_to") == assigned_to]
    total = len(all_items)
    page = all_items[offset : offset + limit]
    return [ItemRead.model_validate(i) for i in page], total


def videos_in_project(project_id: int) -> list[dict]:
    """Group items by source_video to give an admin overview of distribution."""
    groups: dict[str, dict] = {}
    for item in storage.list_items(project_id):
        name = (item.get("payload") or {}).get("source_video")
        if not name:
            continue
        g = groups.setdefault(
            name,
            {
                "source_video": name,
                "frames": 0,
                "done": 0,
                "reviewed": 0,
                "unassigned": 0,
                "assigned_to": item.get("assigned_to"),
            },
        )
        g["frames"] += 1
        # How many frames are still in the admin pool. `assigned_to: None`
        # alone can't say — it means "unassigned OR mixed", and after a split
        # a video is mixed. This is what tells the two apart, and it is what
        # the split UI previews block sizes from.
        if item.get("assigned_to") is None:
            g["unassigned"] += 1
        # `done` is "annotated" (counts both done and reviewed) — kept as-is
        # for the existing progress bar UI. `reviewed` is the strict subset
        # that's been signed off by admin/owner, so the UI can compute
        # "approve-able" = done - reviewed.
        if item.get("status") in (ItemStatus.done.value, ItemStatus.reviewed.value):
            g["done"] += 1
        if item.get("status") == ItemStatus.reviewed.value:
            g["reviewed"] += 1
        # If frames disagree on assignee (manual edits), expose None so admin resolves.
        if g["assigned_to"] != item.get("assigned_to"):
            g["assigned_to"] = None
    return sorted(groups.values(), key=lambda g: g["source_video"])


#: Statuses that count as "not finished" for `only_unfinished`. Note that
#: `review_item`'s `send_back` parks an item at `in_progress`, so frames the
#: curator returned are unfinished work and do move.
_UNFINISHED = {ItemStatus.pending.value, ItemStatus.in_progress.value}


def reassign_video(
    project_id: int,
    source_video: str,
    assignee_id: int | None,
    from_assignee_id: int | None = None,
    only_unfinished: bool = False,
) -> tuple[int, int]:
    """Reassign frames of `source_video` to `assignee_id` (None = unassign).

    Both filters default to off, which is the original "move everything"
    behavior. `from_assignee_id` restricts the move to frames that annotator
    currently owns; `only_unfinished` to frames not yet `done`/`reviewed`. The
    pair expresses the case this exists for: an annotator stops working, so
    what they had not finished goes to someone else while the work they
    completed stays credited to them.

    Annotations are deliberately NOT touched. `annotator_id` records who did
    the work, and reassignment changes only who may edit an item — an admin
    may hand a half-finished frame around several times while it is being
    fixed, and none of that makes the new holder its author. The new assignee
    still inherits the partial work, because `get_annotation` falls back to
    `storage.find_any_annotation_for_item`.

    Returns `(moved, total_in_source)`. The caller needs both to tell a video
    that isn't there (404) from filters that matched nothing (409).
    """
    moved = 0
    total = 0
    for item in storage.list_items(project_id):
        if (item.get("payload") or {}).get("source_video") != source_video:
            continue
        total += 1
        if from_assignee_id is not None and item.get("assigned_to") != from_assignee_id:
            continue
        if only_unfinished and item.get("status") not in _UNFINISHED:
            continue
        item["assigned_to"] = assignee_id
        storage.save_item(item)
        moved += 1
    return moved, total


def _even_chunks(seq: list, n: int) -> Iterator[list]:
    """Cut `seq` into n contiguous chunks, the remainder going to the earliest
    ones — 100 items across 3 chunks is 34/33/33, and nothing is dropped."""
    base, extra = divmod(len(seq), n)
    start = 0
    for i in range(n):
        size = base + (1 if i < extra else 0)
        yield seq[start : start + size]
        start += size


def split_video(
    project_id: int, source_video: str, assignee_ids: list[int]
) -> dict | None:
    """Divide `source_video`'s **unassigned** frames into contiguous blocks,
    one per annotator, in frame order.

    Frames that already have an owner are left untouched and counted as
    `skipped`, so the blocks are contiguous within the free pool rather than
    within the whole video: split a half-assigned source and the blocks will
    have gaps in the global frame numbering. That is the deliberate trade for
    never yanking work out from under an annotator.

    Returns None when the source has no items at all, which the caller turns
    into a 404 the way `reassign_video` does. A source that exists but has
    nothing free comes back with `assigned: 0` and empty blocks.
    """
    in_source = [
        item
        for item in storage.list_items(project_id)
        if (item.get("payload") or {}).get("source_video") == source_video
    ]
    if not in_source:
        return None

    free = [item for item in in_source if item.get("assigned_to") is None]
    free.sort(key=lambda i: ((i.get("payload") or {}).get("frame_index") or 0, i["id"]))

    blocks: list[dict] = []
    assigned = 0
    for assignee_id, chunk in zip(assignee_ids, _even_chunks(free, len(assignee_ids))):
        for item in chunk:
            item["assigned_to"] = assignee_id
            storage.save_item(item)
        assigned += len(chunk)
        idxs = [
            (i.get("payload") or {}).get("frame_index")
            for i in chunk
            if (i.get("payload") or {}).get("frame_index") is not None
        ]
        blocks.append(
            {
                "assignee_id": assignee_id,
                "count": len(chunk),
                "first_frame": idxs[0] if idxs else None,
                "last_frame": idxs[-1] if idxs else None,
            }
        )

    return {
        "assigned": assigned,
        "skipped": len(in_source) - len(free),
        "blocks": blocks,
    }


def _is_plain_name(name: str) -> bool:
    """True when `name` is one ordinary path component — safe to append to a
    directory without leaving it."""
    return (
        bool(name)
        and name not in (".", "..")
        and "/" not in name
        and "\x00" not in name
    )


def delete_video(project_id: int, source_video: str) -> int:
    """Delete every frame of `source_video` (items + annotations + frame JPGs),
    plus the original video file and the now-empty frames directory.

    Returns how many items were removed.

    `source_video` comes straight from the URL path. It is matched against
    item payloads as-is, but it only becomes a directory or file name when it
    is a single plain path component: `.` would name `frames/` itself, `..`
    the whole project, and an unescaped `*` every original in `_videos/`.
    """
    import glob
    import shutil

    count = 0
    for item in storage.list_items(project_id):
        if (item.get("payload") or {}).get("source_video") != source_video:
            continue
        if storage.delete_item(project_id, item["id"]):
            count += 1

    if not _is_plain_name(source_video):
        return count

    pdir = storage.project_dir(project_id)
    # Remove the frames folder (may still exist if empty)
    frames_dir = pdir / "frames" / source_video
    if frames_dir.is_dir():
        shutil.rmtree(frames_dir, ignore_errors=True)
    # Remove the source video file (any extension)
    videos_dir = pdir / "_videos"
    if videos_dir.exists():
        for f in videos_dir.glob(f"{glob.escape(source_video)}.*"):
            try:
                f.unlink()
            except OSError:
                pass
    return count


def latest_annotations_by_item(project_id: int) -> dict[int, dict]:
    """One annotation per item id, most recently updated wins.

    An item can legitimately carry several annotation files — they are keyed
    `{item_id}__{annotator_id}.json`, so an admin annotating an unassigned item
    files it under themselves, and a later assignee saving files a second one.
    Reducing that with a plain `{a["item_id"]: a for a in ...}` lets `glob`
    order pick the winner, which is filesystem-dependent: the same data can
    export differently on two runs, and the loser may be a stale partial.

    This resolves it the same way `storage.find_any_annotation_for_item` does,
    so a single item and a whole-project export never disagree about which
    annotation is current.
    """
    out: dict[int, dict] = {}
    for a in storage.list_annotations_for_project(project_id):
        iid = a["item_id"]
        prev = out.get(iid)
        if prev is None or (a.get("updated_at") or "") > (prev.get("updated_at") or ""):
            out[iid] = a
    return out


def user_has_assignment_in_project(project_id: int, user_id: int) -> bool:
    for item in storage.list_items(project_id):
        if item.get("assigned_to") == user_id:
            return True
    return False


# (project directory, user) -> (when it was read, the image_urls they hold).
# A page of thumbnails asks about dozens of frames at once, and the answer
# takes a scan of the whole project. A "yes" may be this old; a "no" never is.
_HELD_FRAMES_TTL = 30.0
_held_frames: dict[tuple[str, int], tuple[float, frozenset[str]]] = {}
_held_frames_lock = threading.Lock()
_monotonic = time.monotonic


def holds_frame(project_id: int, user_id: int, image_url: str) -> bool:
    """Is `image_url` the frame of an item of this project assigned to the user?

    Only the project's own items count: anyone can create a project and put
    any URL in its items.
    """
    key = (str(storage.project_dir(project_id)), user_id)
    asked_at = _monotonic()
    known = _held_frames.get(key)
    if known and asked_at - known[0] < _HELD_FRAMES_TTL and image_url in known[1]:
        return True
    with _held_frames_lock:
        # Requests that waited here share the scan made meanwhile.
        known = _held_frames.get(key)
        if not known or known[0] <= asked_at:
            read_at = _monotonic()
            urls = (
                (i.get("payload") or {}).get("image_url")
                for i in storage.list_items(project_id)
                if i.get("assigned_to") == user_id
            )
            known = (read_at, frozenset(u for u in urls if isinstance(u, str)))
            _held_frames[key] = known
    return image_url in known[1]


def project_ids_assigned_to_user(user_id: int) -> set[int]:
    """Scan all projects for items assigned to user_id — small-scale OK."""
    out: set[int] = set()
    for p in storage.list_projects():
        if user_has_assignment_in_project(p["id"], user_id):
            out.add(p["id"])
    return out


def get(item_id: int) -> dict | None:
    return storage.find_item(item_id)


def get_annotation(project_id: int, item_id: int, annotator_id: int) -> AnnotationRead | None:
    # Fast path: the requested annotator's file. Falls back to scanning the
    # item's annotation directory so admin/owner viewers (and reassigned
    # items where the annotation lives under the previous assignee's id)
    # still surface the existing work.
    d = storage.load_annotation(project_id, item_id, annotator_id)
    if d is None:
        d = storage.find_any_annotation_for_item(project_id, item_id)
    return AnnotationRead.model_validate(d) if d else None


def delete(item_id: int) -> bool:
    item = storage.find_item(item_id)
    if not item:
        return False
    return storage.delete_item(item["project_id"], item["id"])


def clear_annotation(item_id: int) -> bool:
    item = storage.find_item(item_id)
    if not item:
        return False
    storage.delete_annotations_for_item(item["project_id"], item["id"])
    item["status"] = ItemStatus.pending.value
    storage.save_item(item)
    return True


def delete_annotated(project_id: int) -> int:
    count = 0
    for item in storage.list_items(project_id):
        if item.get("status") in (ItemStatus.done.value, ItemStatus.reviewed.value):
            if storage.delete_item(project_id, item["id"]):
                count += 1
    return count


# Pairs of (label, left_id, right_id) used by the L/R-swap heuristic. Eyes
# and ears are intentionally excluded — they sit too close to the centerline
# on small heads to be reliable orientation evidence (and one is often
# occluded). Pose schemas without these ids will simply skip them.
_LR_PAIRS: list[tuple[str, int, int]] = [
    ("shoulder", 5, 6),
    ("elbow", 7, 8),
    ("wrist", 9, 10),
    ("hip", 11, 12),
    ("knee", 13, 14),
    ("ankle", 15, 16),
]


def _classify_pair(left_kp: list, right_kp: list) -> str | None:
    """COCO convention puts left_*.x > right_*.x for a frontal subject (left
    is anatomically the subject's left, which is the viewer's right). Returns
    'mirror' if the saved pair disagrees, 'coco' if it matches, None if a
    side is missing/unlabeled or both share the same x."""

    def vis(kp: list) -> bool:
        return isinstance(kp, list) and len(kp) >= 3 and kp[2] in (1, 2)

    if not vis(left_kp) or not vis(right_kp):
        return None
    if left_kp[0] == right_kp[0]:
        return None
    return "coco" if left_kp[0] > right_kp[0] else "mirror"


def _vis(kp: list) -> bool:
    return isinstance(kp, list) and len(kp) >= 3 and kp[2] in (1, 2)


def _check_lr_swap(kps: list, mirror_threshold: int = 3) -> dict | None:
    mirror_pairs: list[str] = []
    coco_pairs: list[str] = []
    for name, lid, rid in _LR_PAIRS:
        verdict = _classify_pair(kps[lid], kps[rid])
        if verdict == "mirror":
            mirror_pairs.append(name)
        elif verdict == "coco":
            coco_pairs.append(name)
    if len(mirror_pairs) < mirror_threshold:
        return None
    return {
        "kind": "lr_swap",
        "summary": (
            f"{len(mirror_pairs)}/{len(_LR_PAIRS)} paired keypoints look mirrored "
            f"({', '.join(mirror_pairs)}). Likely a left/right swap — but a "
            "non-supine pose can also trigger this."
        ),
        "details": {
            "mirror_pairs": mirror_pairs,
            "coco_pairs": coco_pairs,
            "score": f"{len(mirror_pairs)}/{len(_LR_PAIRS)}",
        },
    }


def _check_out_of_image(kps: list, payload: dict) -> dict | None:
    """Flag visible keypoints that fall outside the frame's bounds. Skipped
    silently if width/height aren't in the payload (some legacy / external
    imports don't set them)."""
    w = payload.get("width")
    h = payload.get("height")
    if not isinstance(w, int) or not isinstance(h, int) or w <= 0 or h <= 0:
        return None
    bad: list[dict] = []
    for kp_def in COCO_KP_NAMES:
        idx, name = kp_def
        if idx >= len(kps):
            continue
        kp = kps[idx]
        if not _vis(kp):
            continue
        x, y = kp[0], kp[1]
        if x < 0 or x > w or y < 0 or y > h:
            bad.append({"name": name, "x": x, "y": y})
    if not bad:
        return None
    parts = ", ".join(b["name"] for b in bad)
    return {
        "kind": "out_of_image",
        "summary": (
            f"{len(bad)} keypoint{'s' if len(bad) != 1 else ''} land outside "
            f"the {w}×{h} frame ({parts})."
        ),
        "details": {"bad_keypoints": bad, "frame": {"width": w, "height": h}},
    }


def _midpoint(kps: list, lid: int, rid: int) -> tuple[float, float] | None:
    l, r = kps[lid], kps[rid]
    if not (_vis(l) and _vis(r)):
        return None
    return ((l[0] + r[0]) / 2.0, (l[1] + r[1]) / 2.0)


def _check_impossible_anatomy(kps: list) -> dict | None:
    """Project the head→ankles axis and verify shoulder/hip/knee fall in
    the expected order along it. Works for any orientation (head-up,
    head-down, sideways) because the axis is derived from the data, not
    assumed. Needs nose + at least one ankle pair to anchor the axis."""
    nose = kps[0] if len(kps) > 0 else None
    mid_an = _midpoint(kps, 15, 16)
    if not (nose and _vis(nose) and mid_an):
        return None
    ax = mid_an[0] - nose[0]
    ay = mid_an[1] - nose[1]
    axis_sq = ax * ax + ay * ay
    if axis_sq < 1:  # nose and ankles essentially overlap — meaningless axis
        return None

    def proj(p: tuple[float, float]) -> float:
        return ((p[0] - nose[0]) * ax + (p[1] - nose[1]) * ay) / axis_sq

    landmarks: list[tuple[str, float]] = [("nose", 0.0)]
    for label, lid, rid in (
        ("shoulder", 5, 6),
        ("hip", 11, 12),
        ("knee", 13, 14),
    ):
        m = _midpoint(kps, lid, rid)
        if m is not None:
            landmarks.append((label, proj(m)))
    landmarks.append(("ankle", 1.0))
    if len(landmarks) < 3:
        return None
    # Walk pairwise; record any out-of-order pair. Tolerance avoids tiny
    # numerical wobbles flagging healthy poses (e.g. shoulder slightly above
    # the nose-ankle line counts as in-order, not a violation).
    EPS = 0.02
    violations: list[str] = []
    for i in range(len(landmarks) - 1):
        a_name, a_t = landmarks[i]
        b_name, b_t = landmarks[i + 1]
        if a_t > b_t + EPS:
            violations.append(f"{b_name} ahead of {a_name} along the body axis")
    if not violations:
        return None
    return {
        "kind": "impossible_anatomy",
        "summary": (
            "Body landmarks are out of head→ankle order: "
            + "; ".join(violations)
            + ". Could be a swap, or a curled/folded pose."
        ),
        "details": {"violations": violations},
    }


# COCO-17 keypoint names paired with their id, used by the out_of_image
# detail formatter. (Order is the canonical COCO order.)
COCO_KP_NAMES: list[tuple[int, str]] = [
    (0, "nose"),
    (1, "left_eye"),
    (2, "right_eye"),
    (3, "left_ear"),
    (4, "right_ear"),
    (5, "left_shoulder"),
    (6, "right_shoulder"),
    (7, "left_elbow"),
    (8, "right_elbow"),
    (9, "left_wrist"),
    (10, "right_wrist"),
    (11, "left_hip"),
    (12, "right_hip"),
    (13, "left_knee"),
    (14, "right_knee"),
    (15, "left_ankle"),
    (16, "right_ankle"),
]


def find_outliers(
    project_id: int,
    source_video: str | None = None,
    assigned_to: int | None = None,
    unassigned: bool = False,
) -> list[dict]:
    """Run all heuristics over every annotated item; return one entry per
    item that has at least one issue. Soft signal — this never modifies
    anything; the caller (admin/owner UI) picks each one to review.

    Optional filters mirror the items list UI so the scan can be scoped to
    the frames the user is looking at: a specific `source_video`, a specific
    `assigned_to` annotator, or only `unassigned` items. With no filters set,
    every annotated item is scanned. `unassigned=True` takes precedence over
    `assigned_to`.
    """
    out: list[dict] = []
    # One directory listing for the whole scan. Looking each item up on its
    # own (`find_any_annotation_for_item`) globs the directory per item, which
    # made the scan quadratic in the size of the project.
    annotations = latest_annotations_by_item(project_id)
    for item in storage.list_items(project_id):
        if item.get("status") not in (ItemStatus.done.value, ItemStatus.reviewed.value):
            continue
        if unassigned:
            if item.get("assigned_to") is not None:
                continue
        elif assigned_to is not None and item.get("assigned_to") != assigned_to:
            continue
        if source_video is not None:
            if (item.get("payload") or {}).get("source_video") != source_video:
                continue
        ann = annotations.get(item["id"])
        if not ann:
            continue
        kps = (ann.get("value") or {}).get("keypoints") or []
        if len(kps) < 17:
            continue
        payload = item.get("payload") or {}
        outliers = [
            check
            for check in (
                _check_lr_swap(kps),
                _check_out_of_image(kps, payload),
                _check_impossible_anatomy(kps),
            )
            if check is not None
        ]
        if not outliers:
            continue
        out.append(
            {
                "id": item["id"],
                "project_id": item["project_id"],
                "payload": payload,
                "status": item["status"],
                "assigned_to": item.get("assigned_to"),
                "review_note": item.get("review_note"),
                "outliers": outliers,
            }
        )
    return out


def approve_all_done(project_id: int, source_video: str | None = None) -> int:
    """Mark every 'done' item as 'reviewed' (optionally restricted to one
    source video). Items already 'reviewed' are skipped silently. Returns
    the count of items touched."""
    count = 0
    for item in storage.list_items(project_id):
        if item.get("status") != ItemStatus.done.value:
            continue
        if source_video is not None:
            sv = (item.get("payload") or {}).get("source_video")
            if sv != source_video:
                continue
        item["status"] = ItemStatus.reviewed.value
        item.pop("review_note", None)
        storage.save_item(item)
        count += 1
    return count


def _expected_kpts(project: dict | None) -> int:
    """Keypoint count expected for a pose project's schema (tolerant read)."""
    schema = (project or {}).get("keypoint_schema") or "infant"
    return 7 if schema == "rodent" else 17


def _status_for(project: dict | None, value: dict) -> str:
    """For pose projects, 'done' requires every keypoint to be addressed —
    either labeled (v>0) or explicitly marked out-of-frame via the parallel
    `out_of_frame` boolean array. Non-pose projects are 'done' on any save.

    The `out_of_frame` field is a NeoLabel addition; legacy annotations omit
    it and fall back to the v>0 check, so historical data is unaffected.
    Externally, an OOF keypoint stays as [0,0,0]/v=0 in the COCO array — the
    same encoding standard COCO datasets use for "not in image".
    """
    if not project or project.get("type") != "pose_detection":
        return ItemStatus.done.value
    expected = _expected_kpts(project)
    kps = value.get("keypoints") or []
    if len(kps) != expected:
        return ItemStatus.in_progress.value
    oof = value.get("out_of_frame") or []
    for i, k in enumerate(kps):
        labeled = isinstance(k, list) and len(k) >= 3 and k[2] > 0
        out_of_frame = i < len(oof) and bool(oof[i])
        if not (labeled or out_of_frame):
            return ItemStatus.in_progress.value
    return ItemStatus.done.value


class InvalidAnnotation(ValueError):
    """A pose annotation value that is not shaped the way SPEC §2 says."""


def _is_coordinate(x: object) -> bool:
    # bool is an int subclass, and json.loads turns the bare words NaN and
    # Infinity into floats — neither is a pixel position.
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _keypoints_problem(kps: object) -> str | None:
    """Why `kps` is not a list of `[x, y, v]` triples, or None when it is.

    Everything that reads keypoints back — the YOLO/COCO exporters, the
    outlier scan, the rotate transform — unpacks three numbers per entry, so
    a single `[x, y]` stored through the API used to turn every export of the
    project into a 500. The count is deliberately not checked here: a short
    array is legal and just never reaches `done`.
    """
    if not isinstance(kps, list):
        return "keypoints must be a list of [x, y, v] triples"
    for i, k in enumerate(kps):
        ok = (
            isinstance(k, list)
            and len(k) == 3
            and _is_coordinate(k[0])
            and _is_coordinate(k[1])
            and _is_coordinate(k[2])
            and k[2] in (0, 1, 2)
        )
        if not ok:
            return (
                f"keypoints[{i}] must be [x, y, v]: two finite numbers and a "
                "visibility of 0, 1 or 2"
            )
    return None


def pose_value_problem(value: dict) -> str | None:
    """Why `value` is not a well-formed pose annotation, or None when it is.
    Keys other than `keypoints` / `out_of_frame` are not looked at."""
    kps = value.get("keypoints")
    if kps is None:
        kps = []
    problem = _keypoints_problem(kps)
    if problem:
        return problem
    oof = value.get("out_of_frame")
    if oof is not None and not (
        isinstance(oof, list)
        and len(oof) == len(kps)
        and all(isinstance(flag, bool) for flag in oof)
    ):
        return "out_of_frame must be a list of booleans, one per keypoint"
    return None


def upsert_annotation(item: dict, annotator_id: int, data: AnnotationUpsert) -> AnnotationRead:
    """Raises InvalidAnnotation — before anything is written — when the item
    belongs to a pose project and `data.value` is malformed."""
    pid = item["project_id"]
    project = storage.load_project(pid)
    if project and project.get("type") == "pose_detection":
        problem = pose_value_problem(data.value)
        if problem:
            raise InvalidAnnotation(problem)
    existing = storage.load_annotation(pid, item["id"], annotator_id)
    now = _now()
    if existing:
        existing["value"] = data.value
        existing["updated_at"] = now
        record = existing
    else:
        record = {
            "id": storage.next_id("annotations"),
            "item_id": item["id"],
            "annotator_id": annotator_id,
            "value": data.value,
            "created_at": now,
            "updated_at": now,
        }
    storage.save_annotation(pid, record)
    item["status"] = _status_for(project, data.value)
    # Once the annotator brings the item back to 'done', clear any prior
    # review_note: they've responded to the feedback. Partial saves
    # (in_progress) keep the note so the prompt doesn't disappear mid-fix.
    if item["status"] == ItemStatus.done.value:
        item.pop("review_note", None)
    storage.save_item(item)
    return AnnotationRead.model_validate(record)


def review_item(item: dict, action: str, note: str | None) -> dict:
    """Curation action by admin/owner. See ItemReviewIn for the enum."""
    if action == "approve":
        item["status"] = ItemStatus.reviewed.value
        item.pop("review_note", None)
    elif action == "unapprove":
        # Revert a prior approval. Annotation is untouched; admin/owner can
        # then re-approve, send back, or leave it 'done' for someone else.
        item["status"] = ItemStatus.done.value
        item.pop("review_note", None)
    elif action == "send_back":
        item["status"] = ItemStatus.in_progress.value
        if note and note.strip():
            item["review_note"] = note.strip()
        else:
            item.pop("review_note", None)
    else:
        raise ValueError(f"unknown review action: {action!r}")
    storage.save_item(item)
    return item


def _jpeg_size(path: Path) -> tuple[int, int] | None:
    """Read JPEG width/height from SOF marker — avoids a Pillow dependency."""
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"\xff\xd8":
                return None
            while True:
                b = f.read(1)
                while b and b != b"\xff":
                    b = f.read(1)
                marker = f.read(1)
                while marker == b"\xff":
                    marker = f.read(1)
                if not marker:
                    return None
                if marker[0] in (0xC0, 0xC1, 0xC2, 0xC3):
                    f.read(3)  # length(2) + precision(1)
                    h = int.from_bytes(f.read(2), "big")
                    w = int.from_bytes(f.read(2), "big")
                    return w, h
                size = int.from_bytes(f.read(2), "big")
                f.seek(size - 2, 1)
    except OSError:
        return None


def _yolo_schema_meta(project: dict) -> tuple[int, list[int], str, str]:
    """Return (num_kpts, flip_idx, class_name, schema_label) for a pose project.

    `infant` → 17 COCO keypoints (default when the field predates the schema).
    `rodent` → 7 keypoints (N, LEar, REar, BC, TB, TM, TT) for OF / EPM.
    """
    schema = project.get("keypoint_schema") or "infant"
    if schema == "rodent":
        # Top-down horizontal flip: LEar (1) and REar (2) swap; rest self-map.
        return (
            7,
            [0, 2, 1, 3, 4, 5, 6],
            "rodent",
            "rodent (7 keypoints: N, LEar, REar, BC, TB, TM, TT)",
        )
    # COCO horizontal-flip index: swaps left<->right joints.
    return (
        17,
        [0, 2, 1, 4, 3, 6, 5, 8, 7, 10, 9, 12, 11, 14, 13, 16, 15],
        "person",
        "COCO 17 keypoints",
    )


def eligible_pose_items(
    project_id: int, num_kpts: int
) -> Iterator[tuple[dict, Path, int, int, list]]:
    """Yield (item, src, w, h, kps) for every export-eligible pose item, in
    `storage.list_items` order. Shared by the YOLO and COCO exporters so both
    see the SAME ordered set — which is what makes their seeded splits match.

    Eligibility (all must hold): has an annotation; its keypoints are
    well-formed `[x, y, v]` triples and their count matches the schema;
    `image_url` names a frame of this project that exists on disk; its JPEG
    dims are readable; at least one keypoint is visible (v>0).
    """
    items = storage.list_items(project_id)
    anns = latest_annotations_by_item(project_id)

    for item in items:
        ann = anns.get(item["id"])
        if not ann:
            continue
        kps = (ann.get("value") or {}).get("keypoints") or []
        if _keypoints_problem(kps) is not None or len(kps) != num_kpts:
            continue
        src = storage.frame_path(project_id, (item.get("payload") or {}).get("image_url"))
        if src is None or not src.exists():
            continue
        dims = _jpeg_size(src)
        if not dims:
            continue
        w, h = dims
        if not any(v > 0 for *_, v in kps):
            continue
        yield item, src, w, h, kps


def _yolo_records(
    project_id: int, num_kpts: int, exclude_occluded: bool = False
) -> Iterator[tuple[Path, str, str, str]]:
    """Yield (src_path, stem, label_line, source_video) per export-eligible item.

    The label line is the normalized YOLO-pose row `0 cx cy w h x1 y1 v1 ...`.
    When `exclude_occluded` is set, occluded keypoints (v=1) are written as
    `0 0 0` (demoted to v=0) so they carry no keypoint supervision; the bbox
    still uses them.
    """
    for item, src, w, h, kps in eligible_pose_items(project_id, num_kpts):
        visible_pts = [(x, y) for x, y, v in kps if v > 0]
        xs = [p[0] for p in visible_pts]
        ys = [p[1] for p in visible_pts]
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        # pad bbox by 10% on each side
        pad_x = (x1 - x0) * 0.1 or 5
        pad_y = (y1 - y0) * 0.1 or 5
        x0 = max(0, x0 - pad_x)
        x1 = min(w, x1 + pad_x)
        y0 = max(0, y0 - pad_y)
        y1 = min(h, y1 + pad_y)
        cx = (x0 + x1) / 2 / w
        cy = (y0 + y1) / 2 / h
        bw = (x1 - x0) / w
        bh = (y1 - y0) / h

        kp_str = " ".join(
            "0.000000 0.000000 0"
            if (exclude_occluded and v == 1)
            else f"{x / w:.6f} {y / h:.6f} {int(v)}"
            for x, y, v in kps
        )
        label_line = f"0 {cx:.6f} {cy:.6f} {bw:.6f} {bh:.6f} {kp_str}\n"
        stem = f"{item['id']:06d}_{src.stem}"
        source_video = (item.get("payload") or {}).get("source_video") or ""
        yield src, stem, label_line, source_video


def build_yolo_export(
    project_id: int, exclude_occluded: bool = False, video_index: bool = False
) -> tuple[BinaryIO, int]:
    """Build a flat YOLO-pose dataset ZIP (Ultralytics format).

    Everything lands in images/train + labels/train; data.yaml points both
    train and val at images/train. Spills to disk past 64 MiB. Returns a
    file-like at position 0 plus its byte size; caller must close() it.
    """
    project = storage.load_project(project_id) or {}
    num_kpts, flip_idx, class_name, schema_label = _yolo_schema_meta(project)

    spooled = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024, mode="w+b")
    with zipfile.ZipFile(spooled, "w", zipfile.ZIP_DEFLATED) as zf:
        # NOTE: intentionally no `path:` key. Ultralytics resolves relative
        # train/val against `path`; when `path` is missing it falls back to
        # the yaml file's own parent (see ultralytics/data/utils.py
        # `check_det_dataset`). With `path: .` it resolves against CWD
        # instead, which breaks any training run started from a directory
        # that isn't the extracted dataset root.
        zf.writestr(
            "data.yaml",
            f"# YOLO-pose dataset ({schema_label})\n"
            "train: images/train\n"
            "val: images/train\n"
            f"kpt_shape: [{num_kpts}, 3]\n"
            f"flip_idx: {flip_idx}\n"
            f"names:\n  0: {class_name}\n",
        )

        exported = 0
        index_pairs: list[tuple[str, str]] = []
        for src, stem, label_line, source_video in _yolo_records(
            project_id, num_kpts, exclude_occluded
        ):
            zf.write(src, f"images/train/{stem}{src.suffix}")
            zf.writestr(f"labels/train/{stem}.txt", label_line)
            exported += 1
            if video_index:
                index_pairs.append((source_video, src.stem))

        occ_note = "Occluded keypoints (v=1): excluded from training\n" if exclude_occluded else ""
        zf.writestr(
            "README.txt",
            f"NeoLabel YOLO-pose export\n"
            f"Project: {project_id}\n"
            f"Exported: {exported} annotated frames\n"
            f"Format: Ultralytics YOLO-pose, {schema_label}\n"
            f"{occ_note}"
            f"Train with e.g.:\n"
            f"  yolo pose train data=data.yaml model=yolo11n-pose.pt epochs=100\n"
            f"(same yaml works for YOLOv8/v11/v12/v26 pose.)\n",
        )
        if video_index:
            zf.writestr("video_index.csv", build_video_index_csv(index_pairs))

    size = spooled.tell()
    spooled.seek(0)
    return spooled, size


def partition_records(
    seq: list, train: int, val: int, test: int, seed: int
) -> list[tuple[str, list]]:
    """Shuffle `seq` with a seeded RNG and partition by floor counts.

    Returns [("train", [...]), ("val", [...]), ("test", [...])]. train and val
    get exact floor counts; the catch-all split absorbs the remainder so no
    element is ever dropped — `test` when test > 0, otherwise `val` (and the
    test split is omitted). Shared by the YOLO and COCO split exporters so
    identical inputs + params produce identical assignments.
    """
    seq = list(seq)
    random.Random(seed).shuffle(seq)
    n = len(seq)
    n_train = n * train // 100
    n_val = n * val // 100
    if test > 0:
        return [
            ("train", seq[:n_train]),
            ("val", seq[n_train : n_train + n_val]),
            ("test", seq[n_train + n_val :]),
        ]
    return [
        ("train", seq[:n_train]),
        ("val", seq[n_train:]),
    ]


def build_yolo_split_export(
    project_id: int,
    train: int,
    val: int,
    test: int,
    seed: int,
    exclude_occluded: bool = False,
) -> tuple[BinaryIO, int]:
    """Build a YOLO-pose dataset ZIP split into train/val/test (Ultralytics).

    Ratios are integer percentages that the caller has already validated to
    sum to 100. The eligible records (same filter as the flat export) are
    shuffled with a seeded RNG and partitioned by floor counts; the catch-all
    split takes the remainder so no frame is dropped. When test == 0 the test
    folders and the data.yaml `test:` key are omitted and val is the catch-all.

    Layout:
        data.yaml
        images/{train,val,test}/<stem>.jpg
        labels/{train,val,test}/<stem>.txt
    """
    project = storage.load_project(project_id) or {}
    num_kpts, flip_idx, class_name, schema_label = _yolo_schema_meta(project)

    records = list(_yolo_records(project_id, num_kpts, exclude_occluded))
    splits = partition_records(records, train, val, test, seed)

    spooled = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024, mode="w+b")
    with zipfile.ZipFile(spooled, "w", zipfile.ZIP_DEFLATED) as zf:
        yaml_lines = [
            f"# YOLO-pose dataset ({schema_label})",
            "train: images/train",
            "val: images/val",
        ]
        if test > 0:
            yaml_lines.append("test: images/test")
        yaml_lines += [
            f"kpt_shape: [{num_kpts}, 3]",
            f"flip_idx: {flip_idx}",
            "names:",
            f"  0: {class_name}",
            "",
        ]
        zf.writestr("data.yaml", "\n".join(yaml_lines))

        counts: dict[str, int] = {}
        for split_name, recs in splits:
            counts[split_name] = len(recs)
            for src, stem, label_line, _source_video in recs:
                zf.write(src, f"images/{split_name}/{stem}{src.suffix}")
                zf.writestr(f"labels/{split_name}/{stem}.txt", label_line)

        count_str = ", ".join(f"{k}={v}" for k, v in counts.items())
        occ_note = "Occluded keypoints (v=1): excluded from training\n" if exclude_occluded else ""
        zf.writestr(
            "README.txt",
            f"NeoLabel YOLO-pose split export\n"
            f"Project: {project_id}\n"
            f"Format: Ultralytics YOLO-pose, {schema_label}\n"
            f"Split: train={train}% val={val}% test={test}% (seed={seed})\n"
            f"Frames per split: {count_str}\n"
            f"{occ_note}"
            f"Train with e.g.:\n"
            f"  yolo pose train data=data.yaml model=yolo11n-pose.pt epochs=100\n"
            f"(same yaml works for YOLOv8/v11/v12/v26 pose.)\n",
        )

    size = spooled.tell()
    spooled.seek(0)
    return spooled, size


def build_bundle_export(project_id: int, video_index: bool = False) -> tuple[BinaryIO, int]:
    """Build a self-contained ZIP with annotations.json + source images.

    Structure:
        README.txt
        annotations.json        — JSON array of rows, image_url rewritten
                                  to the archive-relative path
        images/<stem>.<ext>     — source frames referenced by items

    Items whose `payload.image_url` names no file inside this project's
    `frames/` (missing on disk, external, or pointing anywhere else — see
    `storage.frame_path`) keep their original URL untouched and no image is
    bundled for them — the row still makes it into the json.
    """
    items = storage.list_items(project_id)
    anns = latest_annotations_by_item(project_id)

    spooled = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024, mode="w+b")
    rows: list[dict] = []
    included_images = 0
    seen: set[str] = set()
    index_pairs: list[tuple[str, str]] = []

    with zipfile.ZipFile(spooled, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in items:
            ann_value = anns.get(item["id"], {}).get("value") if item["id"] in anns else None
            payload = dict(item.get("payload") or {})
            if video_index:
                ref = _frame_ref(item.get("payload") or {})
                if ref:
                    index_pairs.append(ref)
            src = storage.frame_path(project_id, payload.get("image_url"))
            if src is not None and src.is_file():
                stem = f"{item['id']:06d}_{src.stem}"
                arc = f"images/{stem}{src.suffix}"
                if arc not in seen:
                    zf.write(src, arc)
                    seen.add(arc)
                    included_images += 1
                payload["image_url"] = arc
            rows.append(
                {
                    "id": item["id"],
                    "payload": payload,
                    "status": item["status"],
                    "annotation": ann_value,
                }
            )

        zf.writestr(
            "annotations.json",
            json.dumps(rows, default=str, ensure_ascii=False, indent=2),
        )
        zf.writestr(
            "README.txt",
            f"NeoLabel full bundle\n"
            f"Project: {project_id}\n"
            f"Items: {len(rows)}\n"
            f"Images included: {included_images}\n"
            f"\nannotations.json is a JSON array, one record per item.\n"
            f"Each payload.image_url is a path relative to this archive\n"
            f"(images/<stem>.<ext>), so the bundle can be unzipped and\n"
            f"consumed as-is on any machine.\n",
        )
        if video_index:
            zf.writestr("video_index.csv", build_video_index_csv(index_pairs))

    size = spooled.tell()
    spooled.seek(0)
    return spooled, size


def _frame_ref(payload: dict) -> tuple[str, str] | None:
    """(source_video, frame_stem) for a payload that references a frame, else None.

    frame_stem is the image's file stem, e.g. "f_000123". source_video defaults
    to "" when absent (COCO-imported standalone images have no source video).
    """
    image_url = (payload or {}).get("image_url")
    if not isinstance(image_url, str) or not image_url:
        return None
    source_video = (payload or {}).get("source_video") or ""
    return source_video, Path(image_url).stem


def _frame_sort_key(stem: str) -> tuple[int, object]:
    """Numeric "f_<digits>" stems sort by their integer; anything else sorts
    after, lexicographically. Keeps min/max well-defined for imported data."""
    if stem.startswith("f_") and stem[2:].isdigit():
        return (0, int(stem[2:]))
    return (1, stem)


def _frame_label(stem: str) -> object:
    """Display value for a frame boundary: the int for "f_<digits>", else the stem."""
    if stem.startswith("f_") and stem[2:].isdigit():
        return int(stem[2:])
    return stem


def build_video_index_csv(pairs: Iterable[tuple[str, str]]) -> str:
    """Per-video manifest CSV from (source_video, frame_stem) pairs.

    Columns: source_video, first_frame, last_frame, num_frames. Rows are ordered
    by each video's first appearance in `pairs`. first/last are the min/max frame
    by `_frame_sort_key`; num_frames is the count of that video's frames present.
    """
    groups: dict[str, list[str]] = {}
    for source_video, stem in pairs:
        groups.setdefault(source_video, []).append(stem)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["source_video", "first_frame", "last_frame", "num_frames"])
    for source_video, stems in groups.items():
        ordered = sorted(stems, key=_frame_sort_key)
        writer.writerow(
            [source_video, _frame_label(ordered[0]), _frame_label(ordered[-1]), len(stems)]
        )
    return buf.getvalue()


def zip_bytes(entries: list[tuple[str, bytes]]) -> tuple[BinaryIO, int]:
    """Spooled (64 MiB) ZIP_DEFLATED archive from in-memory (name, bytes)
    entries. Returns (file-like at position 0, byte size); caller closes."""
    spooled = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024, mode="w+b")
    with zipfile.ZipFile(spooled, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    size = spooled.tell()
    spooled.seek(0)
    return spooled, size


def _iter_export_rows(project_id: int) -> Iterator[dict]:
    """Shared row source for JSON/JSONL/CSV — yields one row at a time so the
    caller can stream without materializing the whole list. Pending items
    are emitted with `annotation: null`; filtering is downstream."""
    items = storage.list_items(project_id)
    anns = latest_annotations_by_item(project_id)
    for i in items:
        yield {
            "id": i["id"],
            "payload": i["payload"],
            "status": i["status"],
            "annotation": anns.get(i["id"], {}).get("value") if i["id"] in anns else None,
        }


def iter_export_json(project_id: int) -> Iterator[bytes]:
    """Stream a JSON array one element at a time — no backend buffering."""
    yield b"["
    first = True
    for row in _iter_export_rows(project_id):
        prefix = b"" if first else b","
        first = False
        yield prefix + json.dumps(row, default=str, ensure_ascii=False).encode("utf-8")
    yield b"]"


def iter_export_jsonl(project_id: int) -> Iterator[bytes]:
    for row in _iter_export_rows(project_id):
        yield (json.dumps(row, default=str, ensure_ascii=False) + "\n").encode("utf-8")


def iter_export_csv(project_id: int) -> Iterator[bytes]:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "payload", "status", "annotation"])
    yield buf.getvalue().encode("utf-8")
    buf.seek(0)
    buf.truncate()
    for r in _iter_export_rows(project_id):
        writer.writerow(
            [
                r["id"],
                json.dumps(r["payload"], ensure_ascii=False),
                r["status"],
                json.dumps(r["annotation"], ensure_ascii=False) if r["annotation"] else "",
            ]
        )
        yield buf.getvalue().encode("utf-8")
        buf.seek(0)
        buf.truncate()


_TEXT_SERIALIZERS = {
    "json": iter_export_json,
    "jsonl": iter_export_jsonl,
    "csv": iter_export_csv,
}


def build_text_export_zip(project_id: int, fmt: str) -> tuple[BinaryIO, int]:
    """ZIP [project_<id>.<fmt> + video_index.csv] for the text formats.

    The inner file is byte-identical to the streamed (flag-off) output — it
    reuses the same serializer. The manifest reflects every exported row that
    references a frame (these formats include pending items too)."""
    body = b"".join(_TEXT_SERIALIZERS[fmt](project_id))
    pairs = [
        ref for row in _iter_export_rows(project_id) if (ref := _frame_ref(row["payload"]))
    ]
    csv_text = build_video_index_csv(pairs)
    return zip_bytes(
        [(f"project_{project_id}.{fmt}", body), ("video_index.csv", csv_text.encode("utf-8"))]
    )
