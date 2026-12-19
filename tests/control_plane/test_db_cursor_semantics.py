"""运营审计游标语义：升序/降序、过滤先于 limit、空页游标。"""

from control_plane.app.core.config import settings
from control_plane.app.storage import db, operations
import pytest
from pathlib import Path



@pytest.fixture(autouse=True)
def fresh_db():
    for path in (settings.db_file, Path(f"{settings.db_file}-wal"), Path(f"{settings.db_file}-shm")):
        path.unlink(missing_ok=True)
    db.initialize()


def _seed(n: int) -> list[int]:
    db.initialize()
    ids = []
    for i in range(n):
        ids.append(operations.record("test.op", "ok", mac=f"00:11:22:33:44:{i:02x}")["id"])
    return ids


def test_asc_cursor_and_limit():
    ids = _seed(5)
    page1 = operations.read(limit=2)
    assert [e["id"] for e in page1["entries"]] == ids[:2]
    assert page1["next_cursor"] == ids[1]
    page2 = operations.read(since=page1["next_cursor"], limit=2)
    assert [e["id"] for e in page2["entries"]] == ids[2:4]
    page3 = operations.read(since=page2["next_cursor"], limit=2)
    assert [e["id"] for e in page3["entries"]] == ids[4:]
    assert page3["next_cursor"] == ids[4]
    empty = operations.read(since=page3["next_cursor"], limit=2)
    assert empty["entries"] == [] and empty["next_cursor"] == ids[4]


def test_desc_returns_latest_page_newest_first():
    ids = _seed(5)
    page = operations.read(limit=2, desc=True)
    assert [e["id"] for e in page["entries"]] == list(reversed(ids[-2:]))
    assert page["next_cursor"] == ids[-1]


def test_desc_before_cursor_pages_older_records():
    ids = _seed(5)
    page1 = operations.read(limit=2, desc=True)
    page2 = operations.read(limit=2, desc=True, before=page1["entries"][-1]["id"])
    assert [e["id"] for e in page2["entries"]] == [ids[2], ids[1]]
    page3 = operations.read(limit=2, desc=True, before=page2["entries"][-1]["id"])
    assert [e["id"] for e in page3["entries"]] == [ids[0]]
    assert operations.read(limit=2, desc=True, before=page3["entries"][-1]["id"])["entries"] == []


def test_mac_filter_applies_before_limit():
    db.initialize()
    operations.record("test.op", "ok", mac="00:11:22:33:44:55")
    operations.record("test.op", "ok", mac="00:11:22:33:44:66")
    operations.record("test.op", "ok", mac="00:11:22:33:44:55")
    page = operations.read(limit=1, mac="00:11:22:33:44:55")
    assert len(page["entries"]) == 1 and page["entries"][0]["mac"] == "00:11:22:33:44:55"


def test_empty_page_keeps_since():
    db.initialize()
    assert operations.read(since=42) == {"next_cursor": 42, "entries": []}
