"""Who may open GET /files/...: the same people who may open the item.

A browser asks for a frame through `<img>`, which cannot send a Bearer token,
so these requests are authenticated by a cookie the API sets on the way.
"""

from __future__ import annotations

from http.cookies import SimpleCookie
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.security import create_access_token
from app.services import item as item_service

COOKIE = "neolabel_session"


@pytest.fixture
def media_root(tmp_path, monkeypatch) -> Path:
    # main.py binds its media root once, at import time.
    monkeypatch.setattr("app.main._data_dir", tmp_path)
    return tmp_path


@pytest.fixture
def browser():
    """A client with its own cookie jar, signed in through one API call."""
    from app.main import app

    def _open(headers: dict | None = None) -> TestClient:
        c = TestClient(app)
        if headers:
            assert c.get("/api/v1/auth/me", headers=headers).status_code == 200
        return c

    return _open


def _uid(client, headers) -> int:
    return client.get("/api/v1/auth/me", headers=headers).json()["id"]


def _project(client, headers) -> int:
    r = client.post(
        "/api/v1/projects", json={"name": "p", "type": "pose_detection"}, headers=headers
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _frame(root: Path, pid: int, n: int, assigned_to: int | None = None, url: str | None = None):
    """One frame on disk and the item that shows it. Returns its URL."""
    from app.core import storage

    own_url = f"/files/projects/{pid}/frames/clip/f_{n:06d}.jpg"
    path = root / own_url.removeprefix("/files/")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"jpeg")
    storage.save_item(
        {
            "id": storage.next_id("items"),
            "project_id": pid,
            "payload": {"image_url": url or own_url, "source_video": "clip", "frame_index": n},
            "status": "pending",
            "created_at": "2026-01-01T00:00:00Z",
            "assigned_to": assigned_to,
        }
    )
    return own_url


def _video(root: Path, pid: int) -> str:
    path = root / "projects" / str(pid) / "_videos" / "clip.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"mp4")
    return f"/files/projects/{pid}/_videos/clip.mp4"


# ---------- who gets in ----------


def test_without_a_login_nothing_is_served(client, admin_headers, media_root, browser):
    pid = _project(client, admin_headers)
    frame, video = _frame(media_root, pid, 1), _video(media_root, pid)

    anonymous = browser()

    assert anonymous.get(frame).status_code == 401
    assert anonymous.get(video).status_code == 401
    # Nor does the answer tell which files exist.
    assert anonymous.get(frame.replace("000001", "000099")).status_code == 401


def test_an_image_tag_loads_the_frame_after_any_api_call(
    client, admin_headers, media_root, browser
):
    pid = _project(client, admin_headers)
    frame = _frame(media_root, pid, 1)

    r = browser(admin_headers).get(frame)  # no Authorization header

    assert r.status_code == 200
    assert r.content == b"jpeg"


def test_a_script_may_use_its_bearer_token(client, admin_headers, media_root, browser):
    pid = _project(client, admin_headers)
    frame = _frame(media_root, pid, 1)

    assert browser().get(frame, headers=admin_headers).status_code == 200


def test_an_annotator_sees_only_the_frames_they_hold(
    client, admin_headers, auth_headers, second_user_headers, media_root, browser
):
    alice, bob = _uid(client, auth_headers), _uid(client, second_user_headers)
    pid, other = _project(client, admin_headers), _project(client, admin_headers)
    mine = _frame(media_root, pid, 1, assigned_to=alice)
    his = _frame(media_root, pid, 2, assigned_to=bob)
    nobodys = _frame(media_root, pid, 3)
    elsewhere = _frame(media_root, other, 1, assigned_to=bob)

    page = browser(auth_headers)

    assert page.get(mine).status_code == 200
    assert page.get(his).status_code == 404
    assert page.get(nobodys).status_code == 404
    assert page.get(elsewhere).status_code == 404


def test_the_frame_rev_query_does_not_matter(
    client, admin_headers, auth_headers, media_root, browser
):
    pid = _project(client, admin_headers)
    mine = _frame(media_root, pid, 1, assigned_to=_uid(client, auth_headers))

    assert browser(auth_headers).get(f"{mine}?r=3").status_code == 200


def test_an_annotator_cannot_vouch_for_a_frame_from_their_own_project(
    client, admin_headers, auth_headers, media_root, browser
):
    """Any signed-in user can create a project and put any image_url in it."""
    alice = _uid(client, auth_headers)
    theirs, mine = _project(client, admin_headers), _project(client, auth_headers)
    target = _frame(media_root, theirs, 1)
    _frame(media_root, mine, 1, assigned_to=alice, url=target)

    assert browser(auth_headers).get(target).status_code == 404


def test_owner_and_admin_see_every_frame_and_the_original_video(
    client, admin_headers, auth_headers, second_user_headers, media_root, browser
):
    pid = _project(client, auth_headers)  # alice's own project
    frame = _frame(media_root, pid, 1, assigned_to=_uid(client, second_user_headers))
    video = _video(media_root, pid)

    for who in (auth_headers, admin_headers):
        page = browser(who)
        assert page.get(frame).status_code == 200
        assert page.get(video).status_code == 200


def test_an_annotator_does_not_get_the_original_video(
    client, admin_headers, auth_headers, media_root, browser
):
    pid = _project(client, admin_headers)
    _frame(media_root, pid, 1, assigned_to=_uid(client, auth_headers))

    assert browser(auth_headers).get(_video(media_root, pid)).status_code == 404


def test_expired_session_and_removed_user_are_turned_away(
    client, admin_headers, auth_headers, media_root, browser
):
    from app.core import storage

    alice = _uid(client, auth_headers)
    pid = _project(client, admin_headers)
    mine = _frame(media_root, pid, 1, assigned_to=alice)

    late = browser()
    late.cookies.set(COOKIE, create_access_token(str(alice), expires_minutes=-1))
    assert late.get(mine).status_code == 401

    page = browser(auth_headers)
    assert page.get(mine).status_code == 200
    storage.save_users([u for u in storage.load_users() if u["id"] != alice])
    assert page.get(mine).status_code == 401


# ---------- handing frames around ----------


def test_a_frame_just_assigned_opens_at_once(
    client, admin_headers, auth_headers, media_root, browser
):
    alice = _uid(client, auth_headers)
    pid = _project(client, admin_headers)
    _frame(media_root, pid, 1, assigned_to=alice)
    late = _frame(media_root, pid, 2)
    page = browser(auth_headers)
    assert page.get(late).status_code == 404  # alice's list is remembered by now

    client.patch(
        f"/api/v1/projects/{pid}/videos/clip/assign",
        json={"assignee_id": alice},
        headers=admin_headers,
    ).raise_for_status()

    assert page.get(late).status_code == 200


def test_a_frame_taken_away_closes_within_the_limit(
    client, admin_headers, auth_headers, media_root, browser, monkeypatch
):
    alice = _uid(client, auth_headers)
    pid = _project(client, admin_headers)
    mine = _frame(media_root, pid, 1, assigned_to=alice)
    now = 1000.0
    monkeypatch.setattr(item_service, "_monotonic", lambda: now)
    page = browser(auth_headers)
    assert page.get(mine).status_code == 200

    client.patch(
        f"/api/v1/projects/{pid}/videos/clip/assign",
        json={"assignee_id": None},
        headers=admin_headers,
    ).raise_for_status()
    now += 31

    assert page.get(mine).status_code == 404


def test_a_page_of_thumbnails_reads_the_project_once(
    client, admin_headers, auth_headers, media_root, browser, monkeypatch
):
    from app.core import storage

    alice = _uid(client, auth_headers)
    pid = _project(client, admin_headers)
    frames = [_frame(media_root, pid, n, assigned_to=alice) for n in range(1, 31)]
    page = browser(auth_headers)
    scans = []
    real = storage.list_items
    monkeypatch.setattr(storage, "list_items", lambda p: scans.append(p) or real(p))

    assert {page.get(f).status_code for f in frames} == {200}

    assert len(scans) == 1


# ---------- the cookie ----------


def _set_cookie(response) -> SimpleCookie:
    jar = SimpleCookie()
    for value in response.headers.get_list("set-cookie"):
        jar.load(value)
    return jar


@pytest.mark.parametrize(
    ("frontend_url", "secure"),
    [("https://neolabel.example.org", True), ("http://localhost:5173", False)],
)
def test_cookie_flags(browser, auth_headers, monkeypatch, frontend_url, secure):
    monkeypatch.setattr(settings, "FRONTEND_URL", frontend_url)

    cookie = _set_cookie(browser().get("/api/v1/auth/me", headers=auth_headers))[COOKIE]

    assert cookie["httponly"] is True
    assert cookie["samesite"].lower() == "strict"
    assert cookie["path"] == "/"
    assert bool(cookie["secure"]) is secure


def test_the_cookie_does_not_open_the_api(client, auth_headers, browser):
    """Otherwise any site could make the browser act for the user (CSRF)."""
    page = browser(auth_headers)
    assert page.cookies.get(COOKIE)

    assert page.get("/api/v1/auth/me").status_code == 401
    assert page.get("/api/v1/projects").status_code == 401
    assert page.post("/api/v1/projects", json={"name": "x"}).status_code == 401


def test_the_cookie_is_sent_once_and_follows_the_signed_in_user(
    client, admin_headers, auth_headers, second_user_headers, media_root, browser
):
    pid = _project(client, admin_headers)
    mine = _frame(media_root, pid, 1, assigned_to=_uid(client, auth_headers))
    page = browser(auth_headers)

    again = page.get("/api/v1/auth/me", headers=auth_headers)
    assert "set-cookie" not in again.headers
    assert page.get(mine).status_code == 200

    page.get("/api/v1/auth/me", headers=second_user_headers)  # bob signs in here
    assert page.get(mine).status_code == 404


def test_a_rejected_token_sets_no_cookie(browser):
    r = browser().get("/api/v1/auth/me", headers={"Authorization": "Bearer nonsense"})

    assert r.status_code == 401
    assert "set-cookie" not in r.headers


def test_sign_out_closes_the_images_too(client, admin_headers, media_root, browser):
    pid = _project(client, admin_headers)
    frame = _frame(media_root, pid, 1)
    page = browser(admin_headers)
    assert page.get(frame).status_code == 200

    assert page.post("/api/v1/auth/logout").status_code == 204  # no token needed

    assert page.get(frame).status_code == 401


def test_frames_are_not_for_shared_caches(client, admin_headers, media_root, browser):
    pid = _project(client, admin_headers)

    r = browser(admin_headers).get(_frame(media_root, pid, 1))

    assert "private" in r.headers["cache-control"]
    assert "cookie" in r.headers["vary"].lower()
