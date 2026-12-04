"""试查留档自测：持久化、100 条上限、失败报错、重启/清理后复查、同版号换版。"""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

from app.archive import ArchiveError, LookupArchive
from app.models import DATA_LINK
from app.store import ConfigStore
from tools.projection import init_projection, publish

CONFIGS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "configs"))


def _src(name: str) -> str:
    return os.path.join(CONFIGS, name)


@pytest.fixture()
def projection(tmp_path):
    proj = str(tmp_path / "projection")
    init_projection(proj, _src("v1"))
    return proj


def _store(projection, archive_path, **kwargs):
    store = ConfigStore(projection, poll_interval=0.05, archive_path=archive_path, **kwargs)
    store.scan_once()
    return store


def _write_config(root, version, address, prefix="/billing"):
    os.makedirs(root)
    with open(os.path.join(root, "backends.json"), "w", encoding="utf-8") as fh:
        json.dump(
            {"version": version, "backends": [{"id": "svc", "address": address}]},
            fh,
        )
    with open(os.path.join(root, "routes.json"), "w", encoding="utf-8") as fh:
        json.dump(
            {"version": version, "routes": [{"prefix": prefix, "backend": "svc"}]},
            fh,
        )
    return root


# ---------- 留档写入与编号 ----------


def test_archive_id_only_returned_after_successful_write(projection, tmp_path):
    archive_file = str(tmp_path / "archives.jsonl")
    store = _store(projection, archive_file)

    plain = store.lookup_archived("/orders/1")
    assert "archive_id" not in plain

    archived = store.lookup_archived("/orders/1", archive=True)
    assert archived["archive_id"] == 1
    assert archived["archived_at"]
    assert {k: archived[k] for k in plain} == plain  # 原结果原样返回
    assert os.path.exists(archive_file)
    record = json.loads(open(archive_file, encoding="utf-8").readline())
    assert record["id"] == 1 and record["path"] == "/orders/1"
    assert record["config"]["version"] == "v1"

    assert store.lookup_archived("/orders/1", archive=True)["archive_id"] == 2
    assert store.archive_info()["count"] == 2


def test_lookup_with_archive_reports_error_when_write_fails(projection, tmp_path, monkeypatch):
    archive_file = str(tmp_path / "archives.jsonl")
    store = _store(projection, archive_file)
    assert store.lookup_archived("/users/1", archive=True)["archive_id"] == 1

    def boom(records):
        raise OSError("disk full")

    monkeypatch.setattr(store._archive, "_save", boom)
    with pytest.raises(ArchiveError, match="disk full"):
        store.lookup_archived("/users/1", archive=True)

    # 失败不占用编号、不污染已有留档
    monkeypatch.undo()
    assert store.lookup_archived("/users/1", archive=True)["archive_id"] == 2
    assert store.review_archive(1, ["/users/1"])["original"]["backend_id"] == "user-svc"


def test_archive_disabled_means_explicit_error(projection, tmp_path):
    store = _store(projection, None)
    assert store.lookup_archived("/users/1")["backend_id"] == "user-svc"
    with pytest.raises(ArchiveError, match="not configured"):
        store.lookup_archived("/users/1", archive=True)
    assert store.archive_info() == {"enabled": False}


def test_retention_keeps_only_latest_100_successful_writes(projection, tmp_path):
    archive_file = str(tmp_path / "archives.jsonl")
    archive = LookupArchive(archive_file)
    for i in range(103):
        archive.add(f"/orders/{i}", {"matched": True, "path": f"/orders/{i}"}, None)

    info = archive.info()
    assert info["count"] == 100
    assert info["retained_limit"] == 100
    assert archive.get(3) is None  # 最早的 3 条被淘汰
    assert archive.get(4)["path"] == "/orders/3"
    assert archive.get(103)["path"] == "/orders/102"

    # 重新加载后编号延续，不会复用已淘汰/已存在的编号
    reloaded = LookupArchive(archive_file)
    assert reloaded.info()["next_id"] == 104
    assert reloaded.get(4) is not None and reloaded.get(3) is None
    assert reloaded.add("/orders/new", {"matched": True}, None)["id"] == 104


def test_archive_file_corruption_is_ignored_without_losing_other_records(tmp_path):
    archive_file = str(tmp_path / "archives.jsonl")
    archive = LookupArchive(archive_file)
    archive.add("/a", {"matched": True}, None)
    archive.add("/b", {"matched": True}, None)
    with open(archive_file, "a", encoding="utf-8") as fh:
        fh.write("{not-json\n")

    reloaded = LookupArchive(archive_file)
    assert reloaded.info()["count"] == 2
    assert "malformed" in reloaded.info()["load_warning"]


# ---------- 复查语义 ----------


def test_review_returns_original_and_uses_each_actual_loaded_table(projection, tmp_path):
    archive_file = str(tmp_path / "archives.jsonl")
    store = _store(projection, archive_file)
    archived_id = store.lookup_archived("/billing/x", archive=True)["archive_id"]

    # 同版号 v2 换版：route 表/后端表地址都变了，但 version 仍写 "v2"
    change = _write_config(str(tmp_path / "same-version"), "v2", "http://10.9.9.9:8080")
    publish(projection, change, name="v2-republished")
    assert store.scan_once()["applied"] is True
    assert store.status()["active_version"] == "v2"

    review = store.review_archive(archived_id, ["/billing/x", "/users/9"])
    assert review["original"]["path"] == "/billing/x"
    assert review["original"]["version"] == "v1"
    assert review["archived_config"]["version"] == "v1"
    assert review["current_config"]["version"] == "v2"
    archived_hit = review["paths"][0]["archived"]
    current_hit = review["paths"][0]["current"]
    assert archived_hit["backend_address"] == "http://10.0.0.11:8080"  # v1 当时的表（落 /）
    assert archived_hit["prefix"] == "/"
    assert current_hit["backend_address"] == "http://10.9.9.9:8080"  # 新版同号的实际表
    # 新版没有 /users 路由，而当时 v1 有
    assert review["paths"][1]["archived"]["backend_id"] == "user-svc"
    assert review["paths"][1]["current"]["matched"] is False


def test_review_batch_current_results_share_one_active_snapshot(projection, tmp_path, monkeypatch):
    archive_file = str(tmp_path / "archives.jsonl")
    store = _store(projection, archive_file)
    archived_id = store.lookup_archived("/billing/x", archive=True)["archive_id"]

    import app.store as store_module

    original = store_module.match_snapshot

    def slow_match(config, path):
        time.sleep(0.002)
        return original(config, path)

    monkeypatch.setattr(store_module, "match_snapshot", slow_match)

    def switch():
        time.sleep(0.01)
        publish(projection, _src("v2"))
        store.scan_once()

    thread = threading.Thread(target=switch)
    thread.start()
    review = store.review_archive(archived_id, [f"/p{i}" for i in range(120)])
    thread.join()

    current = [item["current"] for item in review["paths"]]
    assert all(
        (hit["generation"], hit["version"]) == (current[0]["generation"], current[0]["version"])
        for hit in current
    ), "一批路径的当前结果必须来自同一份生效配置"


def test_review_survives_prune_and_restart(projection, tmp_path):
    archive_file = str(tmp_path / "archives.jsonl")
    store = _store(projection, archive_file)
    archived_id = store.lookup_archived("/orders/42", archive=True)["archive_id"]

    # 清理旧投影目录（含当时生效的 v1 目录），并重启（新进程/新 store 实例）
    publish(projection, _src("v2"), name="v2-after", prune=True)
    assert os.path.exists(os.path.join(projection, DATA_LINK))
    for entry in os.listdir(projection):
        full = os.path.join(projection, entry)
        if entry.startswith("..") and entry != DATA_LINK:
            raise AssertionError(f"old projection {entry} should have been pruned: {full}")
    store.stop()

    fresh = ConfigStore(projection, poll_interval=0.05, archive_path=archive_file)
    fresh.scan_once()  # 重启后先加载当前 v2
    review = fresh.review_archive(archived_id, ["/orders/42"])
    assert review["original"]["path"] == "/orders/42"
    assert review["original"]["backend_id"] == "order-svc"
    assert review["original"]["version"] == "v1"
    assert review["paths"][0]["archived"] == review["original"]
    assert review["paths"][0]["current"]["version"] == "v2"
    # 继续写入的编号在重启后递增
    assert fresh.lookup_archived("/users/1", archive=True)["archive_id"] == archived_id + 1


def test_review_without_active_config_still_returns_archive(projection, tmp_path):
    archive_file = str(tmp_path / "archives.jsonl")
    store = _store(projection, archive_file)
    archived_id = store.lookup_archived("/orders/42", archive=True)["archive_id"]

    fresh = ConfigStore(
        str(tmp_path / "empty-projection"),
        poll_interval=0.05,
        archive_path=archive_file,
    )
    review = fresh.review_archive(archived_id, ["/orders/42", "/users/1"])
    assert review["original"]["backend_id"] == "order-svc"
    assert review["current_config"] is None
    assert review["paths"][0]["archived"]["backend_id"] == "order-svc"
    assert review["paths"][0]["current"]["available"] is False
    assert fresh.review_archive(9999, ["/x"]) is None


def test_archive_write_does_not_block_lookup_or_reload(projection, tmp_path, monkeypatch):
    archive_file = str(tmp_path / "archives.jsonl")
    store = _store(projection, archive_file)

    started = threading.Event()
    release = threading.Event()
    original_save = store._archive._save

    def slow_save(records):
        started.set()
        release.wait(2.0)
        original_save(records)

    monkeypatch.setattr(store._archive, "_save", slow_save)
    writer = threading.Thread(target=store.lookup_archived, args=("/orders/1", True))
    writer.start()
    assert started.wait(1.0)

    t0 = time.monotonic()
    assert store.lookup_archived("/users/1")["backend_id"] == "user-svc"
    publish(projection, _src("v2"))
    assert store.scan_once()["applied"] is True  # 写盘期间换版照常
    elapsed = time.monotonic() - t0
    assert elapsed < 0.3, f"lookup/reload blocked by archive write for {elapsed:.2f}s"

    release.set()
    writer.join()
    assert store.archive_info()["count"] == 1
