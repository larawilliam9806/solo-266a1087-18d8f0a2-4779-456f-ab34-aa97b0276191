"""FastAPI 试查服务入口。

环境变量：
  CONFIG_PROJECTED_DIR  kubelet 风格投影目录（含 ..data 符号链接），默认 /projection
  CONFIG_POLL_INTERVAL  轮询 ..data 的间隔秒数，默认 0.2
  CONFIG_VALIDATE_DELAY 模拟校验耗时秒数（演示暂停/竞态用），默认 0
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from .store import ConfigStore

PROJECTED_DIR = os.environ.get("CONFIG_PROJECTED_DIR", "/projection")
POLL_INTERVAL = float(os.environ.get("CONFIG_POLL_INTERVAL", "0.2"))
VALIDATE_DELAY = float(os.environ.get("CONFIG_VALIDATE_DELAY", "0"))

store = ConfigStore(
    projected_dir=PROJECTED_DIR,
    poll_interval=POLL_INTERVAL,
    validate_delay=VALIDATE_DELAY,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    store.start()
    try:
        yield
    finally:
        store.stop()


app = FastAPI(
    title="ConfigMap Projection Probe",
    version="1.0.0",
    description=(
        "模拟 kubelet 切换 ConfigMap 投影卷的 ..data 符号链接，"
        "应用发现换版后自动校验并重载路由表/后端表。"
    ),
    lifespan=lifespan,
)


@app.get("/healthz", tags=["probe"])
def healthz():
    return {"status": "ok"}


@app.get("/config/status", tags=["probe"])
def config_status():
    return store.status()


@app.get("/config/active", tags=["probe"])
def active_config():
    config = store.active_config()
    if config is None:
        raise HTTPException(
            status_code=503,
            detail={"error": "no active configuration", "last_error": store.status()["last_error"]},
        )
    return config


@app.get("/config/backends", tags=["probe"])
def list_backends():
    config = store.active_config()
    if config is None:
        raise HTTPException(status_code=503, detail="no active configuration")
    return {"version": config["version"], "generation": config["generation"], "backends": config["backends"]}


@app.get("/config/routes", tags=["probe"])
def list_routes():
    config = store.active_config()
    if config is None:
        raise HTTPException(status_code=503, detail="no active configuration")
    return {"version": config["version"], "generation": config["generation"], "routes": config["routes"]}


@app.get("/config/lookup", tags=["probe"])
def lookup(path: str):
    """按请求路径查当前后端与生效版本，例如 /config/lookup?path=/orders/123。"""
    result = store.lookup(path)
    if not result.get("available"):
        raise HTTPException(status_code=503, detail=result)
    return result


@app.get("/config/failures", tags=["probe"])
def list_failures():
    """出错版本与原因留档（最近 20 条）。"""
    return {"failures": store.failures()}


@app.get("/config/events", tags=["probe"])
def list_events():
    """reload/暂停/恢复/拒绝/stale 事件流（最近 50 条）。"""
    return {"events": store.events()}


@app.post("/admin/pause", tags=["admin"])
def pause_validation():
    """暂停一次校验周期：暂停期间不再发起任何 reload。"""
    return store.pause()


@app.post("/admin/resume", tags=["admin"])
def resume_validation():
    """恢复并立即对当前 ..data 目标补一次校验。"""
    return store.resume()


@app.post("/admin/reload", tags=["admin"])
def force_reload():
    """强制对当前投影再做一次 reload（失败同样沿用旧配置并留档）。"""
    return store.reload_now()
