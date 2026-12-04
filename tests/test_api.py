"""FastAPI 接口层自测。"""

from __future__ import annotations

import os
import shutil
import time

import pytest

# app.main 在 import 时读取环境变量，必须先于 import 设置
_PROJ = os.path.join(os.path.dirname(__file__), "..", ".tmp-api-projection")
os.environ["CONFIG_PROJECTED_DIR"] = os.path.abspath(_PROJ)
os.environ["CONFIG_POLL_INTERVAL"] = "0.05"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app, store  # noqa: E402
from tools.projection import init_projection, publish  # noqa: E402

CONFIGS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "configs"))


@pytest.fixture(scope="module", autouse=True)
def projection():
    proj = os.path.abspath(_PROJ)
    if os.path.exists(proj):
        shutil.rmtree(proj)
    init_projection(proj, os.path.join(CONFIGS, "v1"))
    yield proj
    shutil.rmtree(proj, ignore_errors=True)


def _wait_version(client, version, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = client.get("/config/status").json()
        if current.get("active_version") == version:
            return True
        time.sleep(0.05)
    raise AssertionError(f"active version never became {version}")


def test_health_and_initial_lookup(projection):
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        _wait_version(client, "v1")

        resp = client.get("/config/lookup", params={"path": "/orders/7"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["version"] == "v1"
        assert body["backend_id"] == "order-svc"
        assert body["backend_address"] == "http://10.0.0.12:8080"

        status = client.get("/config/status").json()
        assert status["in_sync"] is True
        assert status["paused"] is False


def test_reload_and_failure_flow_via_api(projection):
    with TestClient(app) as client:
        publish(projection, os.path.join(CONFIGS, "v2"))
        _wait_version(client, "v2")
        body = client.get("/config/lookup", params={"path": "/billing/x"}).json()
        assert body["version"] == "v2"
        assert body["backend_id"] == "billing-svc"

        publish(projection, os.path.join(CONFIGS, "v2-bad"), name="api-v2-bad")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            failures = client.get("/config/failures").json()["failures"]
            if failures:
                break
            time.sleep(0.05)
        failures = client.get("/config/failures").json()["failures"]
        assert failures and failures[-1]["generation"] == "api-v2-bad"
        assert client.get("/config/status").json()["active_version"] == "v2"
        # 出错期间查询仍然正常，返回的是当前生效版本
        assert client.get("/config/lookup", params={"path": "/users/1"}).json()["version"] == "v2"


def test_pause_resume_flow_via_api(projection):
    with TestClient(app) as client:
        client.post("/admin/pause")
        assert client.get("/config/status").json()["paused"] is True
        gen_v3 = publish(projection, os.path.join(CONFIGS, "v3"))
        time.sleep(0.4)  # 远超一个轮询周期
        assert client.get("/config/status").json()["active_version"] == "v2"

        resumed = client.post("/admin/resume").json()
        assert resumed["reload"]["generation"] == gen_v3
        _wait_version(client, "v3")
        body = client.get("/config/lookup", params={"path": "/pay/checkout"}).json()
        assert body["version"] == "v3"
        assert body["backend_address"] == "https://pay.internal.example.com"

        events = client.get("/config/events").json()["events"]
        assert {e["kind"] for e in events} >= {"pause", "resume"}
        # 服务停止后清理后台线程，避免影响其他模块
        store.stop()
