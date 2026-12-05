"""证据去重迁移：默认只读；执行时先备份、只复制改路径、原文件保留。"""

from __future__ import annotations

import hashlib
import os
import sqlite3

import pytest

from scam.db import connect, init_schema
from scam.event_store import EventStore
from scam.evidence_migration import apply, plan, render_text


def _seed(tmp_path):
    storage = tmp_path / "storage"
    evidence = storage / "evidence"
    same = b"\xff\xd8same-picture"
    other = b"\xff\xd8other-picture"
    files = {
        "events/cam1/e1.jpg": same,
        "events/cam1/e2.jpg": same,
        "aaaa/bbbb/0001-x.jpg": same,
        "aaaa/bbbb/0002-y.jpg": other,
        "aaaa/baseline/0003-z-tok.jpg": b"\xff\xd8baseline",
    }
    for rel, content in files.items():
        path = evidence / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    with EventStore(storage / "events-v3.db") as store:
        for index, rel in enumerate(("events/cam1/e1.jpg",
                                     "events/cam1/e2.jpg")):
            store.record_evidence(
                "frame:%d" % index, "cam1", "frame", "evidence/" + rel,
                hashlib.sha256(same).hexdigest(), len(same), t_start=1.0)
    conn = connect(str(storage / "scam.db"))
    init_schema(conn)
    conn.execute(
        "INSERT INTO evidence_assets (asset_id, owner_type, owner_id, camera,"
        " kind, path, mime, size_bytes, sha256, created_at, updated_at)"
        " VALUES ('a1','tracked_object','o1','cam1','clean_best_frame',"
        " 'aaaa/bbbb/0001-x.jpg','image/jpeg',?,?,1,1)",
        (len(same), hashlib.sha256(same).hexdigest()))
    conn.commit()
    conn.close()
    return storage, files


def _snapshot(storage):
    found = {}
    for root, _dirs, names in os.walk(storage):
        for name in names:
            if name.endswith(("-wal", "-shm")):
                continue        # SQLite 只读打开 WAL 库时的共享内存文件
            full = os.path.join(root, name)
            with open(full, "rb") as handle:
                found[os.path.relpath(full, storage)] = handle.read()
    return found


def test_plan_is_read_only(tmp_path):
    storage, _files = _seed(tmp_path)
    before = _snapshot(storage)
    planned = plan(str(storage))
    assert _snapshot(storage) == before
    assert planned["scan"]["count"] == 4
    assert planned["scan"]["unique"] == 2
    assert planned["scan"]["skipped_baseline"] == 1
    assert planned["event_db_rows"] == 2
    assert planned["legacy_db_rows"] == 1
    assert planned["unreferenced_files"] == 1
    assert "未修改任何文件" in render_text(planned)


def test_apply_backs_up_copies_and_repoints_keeping_originals(tmp_path):
    storage, files = _seed(tmp_path)
    result = apply(plan(str(storage)), now=0)
    assert result["failures"] == []
    assert len(result["backups"]) == 2
    assert all(os.path.isfile(path) for path in result["backups"])
    assert result["blobs_written"] == 2
    for rel in files:
        assert (storage / "evidence" / rel).is_file(), "原文件必须保留"
    with EventStore(storage / "events-v3.db") as store:
        paths = {row[0] for row in store.conn.execute(
            "SELECT path FROM evidence")}
    sha = hashlib.sha256(b"\xff\xd8same-picture").hexdigest()
    assert paths == {"evidence/blobs/%s/%s.jpg" % (sha[:2], sha)}
    conn = sqlite3.connect(str(storage / "scam.db"))
    try:
        legacy = conn.execute("SELECT path FROM evidence_assets").fetchone()[0]
    finally:
        conn.close()
    assert legacy == "blobs/%s/%s.jpg" % (sha[:2], sha)
    # 备份是迁移前的状态
    conn = sqlite3.connect([p for p in result["backups"]
                            if "scam.db" in p][0])
    try:
        assert conn.execute("SELECT path FROM evidence_assets").fetchone()[
            0] == "aaaa/bbbb/0001-x.jpg"
    finally:
        conn.close()


def test_apply_refuses_to_overwrite_existing_backup(tmp_path):
    storage, _files = _seed(tmp_path)
    planned = plan(str(storage))
    apply(planned, now=0)
    with pytest.raises(RuntimeError):
        apply(planned, now=0)


def test_delete_originals_only_when_unreferenced(tmp_path):
    storage, files = _seed(tmp_path)
    # 另加一条仍指向旧路径、且不在扫描映射里的引用不会影响；这里验证
    # 迁移后原文件只在哈希区存在同内容时才删，基线画面永不动。
    result = apply(plan(str(storage)), delete_originals=True, now=0)
    assert result["originals_deleted"] == 4
    assert (storage / "evidence" / "aaaa/baseline/0003-z-tok.jpg").is_file()
    blobs = list((storage / "evidence" / "blobs").rglob("*.jpg"))
    assert len(blobs) == 2


def test_script_refuses_delete_without_apply(tmp_path):
    import subprocess
    import sys
    script = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "scripts", "migrate_evidence_blobs.py")
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run([sys.executable, script, "--storage",
                           str(tmp_path), "--delete-originals"],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env)
    assert proc.returncode != 0
