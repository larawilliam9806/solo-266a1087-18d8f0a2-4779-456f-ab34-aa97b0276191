"""ConfigStore 核心逻辑自测：换版、失败沿用、暂停恢复、stale fence、边界匹配。"""

from __future__ import annotations

import os
import threading
import time

import pytest

from app.models import DATA_LINK
from app.store import ConfigStore
from tools.projection import init_projection, publish

CONFIGS = os.path.join(os.path.dirname(__file__), "..", "configs")


def _src(name: str) -> str:
    return os.path.abspath(os.path.join(CONFIGS, name))


@pytest.fixture()
def projection(tmp_path):
    proj = str(tmp_path / "projection")
    init_projection(proj, _src("v1"))
    return proj


def _wait_until(deadline_seconds, predicate):
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_initial_load_and_longest_prefix_boundary(projection):
    store = ConfigStore(projection, poll_interval=0.05)
    store.scan_once()
    status = store.status()
    assert status["active_version"] == "v1"
    assert status["in_sync"] is True

    result = store.lookup("/users/42")
    assert result["matched"] is True
    assert result["prefix"] == "/users"
    assert result["backend_id"] == "user-svc"
    assert result["version"] == "v1"

    # 边界匹配：/users-x 不能命中 /users，应落到前缀 /
    fallback = store.lookup("/users-x")
    assert fallback["matched"] is True and fallback["prefix"] == "/"

    # 校验时仍按请求路径返回当前后端和生效版本
    assert store.lookup("/orders/9")["backend_id"] == "order-svc"


def test_valid_reload_applies_new_version(projection):
    store = ConfigStore(projection, poll_interval=0.05)
    store.scan_once()
    gen_v2 = publish(projection, _src("v2"))
    outcome = store.scan_once()
    assert outcome == {"applied": True, "generation": gen_v2, "version": "v2"}
    assert store.status()["active_version"] == "v2"
    assert store.lookup("/billing/invoices")["backend_id"] == "billing-svc"
    # ..data 是相对符号链接（容器内外都可解析）
    assert os.readlink(os.path.join(projection, DATA_LINK)) == gen_v2


def test_invalid_config_is_rejected_and_old_config_kept(projection):
    store = ConfigStore(projection, poll_interval=0.05)
    store.scan_once()
    gen_bad = publish(projection, _src("v2-bad"), name="v2-bad")
    outcome = store.scan_once()

    assert outcome["applied"] is False
    joined = " ".join(outcome["errors"])
    assert "billing-svc" in joined and "missing-svc" in joined
    # 沿用原配置
    assert store.status()["active_version"] == "v1"
    assert store.status()["current_generation"] != gen_bad

    failures = store.failures()
    assert len(failures) == 1
    assert failures[0]["generation"] == gen_bad
    assert failures[0]["version"] == "v2-bad"  # 出错版本可查
    assert failures[0]["applied"] is False
    assert any("unknown backend" in e for e in failures[0]["errors"])
    assert store.status()["last_error"]


def test_version_mismatch_across_files_rejected(projection):
    store = ConfigStore(projection, poll_interval=0.05)
    store.scan_once()
    publish(projection, _src("v2-mismatch"), name="v2-mismatch")
    outcome = store.scan_once()
    assert outcome["applied"] is False
    assert any("version mismatch" in e for e in outcome["errors"])
    assert store.status()["active_version"] == "v1"


def test_malformed_json_rejected(projection, tmp_path):
    store = ConfigStore(projection, poll_interval=0.05)
    store.scan_once()

    bad_src = tmp_path / "broken"
    bad_src.mkdir()
    (bad_src / "backends.json").write_text(
        '{"version": "v-broken", "backends": ['
    )
    (bad_src / "routes.json").write_text(
        '{"version": "v-broken", "routes": [{"prefix": "/", "backend": "x"}]}'
    )
    publish(projection, str(bad_src), name="broken")
    outcome = store.scan_once()
    assert outcome["applied"] is False
    assert any("invalid JSON" in e for e in outcome["errors"])
    assert store.status()["active_version"] == "v1"


def test_first_load_failure_leaves_no_active_config(projection):
    # 新建一个只含坏配置的投影
    proj2 = projection + "-fresh"
    init_projection(proj2, _src("v1"))
    store = ConfigStore(proj2, poll_interval=0.05)
    # 直接把 ..data 切到坏版本（v1 不激活）
    publish(proj2, _src("v2-bad"), name="only-bad")
    outcome = store.scan_once()
    assert outcome["applied"] is False
    lookup = store.lookup("/users")
    assert lookup["available"] is False
    assert store.active_config() is None


def test_pause_skips_validation_and_resume_applies_current(projection):
    store = ConfigStore(projection, poll_interval=0.05)
    store.scan_once()

    store.pause()
    gen_v2 = publish(projection, _src("v2"))
    assert store.scan_once() is None  # 暂停期间不发起校验
    assert store.scan_once() is None  # 多个轮询周期也不重复校验/刷事件
    assert store.status()["active_version"] == "v1"
    assert store.status()["in_sync"] is False
    paused_events = [e for e in store.events() if e["kind"] == "paused"]
    assert len(paused_events) == 1 and paused_events[0]["generation"] == gen_v2

    resumed = store.resume()
    assert resumed["reload"]["applied"] is True
    assert store.status()["active_version"] == "v2"
    assert store.status()["current_generation"] == gen_v2
    assert store.status()["in_sync"] is True
    assert {e["kind"] for e in store.events()} >= {"pause", "resume", "paused", "applied"}


def test_paused_bad_proposal_rejected_on_resume(projection):
    store = ConfigStore(projection, poll_interval=0.05)
    store.scan_once()
    store.pause()
    publish(projection, _src("v2-bad"), name="v2-bad-paused")
    assert store.scan_once() is None
    resumed = store.resume()
    assert resumed["reload"]["applied"] is False
    assert store.status()["active_version"] == "v1"
    assert store.failures()


def test_stale_candidate_never_applies_even_if_valid(projection):
    store = ConfigStore(projection, poll_interval=0.05, validate_delay=0.3)
    store.scan_once()  # v1 生效

    gen_v2 = publish(projection, _src("v2"))
    t = threading.Thread(target=store._attempt_reload, args=(gen_v2,))
    t.start()
    time.sleep(0.08)  # 让 v2 的校验先启动
    gen_v3 = publish(projection, _src("v3"))  # 校验期间再次换版
    t.join()

    # v2 校验通过但已过期：不得生效
    assert store.status()["active_version"] == "v1"
    store.scan_once()  # 处理当前目标 v3
    assert store.status()["active_version"] == "v3"
    assert store.status()["current_generation"] == gen_v3

    kinds = [(e["kind"], e.get("version")) for e in store.events()]
    assert ("skipped-stale", "v2") in kinds
    applied_versions = [v for k, v in kinds if k == "applied"]
    assert "v2" not in applied_versions


def test_lookups_are_not_blocked_during_validation(projection):
    store = ConfigStore(projection, poll_interval=0.05, validate_delay=1.0)
    store.scan_once()  # v1 生效
    gen_v2 = publish(projection, _src("v2"))
    t = threading.Thread(target=store._attempt_reload, args=(gen_v2,))
    t.start()
    time.sleep(0.15)  # 进入校验窗口
    started = time.monotonic()
    result = store.lookup("/users/1")  # 必须立即返回，不能等满 1s 校验窗口
    elapsed = time.monotonic() - started
    assert elapsed < 0.3, f"lookup blocked for {elapsed:.2f}s during validation"
    assert result["version"] == "v1"
    t.join()
    assert store.status()["active_version"] == "v2"


def test_watcher_thread_picks_up_changes(projection):
    store = ConfigStore(projection, poll_interval=0.05)
    store.start()
    try:
        assert _wait_until(3.0, lambda: store.status()["active_version"] == "v1")
        publish(projection, _src("v2"))
        assert _wait_until(3.0, lambda: store.status()["active_version"] == "v2")
        publish(projection, _src("v2-bad"), name="v2-bad-async")
        assert _wait_until(3.0, lambda: bool(store.failures()))
        assert store.status()["active_version"] == "v2"  # 坏版本沿用旧配置
    finally:
        store.stop()
