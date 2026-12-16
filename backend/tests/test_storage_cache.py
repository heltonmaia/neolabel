"""storage remembers the text of the JSON files it has read.

Every list endpoint walks a whole project directory, and opening each small
file is what that costs: a project of 735 frames is 735 opens per request, and
several requests per page. The second walk should cost a `stat` per file.

What must never happen is a stale answer. Records are read, changed and
written back, so serving an old copy would silently undo someone's work. The
rule tested here: a remembered file is only used while its inode, size, mtime
and ctime are all unchanged, and it is only remembered in the first place once
it has been left alone for a while — so that a rewrite landing in the same
timestamp tick as the read cannot hide behind identical metadata.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from app.core import storage


def _item(iid: int, pid: int = 1, **extra) -> dict:
    return {
        "id": iid,
        "project_id": pid,
        "payload": {"image_url": f"/files/projects/{pid}/frames/clip/f_{iid:06d}.jpg"},
        "status": "pending",
        "assigned_to": None,
        **extra,
    }


def _item_file(data_dir: Path, iid: int, pid: int = 1) -> Path:
    return data_dir / "projects" / str(pid) / "items" / f"{iid}.json"


def _remembered(data_dir: Path) -> list[str]:
    """Names of the files under this test's DATA_DIR that storage holds in
    memory. (The cache is per process, so other tests' files are in it too.)"""
    return sorted(Path(k).name for k in storage._JSON_CACHE if k.startswith(f"{data_dir}{os.sep}"))


@pytest.fixture
def settled(monkeypatch):
    """Let a minute pass, as far as storage can tell: every file on disk has
    then been quiet for long enough to be remembered."""
    monkeypatch.setattr(storage, "_now_ns", lambda: time.time_ns() + 60 * 10**9)


@pytest.fixture
def reads(monkeypatch) -> list[Path]:
    """Every file actually opened and read, in order."""
    seen: list[Path] = []
    real = Path.read_text

    def counting(self, *args, **kwargs):
        seen.append(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting)
    return seen


def test_listing_a_project_twice_reads_each_file_once(settled, reads):
    for iid in range(1, 21):
        storage.save_item(_item(iid))

    first = storage.list_items(1)
    assert len(reads) == 20
    again = storage.list_items(1)

    assert len(reads) == 20
    assert again == first


def test_annotations_and_single_items_are_remembered_too(settled, reads):
    storage.save_item(_item(1))
    storage.save_annotation(1, {"item_id": 1, "annotator_id": 7, "value": {"keypoints": []}})
    storage.list_annotations_for_project(1)
    storage.load_item(1, 1)
    del reads[:]

    assert storage.list_annotations_for_project(1)[0]["annotator_id"] == 7
    assert storage.find_any_annotation_for_item(1, 1)["annotator_id"] == 7
    assert storage.load_item(1, 1)["id"] == 1
    assert reads == []


def test_a_file_written_a_moment_ago_is_not_trusted_yet(reads):
    storage.save_item(_item(1))
    storage.load_item(1, 1)
    storage.load_item(1, 1)

    assert len(reads) == 2


def test_a_save_through_storage_is_seen_at_once(settled):
    storage.save_item(_item(1))
    assert storage.load_item(1, 1)["status"] == "pending"

    storage.save_item(_item(1, status="done"))

    assert storage.load_item(1, 1)["status"] == "done"
    assert [i["status"] for i in storage.list_items(1)] == ["done"]


def test_an_edit_behind_storages_back_is_seen(settled, _isolated_data_dir):
    """Same path, same inode, same size, same mtime — only the ctime gives
    the rewrite away, and that is the one field a writer cannot set."""
    storage.save_item(_item(1, status="pending"))
    path = _item_file(_isolated_data_dir, 1)
    assert storage.load_item(1, 1)["status"] == "pending"
    before = path.stat()

    edited = path.read_text(encoding="utf-8").replace('"pending"', '"skipped"')
    with path.open("r+", encoding="utf-8") as f:
        f.write(edited)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )

    assert storage.load_item(1, 1)["status"] == "skipped"


def test_a_file_replaced_by_another_process_is_seen(settled, _isolated_data_dir):
    storage.save_item(_item(1))
    path = _item_file(_isolated_data_dir, 1)
    storage.load_item(1, 1)

    tmp = path.with_suffix(".json.other.tmp")
    tmp.write_text(json.dumps(_item(1, status="reviewed")), encoding="utf-8")
    os.replace(tmp, path)

    assert storage.load_item(1, 1)["status"] == "reviewed"


def test_a_file_removed_by_another_process_is_gone(settled, _isolated_data_dir):
    storage.save_item(_item(1))
    storage.save_item(_item(2))
    storage.list_items(1)

    _item_file(_isolated_data_dir, 1).unlink()

    assert storage.load_item(1, 1) is None
    assert [i["id"] for i in storage.list_items(1)] == [2]


def test_what_a_caller_does_to_a_record_stays_with_that_caller(settled):
    storage.save_item(_item(1))
    first = storage.load_item(1, 1)
    first["status"] = "done"
    first["payload"]["image_url"] = "changed"

    second = storage.load_item(1, 1)

    assert second["status"] == "pending"
    assert second["payload"]["image_url"].endswith("f_000001.jpg")


def test_deleting_through_storage_leaves_nothing_remembered(settled, _isolated_data_dir):
    data_dir = _isolated_data_dir
    storage.save_project({"id": 1, "name": "p", "created_at": "2026-01-01"})
    storage.save_project({"id": 2, "name": "q", "created_at": "2026-01-02"})
    for iid in (1, 2, 3):
        storage.save_item(_item(iid))
        storage.save_annotation(1, {"item_id": iid, "annotator_id": 7, "value": {}})
    storage.save_item(_item(4, pid=2))
    storage.list_projects()
    for pid in (1, 2):
        storage.list_items(pid)
        storage.list_annotations_for_project(pid)
    everything = ["1.json", "1__7.json", "2.json", "2__7.json", "3.json", "3__7.json", "4.json"]
    assert _remembered(data_dir) == sorted([*everything, "project.json", "project.json"])

    storage.delete_item(1, 1)  # the item and its annotation
    assert "1.json" not in _remembered(data_dir)
    assert "1__7.json" not in _remembered(data_dir)
    storage.delete_annotations_for_item(1, 2)
    assert "2__7.json" not in _remembered(data_dir)
    assert "2.json" in _remembered(data_dir)
    storage.delete_project(1)  # project.json, items 2 and 3, annotation 3

    assert _remembered(data_dir) == ["4.json", "project.json"]


def test_the_memory_it_may_hold_is_bounded(settled, monkeypatch):
    monkeypatch.setattr(storage, "_CACHE_MAX_FILES", 5)
    for iid in range(1, 13):
        storage.save_item(_item(iid))

    assert len(storage.list_items(1)) == 12

    assert len(storage._JSON_CACHE) <= 5
    assert [i["id"] for i in storage.list_items(1)] == list(range(1, 13))
