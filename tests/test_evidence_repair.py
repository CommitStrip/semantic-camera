"""旧库证据缺图修复：只认内容哈希、默认预览、幂等、不可修的只报告。"""

from __future__ import annotations

import hashlib
import os
import sqlite3

from scam.evidence_repair import (apply, backup_database, plan, render_text,
                                  REPAIRABLE_REASONS)


def _sha(content):
    return hashlib.sha256(content).hexdigest()


def _legacy_db(path, rows, assets=(), evidence_root=None):
    """建一个只含"旧库路径列 + 证据资产"的最小库。"""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            "CREATE TABLE tracked_objects (object_id TEXT PRIMARY KEY,"
            " camera TEXT, t_start REAL, t_last REAL, best_frame_path TEXT);"
            "CREATE TABLE event_facts (event_id TEXT PRIMARY KEY,"
            " camera TEXT, object_id TEXT, t_start REAL, t_last REAL,"
            " evidence_state TEXT, best_frame_path TEXT);"
            "CREATE TABLE semantic_events (semantic_event_id TEXT PRIMARY KEY,"
            " camera TEXT, object_id TEXT, t_start REAL, t_last REAL,"
            " evidence_state TEXT, best_frame_path TEXT);"
            "CREATE TABLE evidence_assets (asset_id TEXT PRIMARY KEY,"
            " owner_type TEXT, owner_id TEXT, camera TEXT, kind TEXT,"
            " path TEXT, state TEXT, mime TEXT, t_start REAL, t_end REAL,"
            " score REAL, size_bytes INTEGER, sha256 TEXT, created_at REAL,"
            " updated_at REAL, metadata TEXT);")
        for event_id, object_id, frame_path in rows:
            conn.execute(
                "INSERT INTO event_facts VALUES (?,?,?,?,?,?,?)",
                (event_id, "cam1", object_id, 1.0, 2.0, "image_only",
                 frame_path))
        for index, (owner_id, rel, sha) in enumerate(assets):
            conn.execute(
                "INSERT INTO evidence_assets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"
                "?,?,?,?)",
                ("a%d" % index, "tracked_object", owner_id, "cam1",
                 "clean_best_frame", rel, "available", "image/jpeg",
                 1.0, 2.0, 1.0, 10, sha, 1.0, 1.0, None))
        conn.commit()
    finally:
        conn.close()


def _put_blob(evidence_root, content):
    sha = _sha(content)
    rel = "blobs/%s/%s.jpg" % (sha[:2], sha)
    full = os.path.join(str(evidence_root), *rel.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb") as handle:
        handle.write(content)
    return sha, rel


def _fixture(tmp_path):
    evidence_root = tmp_path / "evidence"
    evidence_root.mkdir()
    content = b"jpeg-bytes-1"
    sha, rel = _put_blob(evidence_root, content)
    db = tmp_path / "scam.db"
    _legacy_db(db, [
        # 指不到文件，但对象有同内容的哈希文件 → 可修复
        ("ev-1", "obj-1", "old/prefix/ev-1.jpg"),
        # 指向已经正确的哈希路径 → 不需要修
        ("ev-2", "obj-2", rel),
        # 对象没有任何资产 → 不可修复
        ("ev-3", "obj-missing", "old/prefix/ev-3.jpg"),
    ], assets=[("obj-1", rel, sha),          # 资产路径已迁移，事件行留在旧位置
               ("obj-2", rel, sha)],
        evidence_root=evidence_root)
    return db, evidence_root


def test_plan_previews_without_writing(tmp_path):
    db, evidence_root = _fixture(tmp_path)
    before = os.path.getmtime(db)
    content_before = db.read_bytes()
    planned = plan(db, evidence_root)
    assert planned["scanned"] >= 3
    assert planned["missing"] == 2
    assert planned["repairable"] == 1
    assert planned["unrepairable"] == 1
    assert db.read_bytes() == content_before, "预览不得改库"
    assert os.path.getmtime(db) == before
    repairable = [i for i in planned["items"] if i["action"] == "repoint"]
    assert len(repairable) == 1
    assert repairable[0]["reason"] in REPAIRABLE_REASONS
    assert repairable[0]["target"].startswith("blobs/")
    # 没有生成备份文件
    assert not [p for p in os.listdir(str(tmp_path))
                if ".bak-repair-" in p]


def test_unrepairable_row_is_reported_not_deleted(tmp_path):
    db, evidence_root = _fixture(tmp_path)
    planned = plan(db, evidence_root)
    unfixable = [i for i in planned["items"] if i["action"] == "report_only"]
    assert [i["key"] for i in unfixable] == ["ev-3"]
    assert unfixable[0]["reason"] == "no_asset"
    apply(planned, backup=False)
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT best_frame_path FROM event_facts WHERE event_id='ev-3'"
        ).fetchone()
    finally:
        conn.close()
    assert row[0] == "old/prefix/ev-3.jpg", "不可修复的行必须原样保留"


def test_apply_backs_up_then_repoints(tmp_path):
    db, evidence_root = _fixture(tmp_path)
    planned = plan(db, evidence_root)
    result = apply(planned, stamp="20260101-000000")
    assert result["backup"] == "%s.bak-repair-20260101-000000" % (db,)
    assert os.path.isfile(result["backup"])
    assert result["repaired"] == 1
    assert result["failures"] == []
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT best_frame_path FROM event_facts WHERE event_id='ev-1'"
        ).fetchone()
        # 备份里仍是旧值：证明备份发生在修改之前
        backup = sqlite3.connect(result["backup"])
        try:
            old = backup.execute(
                "SELECT best_frame_path FROM event_facts WHERE event_id='ev-1'"
            ).fetchone()
        finally:
            backup.close()
    finally:
        conn.close()
    assert os.path.isfile(os.path.join(str(evidence_root),
                                       *row[0].split("/")))
    assert old[0] == "old/prefix/ev-1.jpg"


def test_apply_is_idempotent(tmp_path):
    db, evidence_root = _fixture(tmp_path)
    first = apply(plan(db, evidence_root), stamp="20260101-000001")
    assert first["repaired"] == 1
    second = plan(db, evidence_root)
    assert second["repairable"] == 0, "修完再跑可修复数应为 0"
    second_result = apply(second, stamp="20260101-000002")
    assert second_result["repaired"] == 0
    assert second_result["remaining"] == second["missing"] == 1


def test_content_mismatch_is_not_repaired(tmp_path):
    """文件名是哈希但内容对不上（半截/被改）：不得当成可修复。"""
    evidence_root = tmp_path / "evidence"
    evidence_root.mkdir()
    sha = _sha(b"declared-content")
    rel = "blobs/%s/%s.jpg" % (sha[:2], sha)
    full = os.path.join(str(evidence_root), *rel.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    full_path = os.path.join(str(evidence_root), *rel.split("/"))
    with open(full_path, "wb") as handle:
        handle.write(b"tampered")          # 与文件名不符
    db = tmp_path / "scam.db"
    _legacy_db(db, [("ev-1", "obj-1", "old/ev-1.jpg")],
               assets=[("obj-1", rel, sha)], evidence_root=evidence_root)
    planned = plan(db, evidence_root)
    assert planned["repairable"] == 0
    assert planned["unrepairable"] == 1
    assert planned["items"][0]["reason"] == "sha_mismatch"


def test_path_escaping_root_is_never_touched(tmp_path):
    evidence_root = tmp_path / "evidence"
    evidence_root.mkdir()
    db = tmp_path / "scam.db"
    _legacy_db(db, [("ev-1", "obj-1", "../../etc/passwd")],
               assets=[], evidence_root=evidence_root)
    planned = plan(db, evidence_root)
    assert planned["items"][0]["reason"] == "path_escapes_root"
    assert planned["items"][0]["target"] is None
    assert apply(planned, backup=False)["repaired"] == 0


def test_stale_asset_path_is_repointed(tmp_path):
    """资产表自己登记了旧路径，但哈希区里有同内容 → 也属于路径过期。"""
    evidence_root = tmp_path / "evidence"
    evidence_root.mkdir()
    sha, rel = _put_blob(evidence_root, b"asset-bytes")
    db = tmp_path / "scam.db"
    _legacy_db(db, [("ev-1", "obj-1", "old/ev-1.jpg")],
               assets=[("obj-1", "old/ev-1.jpg", sha)],
               evidence_root=evidence_root)
    planned = plan(db, evidence_root)
    repoint = [i for i in planned["items"] if i["action"] == "repoint"]
    tables = {i["table"] for i in repoint}
    assert "evidence_assets" in tables
    result = apply(planned, backup=False)
    assert result["repaired"] == 2, "事件行与资产行都要修"
    conn = sqlite3.connect(str(db))
    try:
        asset_path = conn.execute(
            "SELECT path FROM evidence_assets").fetchone()[0]
    finally:
        conn.close()
    assert asset_path == rel


def test_backup_refuses_to_overwrite(tmp_path):
    db, _evidence_root = _fixture(tmp_path)
    first = backup_database(db, stamp="20260101-000000")
    assert os.path.isfile(first)
    try:
        backup_database(db, stamp="20260101-000000")
    except RuntimeError as exc:
        assert "拒绝覆盖" in str(exc)
    else:
        raise AssertionError("已存在的备份不得被覆盖")


def test_apply_aborts_when_backup_fails(tmp_path):
    db, evidence_root = _fixture(tmp_path)
    planned = plan(db, evidence_root)
    # 预先占用备份名 → 备份失败 → 一行都不改
    blocker = "%s.bak-repair-20260101-000003" % (db,)
    with open(blocker, "wb") as handle:
        handle.write(b"occupied")
    result = apply(planned, stamp="20260101-000003")
    assert result["backup"] is None
    assert result["repaired"] == 0
    assert result["failures"] and result["failures"][0].startswith(
        "backup_failed")
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT best_frame_path FROM event_facts WHERE event_id='ev-1'"
        ).fetchone()
    finally:
        conn.close()
    assert row[0] == "old/prefix/ev-1.jpg", "备份失败必须一行都不改"


def test_apply_rechecks_content_before_writing(tmp_path):
    """预览到执行之间文件被换掉：那一行跳过并记失败，不照旧结论改库。"""
    db, evidence_root = _fixture(tmp_path)
    planned = plan(db, evidence_root)
    target = [i["target"] for i in planned["items"] if i["target"]][0]
    full = os.path.join(str(evidence_root), *target.split("/"))
    with open(full, "wb") as handle:
        handle.write(b"replaced-after-preview")
    result = apply(planned, backup=False)
    assert result["repaired"] == 0
    assert any(item.startswith("content_changed:")
               for item in result["failures"])
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT best_frame_path FROM event_facts WHERE event_id='ev-1'"
        ).fetchone()
    finally:
        conn.close()
    assert row[0] == "old/prefix/ev-1.jpg"


def test_render_text_states_it_changes_nothing(tmp_path):
    db, evidence_root = _fixture(tmp_path)
    text = render_text(plan(db, evidence_root))
    assert "未修改任何文件或数据库" in text
    assert "不可修复（仅报告）" in text
    assert "bak-repair" in text


def test_missing_db_reports_instead_of_raising(tmp_path):
    planned = plan(tmp_path / "nope.db", tmp_path / "evidence")
    assert planned["error"] == "db_missing"
    assert planned["repairable"] == 0


def test_unreadable_db_is_reported_not_shown_as_zero(tmp_path, monkeypatch):
    """库打不开 ≠ 没有需要修的行。sqlite3.connect 是惰性的，必须显式探一次；
    否则会报"0 行需修复"这种静默假结论（实测踩过）。
    """
    db, evidence_root = _fixture(tmp_path)
    real_connect = sqlite3.connect

    def denying_connect(target, *args, **kwargs):
        if "mode=ro" in str(target):
            def _boom(*_a, **_k):
                raise sqlite3.OperationalError("unable to open database file")
            class _Conn:
                def execute(self, *_a, **_k):
                    _boom()
                def close(self):
                    pass
                row_factory = None
            return _Conn()
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr("scam.evidence_repair.sqlite3.connect", denying_connect)
    planned = plan(db, evidence_root)
    assert planned["error"] == "db_unreadable"
    assert "无法读取该库" in render_text(planned)
    result = apply(planned)
    assert result["repaired"] == 0
    assert result["backup"] is None
    assert result["failures"] and result["failures"][0].startswith(
        "plan_unavailable:")


def test_cli_preview_and_apply(tmp_path):
    import scripts.repair_evidence_paths as script

    db, evidence_root = _fixture(tmp_path)
    storage = str(tmp_path)
    assert script.main(["--storage", storage, "--json"]) == 0
    # 预览后库里仍是旧路径
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute(
            "SELECT best_frame_path FROM event_facts WHERE event_id='ev-1'"
        ).fetchone()[0] == "old/prefix/ev-1.jpg"
    finally:
        conn.close()
    assert script.main(["--storage", storage, "--apply"]) == 0
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute(
            "SELECT best_frame_path FROM event_facts WHERE event_id='ev-1'"
        ).fetchone()[0].startswith("blobs/")
    finally:
        conn.close()
    backups = [p for p in os.listdir(storage) if ".bak-repair-" in p]
    assert len(backups) == 1
