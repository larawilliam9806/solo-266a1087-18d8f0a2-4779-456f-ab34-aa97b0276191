"""FastAPI 试查服务入口。

环境变量：
  CONFIG_PROJECTED_DIR  kubelet 风格投影目录（含 ..data 符号链接），默认 /projection
  CONFIG_POLL_INTERVAL  轮询 ..data 的间隔秒数，默认 0.2
  CONFIG_VALIDATE_DELAY 模拟校验耗时秒数（演示暂停/竞态用），默认 0
  CONFIG_ARCHIVE_FILE   试查留档文件路径，默认 /data/lookup-archives.jsonl；
                        设为空字符串可关闭留档（带 archive=true 的请求将报错）
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query

from .archive import ArchiveError
from .store import ConfigStore

PROJECTED_DIR = os.environ.get("CONFIG_PROJECTED_DIR", "/projection")
POLL_INTERVAL = float(os.environ.get("CONFIG_POLL_INTERVAL", "0.2"))
VALIDATE_DELAY = float(os.environ.get("CONFIG_VALIDATE_DELAY", "0"))
ARCHIVE_FILE = os.environ.get("CONFIG_ARCHIVE_FILE", "/data/lookup-archives.jsonl") or None

store = ConfigStore(
    projected_dir=PROJECTED_DIR,
    poll_interval=POLL_INTERVAL,
    validate_delay=VALIDATE_DELAY,
    archive_path=ARCHIVE_FILE,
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
def lookup(
    path: str,
    archive: bool = Query(
        False,
        description="为本次试查留档；写盘成功后返回 archive_id，失败则本次请求报错",
    ),
):
    """按请求路径查当前后端与生效版本，例如 /config/lookup?path=/orders/123。

    ``archive=true`` 时先算出原结果，再把“结果 + 当时实际加载的两张表快照”
    写盘；只有写盘成功才在响应里附带 ``archive_id``，可用它复查。
    """
    try:
        result = store.lookup_archived(path, archive=archive)
    except ArchiveError as exc:
        raise HTTPException(
            status_code=500,
            detail={"error": "lookup archive unavailable", "reason": str(exc)},
        )
    if not result.get("available"):
        raise HTTPException(status_code=503, detail=result)
    return result


@app.get("/config/archives", tags=["probe"])
def list_archives(
    limit: int = Query(20, ge=1, le=100, description="最多返回多少条最近的编号"),
):
    """留档列表（仅元数据）：编号、时间、原请求路径、当时版本/生效目录。"""
    return {"archives": store.archive_summaries(limit), "archive": store.archive_info()}


@app.get("/config/archives/{archive_id}", tags=["probe"])
def review_archive(
    archive_id: int,
    path: list[str] = Query(
        ...,
        description="要复查的路径，可重复传：?path=/users/1&path=/billing/2",
        min_length=1,
    ),
):
    """按编号复查：返回原试查结果，并逐路径给出“当时配置”与“当前配置”的匹配。

    当前结果按同一份生效快照批量计算；当前无生效配置时 current.available=false，
    仍会返回当时配置的匹配与原始结果。
    """
    if not path:
        raise HTTPException(status_code=422, detail="at least one path is required")
    review = store.review_archive(archive_id, path)
    if review is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "archive id not found", "archive_id": archive_id},
        )
    return review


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
