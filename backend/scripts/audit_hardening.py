"""Read-only audit: which stored records do the stricter rules leave out?

Two rules were tightened after the data in DATA_DIR was written:

* `storage.frame_path` — an item's `payload.image_url` is only followed to a
  file inside **its own project's** `frames/` directory. An item whose
  `/files/...` URL points anywhere else (another project, a path outside
  `frames/`) no longer has its image bundled or exported, and deleting it
  no longer deletes that file.
* `item._keypoints_problem` — the YOLO/COCO exporters skip an annotation
  whose keypoints are not `[x, y, v]` triples instead of failing the export.

On healthy data both lists are empty: every ingest path writes frames under
`projects/<id>/frames/` and keypoints as triples. Run this against the real
data to confirm it, so nothing drops out of an export unannounced.

It needs the new code, so the running (old) container cannot run it. To check
**before** the new backend goes live, build the image and run the audit in a
one-off container — from the repo root on the server, after pulling, with the
same compose flags `scripts/deploy.sh` uses; the running stack is not touched:

    C="docker compose -p neo-label-prod --env-file .env.prod -f docker-compose.prod.yml"
    $C build backend
    $C run --rm --no-deps backend python -m scripts.audit_hardening

Once deployed, `$C exec backend python -m scripts.audit_hardening` does the same.

It only reads. Nothing is written, so it is safe to run on prod. Exit status
is 0 when nothing was found and 1 otherwise.
"""

from __future__ import annotations

import sys

from app.core import storage
from app.services.item import _keypoints_problem


def scan() -> dict[str, list[dict]]:
    stray_frames: list[dict] = []
    malformed: list[dict] = []
    for project in sorted(storage.list_projects(), key=lambda p: p["id"]):
        pid = project["id"]
        for item in storage.list_items(pid):
            url = (item.get("payload") or {}).get("image_url")
            # Only URLs that claim to be local were ever read off disk.
            if (
                isinstance(url, str)
                and url.startswith("/files/")
                and storage.frame_path(pid, url) is None
            ):
                stray_frames.append({"project_id": pid, "item_id": item["id"], "image_url": url})
        if project.get("type") != "pose_detection":
            continue
        for ann in storage.list_annotations_for_project(pid):
            value = ann.get("value")
            kps = value.get("keypoints") if isinstance(value, dict) else None
            problem = _keypoints_problem(kps if kps is not None else [])
            if problem:
                malformed.append(
                    {
                        "project_id": pid,
                        "item_id": ann.get("item_id"),
                        "annotator_id": ann.get("annotator_id"),
                        "problem": problem,
                    }
                )
    malformed.sort(key=lambda m: (m["project_id"], m["item_id"] or 0, m["annotator_id"] or 0))
    return {"stray_frames": stray_frames, "malformed_annotations": malformed}


def main() -> int:
    found = scan()
    stray, malformed = found["stray_frames"], found["malformed_annotations"]

    print(f"Items whose image_url is outside their own project's frames/: {len(stray)}")
    for s in stray:
        print(f"  - project {s['project_id']} item {s['item_id']}: {s['image_url']}")
    print(f"Pose annotations with malformed keypoints: {len(malformed)}")
    for m in malformed:
        print(
            f"  - project {m['project_id']} item {m['item_id']} "
            f"annotator {m['annotator_id']}: {m['problem']}"
        )
    if not stray and not malformed:
        print("\nNothing to do — the stricter rules change nothing for this data.")
        return 0
    print("\nThese records will be left out of exports once the change is deployed.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
