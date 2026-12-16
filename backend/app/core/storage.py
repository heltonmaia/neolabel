"""Filesystem-backed storage.

Layout under DATA_DIR:

    users.json                         -> list[UserRecord]
    _counters.json                     -> {users, projects, items, annotations}
    projects/<pid>/project.json        -> ProjectRecord (includes labels)
    projects/<pid>/items/<iid>.json    -> ItemRecord
    projects/<pid>/annotations/
        <iid>__<uid>.json              -> AnnotationRecord

Single-process safety only. Good enough for dev / small deployments.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from app.core.config import settings

_LOCK = threading.Lock()


def _root() -> Path:
    p = Path(settings.DATA_DIR)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _projects_dir() -> Path:
    d = _root() / "projects"
    d.mkdir(exist_ok=True)
    return d


def project_dir(pid: int) -> Path:
    return _projects_dir() / str(pid)


# ---------- read cache ----------
#
# Every list endpoint walks a whole project directory, and opening each small
# file is what that costs. The text of a file is therefore kept in memory and
# reused for as long as a `stat` says the file is the one that was read: same
# inode, size, mtime and ctime. A hit still parses the text again, so every
# caller gets its own objects to change and write back.
#
# A stale hit would silently undo someone's work, so two rules keep it out,
# and neither depends on who wrote the file — this process, a maintenance
# script, or an editor:
#   * ctime is part of the signature. A writer can set mtime; it cannot set
#     ctime.
#   * a file is only remembered once it has been quiet for _CACHE_SETTLE_NS.
#     Timestamps are coarse, so a rewrite right after a read can carry the
#     very same ones; a file that young is simply read again next time.
# The `stat` comes before the read, so a file replaced in between is filed
# under the old signature and misses on the next lookup.
_CACHE_SETTLE_NS = 2_000_000_000
_CACHE_MAX_FILES = 100_000
_JSON_CACHE: dict[str, tuple[tuple[int, int, int, int], str]] = {}


def _now_ns() -> int:
    return time.time_ns()


def _forget(path: Path) -> None:
    _JSON_CACHE.pop(str(path), None)


def _forget_tree(directory: Path) -> None:
    prefix = str(directory) + os.sep
    for key in [k for k in list(_JSON_CACHE) if k.startswith(prefix)]:
        _JSON_CACHE.pop(key, None)


def _read_json(path: Path, default: Any) -> Any:
    key = str(path)
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        _JSON_CACHE.pop(key, None)
        return default
    signature = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    hit = _JSON_CACHE.get(key)
    if hit is not None and hit[0] == signature:
        return json.loads(hit[1])
    text = path.read_text(encoding="utf-8")
    if max(st.st_mtime_ns, st.st_ctime_ns) + _CACHE_SETTLE_NS <= _now_ns():
        if len(_JSON_CACHE) >= _CACHE_MAX_FILES:
            _JSON_CACHE.clear()
        _JSON_CACHE[key] = (signature, text)
    else:
        _JSON_CACHE.pop(key, None)
    return json.loads(text)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Per-call unique suffix so concurrent writes to the same target don't
    # race on the tmp file — each thread renames its own sibling into place.
    tmp = path.with_suffix(f"{path.suffix}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, default=str, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ---------- counters ----------

_COUNTERS_FILE = lambda: _root() / "_counters.json"  # noqa: E731


def next_id(kind: str) -> int:
    with _LOCK:
        data = _read_json(_COUNTERS_FILE(), {})
        data[kind] = int(data.get(kind, 0)) + 1
        _write_json(_COUNTERS_FILE(), data)
        return data[kind]


# ---------- users ----------

_USERS_FILE = lambda: _root() / "users.json"  # noqa: E731


def load_users() -> list[dict]:
    return _read_json(_USERS_FILE(), [])


def save_users(users: list[dict]) -> None:
    _write_json(_USERS_FILE(), users)


# ---------- emergency code ----------

_EMERGENCY_CODE_FILE = lambda: _root() / "emergency_code.json"  # noqa: E731


def load_emergency_code() -> dict | None:
    return _read_json(_EMERGENCY_CODE_FILE(), None)


def save_emergency_code(data: dict) -> None:
    _write_json(_EMERGENCY_CODE_FILE(), data)


def delete_emergency_code() -> None:
    f = _EMERGENCY_CODE_FILE()
    if f.exists():
        f.unlink()
    _forget(f)


# ---------- projects ----------

def load_project(pid: int) -> dict | None:
    f = project_dir(pid) / "project.json"
    return _read_json(f, None)


def save_project(project: dict) -> None:
    pid = project["id"]
    d = project_dir(pid)
    (d / "items").mkdir(parents=True, exist_ok=True)
    (d / "annotations").mkdir(parents=True, exist_ok=True)
    _write_json(d / "project.json", project)


def delete_project(pid: int) -> None:
    import shutil

    d = project_dir(pid)
    if d.exists():
        shutil.rmtree(d)
    _forget_tree(d)


def list_projects() -> list[dict]:
    projects = []
    if not _projects_dir().exists():
        return []
    for d in _projects_dir().iterdir():
        if d.is_dir():
            p = _read_json(d / "project.json", None)
            if p:
                projects.append(p)
    projects.sort(key=lambda p: p.get("created_at", ""), reverse=True)
    return projects


# ---------- items ----------

def _items_dir(pid: int) -> Path:
    d = project_dir(pid) / "items"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_item(item: dict) -> None:
    _write_json(_items_dir(item["project_id"]) / f"{item['id']}.json", item)


def load_item(pid: int, iid: int) -> dict | None:
    return _read_json(_items_dir(pid) / f"{iid}.json", None)


def find_item(iid: int) -> dict | None:
    for d in _projects_dir().iterdir():
        if d.is_dir():
            f = d / "items" / f"{iid}.json"
            if f.exists():
                return _read_json(f, None)
    return None


def frame_path(pid: int, image_url: object) -> Path | None:
    """The file an item's `payload.image_url` names, or None unless it lies
    inside this project's own `frames/` directory.

    `image_url` is untrusted: `POST /items/bulk` stores any payload, and any
    signed-in user can create a project to call it on. This is the only place
    allowed to turn one into a path — a plain `DATA_DIR / url` join follows
    `..`, an absolute path replaces the root outright, and either one let an
    annotator export or delete arbitrary files. Resolving before comparing
    also covers symlinks. The file itself need not exist.
    """
    if not isinstance(image_url, str) or not image_url.startswith("/files/"):
        return None
    try:
        base = (project_dir(pid) / "frames").resolve()
        full = (_root() / image_url[len("/files/"):]).resolve()
    except (OSError, ValueError):  # e.g. an embedded NUL byte
        return None
    if base not in full.parents:
        return None
    return full


def delete_item(pid: int, iid: int) -> bool:
    """Remove item JSON, any per-user annotation files, and the on-disk frame if present."""
    removed = False
    f = _items_dir(pid) / f"{iid}.json"
    item = _read_json(f, None)
    if f.exists():
        f.unlink()
        removed = True
    _forget(f)
    # Wipe associated annotations
    ann_dir = _annotations_dir(pid)
    for a in ann_dir.glob(f"{iid}__*.json"):
        a.unlink()
        _forget(a)
    # Wipe the frame file — only ever one inside this project's frames/.
    if item:
        frame = frame_path(pid, (item.get("payload") or {}).get("image_url"))
        if frame is not None:
            try:
                if frame.is_file():
                    frame.unlink()
            except OSError:
                pass
    return removed


def list_items(pid: int) -> list[dict]:
    d = _items_dir(pid)
    items = [_read_json(f, None) for f in d.glob("*.json")]
    items = [i for i in items if i]
    items.sort(key=lambda i: i["id"])
    return items


# ---------- annotations ----------

def _annotations_dir(pid: int) -> Path:
    d = project_dir(pid) / "annotations"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ann_path(pid: int, iid: int, uid: int) -> Path:
    return _annotations_dir(pid) / f"{iid}__{uid}.json"


def load_annotation(pid: int, iid: int, uid: int) -> dict | None:
    return _read_json(_ann_path(pid, iid, uid), None)


def find_any_annotation_for_item(pid: int, iid: int) -> dict | None:
    """Return any annotation file that exists for this item, regardless of
    which user it's saved under. If multiple files exist (e.g. legacy data
    from before the assignee-canonicalization, or an item that was
    reassigned after being annotated), return the most recently updated.
    """
    d = _annotations_dir(pid)
    if not d.exists():
        return None
    candidates = [_read_json(p, None) for p in d.glob(f"{iid}__*.json")]
    candidates = [c for c in candidates if c]
    if not candidates:
        return None
    candidates.sort(key=lambda a: a.get("updated_at", ""), reverse=True)
    return candidates[0]


def save_annotation(pid: int, annotation: dict) -> None:
    _write_json(_ann_path(pid, annotation["item_id"], annotation["annotator_id"]), annotation)


def delete_annotations_for_item(pid: int, iid: int) -> int:
    d = _annotations_dir(pid)
    count = 0
    for a in d.glob(f"{iid}__*.json"):
        a.unlink()
        _forget(a)
        count += 1
    return count


def list_annotations_for_project(pid: int) -> list[dict]:
    d = _annotations_dir(pid)
    anns = [_read_json(f, None) for f in d.glob("*.json")]
    return [a for a in anns if a]
