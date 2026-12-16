"""The three ingest routes hand their upload to ffmpeg, which runs for about as
long as the video is long. That must not happen on the event loop: while one
admin uploads, every other request — each annotator's autosave included — has
to keep being answered. A route declared `async def` that calls a blocking
function stalls the whole API for the duration.

These tests share one event loop between the app and the test (httpx's
ASGITransport), which is what makes the stall observable.
"""

from __future__ import annotations

import asyncio
import threading
import time

import httpx
import pytest

from app.main import app
from app.services import image_import as image_import_service
from app.services import import_coco as import_coco_service
from app.services import video as video_service

INGEST_ROUTES = [
    pytest.param("videos", video_service, "extract_frames", {"fps": "1"}, id="video"),
    pytest.param("import-coco", import_coco_service, "import_coco_pose", {}, id="coco"),
    pytest.param("import-images", image_import_service, "import_images", {}, id="images"),
]


@pytest.mark.parametrize(("route", "service", "function", "form"), INGEST_ROUTES)
async def test_other_requests_are_served_while_an_ingest_runs(
    route, service, function, form, monkeypatch, admin_headers
):
    started = threading.Event()
    release = threading.Event()
    outcome: dict[str, bool] = {}

    def slow_ingest(*_args, **_kwargs):
        """Stands in for ffmpeg. Only the test can let it go, and the test
        can only do that if the event loop is free while this runs."""
        started.set()
        outcome["released"] = release.wait(timeout=5)
        return {"video": "clip", "frames": 0}

    monkeypatch.setattr(service, function, slow_ingest)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
        project = await api.post(
            "/api/v1/projects",
            json={"name": "ingest", "type": "pose_detection"},
            headers=admin_headers,
        )
        assert project.status_code == 201, project.text

        ingest = asyncio.create_task(
            api.post(
                f"/api/v1/projects/{project.json()['id']}/{route}",
                files={"file": ("clip.bin", b"dummy", "application/octet-stream")},
                data=form,
                headers=admin_headers,
            )
        )
        while not started.is_set() and not ingest.done():
            await asyncio.sleep(0.01)

        health = await api.get("/health")
        release.set()
        response = await ingest

    assert response.status_code == 201, response.text
    assert health.status_code == 200
    assert outcome["released"], "the event loop was stuck behind the ingest"


def _second_job(kind: str, project_id: int) -> dict:
    """Request arguments for the job that arrives while a video is uploading."""
    upload = {"files": {"file": ("other.bin", b"dummy", "application/octet-stream")}}
    base = f"/api/v1/projects/{project_id}"
    return {
        "video": {"url": f"{base}/videos", "data": {"fps": "1"}, **upload},
        "coco": {"url": f"{base}/import-coco", **upload},
        "images": {"url": f"{base}/import-images", **upload},
        "rotate": {"url": f"{base}/videos/clip/rotate", "json": {"degrees": 90}},
    }[kind]


@pytest.mark.parametrize("second", ["video", "coco", "images", "rotate"])
async def test_frame_writing_jobs_run_one_at_a_time(second, monkeypatch, admin_headers):
    """Off the event loop, two of these could run at once — and the services
    are not written for that: `extract_frames` clears and re-reads
    `frames/<name>/`, `import_images` numbers from what is already there, and
    `rotate_video` rewrites frames in place. The stalled loop used to keep
    them apart as a side effect; that guarantee has to survive the fix."""
    guard = threading.Lock()
    running = 0
    most_at_once = 0

    def job(result):
        def run(*_args, **_kwargs):
            nonlocal running, most_at_once
            with guard:
                running += 1
                most_at_once = max(most_at_once, running)
            time.sleep(0.3)
            with guard:
                running -= 1
            return result

        return run

    monkeypatch.setattr(video_service, "extract_frames", job({"video": "clip", "frames": 0}))
    monkeypatch.setattr(import_coco_service, "import_coco_pose", job({"items_created": 0}))
    monkeypatch.setattr(image_import_service, "import_images", job({"items_created": 0}))
    monkeypatch.setattr(video_service, "rotate_video", job(1))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
        project = await api.post(
            "/api/v1/projects",
            json={"name": "ingest", "type": "pose_detection"},
            headers=admin_headers,
        )
        pid = project.json()["id"]
        responses = await asyncio.gather(
            api.post(headers=admin_headers, **_second_job("video", pid)),
            api.post(headers=admin_headers, **_second_job(second, pid)),
        )

    assert [r.status_code < 300 for r in responses] == [True, True], [r.text for r in responses]
    assert most_at_once == 1
