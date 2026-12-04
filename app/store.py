"""配置仓库：轮询 ..data 链接、校验候选、原子切换生效版本。

关键行为（对应需求）：
  * 轮询 ``..data`` 符号链接目标（模拟 kubelet 原子切换 ConfigMap 投影），
    目标变化才触发 reload，每次都从同一投影读两张表；
  * reload 先校验（模拟校验耗时），用 generation 做 stale fence：
    校验期间投影又换版，旧候选即使通过校验也不会生效；
  * 校验失败沿用原配置，错误版本与原因留档可查；
  * pause 期间不发起任何校验，resume 后只对当前目标补一次校验。
"""

from __future__ import annotations

import dataclasses
import os
import threading
from datetime import datetime, timezone
from typing import Optional

from .models import (
    DATA_LINK,
    Candidate,
    ConfigError,
    load_candidate,
    match_route,
)

MAX_FAILURES = 20
MAX_EVENTS = 50


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _target_of(link_path: str) -> Optional[str]:
    """返回 ..data 链接目标（相对名），链接不存在时返回 None。"""
    try:
        return os.readlink(link_path)
    except FileNotFoundError:
        return None
    except OSError:
        return None


@dataclasses.dataclass
class FailureRecord:
    generation: str
    version: Optional[str]
    errors: list[str]
    at: str
    applied: bool  # False = 已拒绝，沿用原配置


@dataclasses.dataclass
class ReloadEvent:
    at: str
    kind: str  # applied | rejected | skipped-stale | no-active-config
    generation: Optional[str]
    version: Optional[str] = None
    detail: str = ""


class ConfigStore:
    def __init__(
        self,
        projected_dir: str,
        poll_interval: float = 0.2,
        validate_delay: float = 0.0,
    ):
        self.projected_dir = projected_dir
        self.poll_interval = poll_interval
        self.validate_delay = validate_delay

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._active: Optional[Candidate] = None
        self._current_generation: Optional[str] = None
        self._paused = False
        self._failures: list[FailureRecord] = []
        self._events: list[ReloadEvent] = []
        self._reload_generation = 0  # 每次尝试 reload 自增，用作 stale fence
        self._inflight_generation: Optional[str] = None  # 正在校验中的投影，避免重复校验
        self._last_error: Optional[str] = None
        self._last_scan_at = _utc_now_iso()
        self._paused_event_generation: Optional[str] = None

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="config-watcher", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.scan_once()
            except Exception as exc:  # 守护线程不能因意外异常退出
                with self._lock:
                    self._last_error = f"watcher loop error: {exc!r}"
            self._stop.wait(self.poll_interval)

    # ---------- 核心扫描/重载 ----------

    def scan_once(self) -> Optional[dict]:
        """一次扫描：链接换版且未暂停时尝试 reload；返回尝试结果，否则 None。

        状态判定在锁内完成，实际校验（含模拟耗时）在锁外执行，
        保证校验窗口内查询接口不被阻塞。
        """
        with self._lock:
            self._last_scan_at = _utc_now_iso()
            link_path = os.path.join(self.projected_dir, DATA_LINK)
            target = _target_of(link_path)
            if target is None:
                self._last_error = f"{DATA_LINK} symlink missing under {self.projected_dir}"
                return None
            generation = os.path.basename(target)
            if generation == self._current_generation:
                return None
            if self._paused:
                # 暂停期间不发起校验；版本变化留待 resume 时补处理（每个待处理版本只记一次）
                if generation != self._paused_event_generation:
                    self._paused_event_generation = generation
                    self._record_event(
                        ReloadEvent(
                            at=_utc_now_iso(),
                            kind="paused",
                            generation=generation,
                            detail="validation paused; change pending until resume",
                        )
                    )
                return None
        # 锁外校验，不阻塞查询
        return self._attempt_reload(generation)

    def _attempt_reload(self, generation: str) -> dict:
        with self._lock:
            if self._inflight_generation is not None:
                # 已有校验在进行：跳过本次，watcher 下一轮会重新评估当前 ..data
                return {
                    "applied": False,
                    "generation": generation,
                    "in_flight": self._inflight_generation,
                }
            self._inflight_generation = generation
            self._reload_generation += 1
            attempt_id = self._reload_generation

        try:
            # 模拟校验耗时：不持锁，期间其他线程仍可正常查询
            if self.validate_delay > 0:
                self._stop.wait(self.validate_delay)

            target_dir = os.path.join(self.projected_dir, generation)
            now = _utc_now_iso()
            try:
                candidate = load_candidate(target_dir, generation, now)
            except ConfigError as exc:
                with self._lock:
                    self._failures.append(
                        FailureRecord(
                            generation=generation,
                            version=exc.version,
                            errors=exc.errors,
                            at=now,
                            applied=False,
                        )
                    )
                    self._failures = self._failures[-MAX_FAILURES:]
                    self._last_error = "; ".join(exc.errors)
                    self._record_event(
                        ReloadEvent(
                            at=now,
                            kind="rejected",
                            generation=generation,
                            version=exc.version,
                            detail="validation failed; keeping previous config",
                        )
                    )
                return {"applied": False, "generation": generation, "errors": exc.errors}

            # stale fence：校验期间投影已再次切换，旧候选即使通过也不得生效
            with self._lock:
                link_now = _target_of(os.path.join(self.projected_dir, DATA_LINK))
                current_target = os.path.basename(link_now) if link_now else None
                if attempt_id != self._reload_generation or current_target != generation:
                    self._record_event(
                        ReloadEvent(
                            at=_utc_now_iso(),
                            kind="skipped-stale",
                            generation=generation,
                            version=candidate.version,
                            detail=(
                                "newer projection observed while validating; "
                                "stale candidate is not applied"
                            ),
                        )
                    )
                    return {
                        "applied": False,
                        "generation": generation,
                        "stale": True,
                        "errors": ["candidate superseded by a newer projection"],
                    }

                self._active = candidate
                self._current_generation = generation
                self._last_error = None
                self._record_event(
                    ReloadEvent(
                        at=now,
                        kind="applied",
                        generation=generation,
                        version=candidate.version,
                        detail="config applied",
                    )
                )
            return {"applied": True, "generation": generation, "version": candidate.version}
        finally:
            with self._lock:
                self._inflight_generation = None

    # ---------- 暂停 / 恢复 / 手动触发 ----------

    def pause(self) -> dict:
        with self._lock:
            self._paused = True
            self._paused_event_generation = self._current_generation
            self._record_event(
                ReloadEvent(
                    at=_utc_now_iso(),
                    kind="pause",
                    generation=self._current_generation,
                    detail="validation paused by operator",
                )
            )
        return self.pause_state()

    def resume(self) -> dict:
        with self._lock:
            self._paused = False
            self._paused_event_generation = None
            self._record_event(
                ReloadEvent(
                    at=_utc_now_iso(),
                    kind="resume",
                    generation=self._current_generation,
                    detail="validation resumed; validating current projection once",
                )
            )
        # 恢复后立刻对当前目标补一次校验（不持锁调用）
        result = self.scan_once()
        return {"pause": self.pause_state(), "reload": result}

    def reload_now(self) -> dict:
        """强制对当前 ..data 目标再做一次 reload（同样受 stale 规则保护）。"""
        link_path = os.path.join(self.projected_dir, DATA_LINK)
        target = _target_of(link_path)
        if target is None:
            return {"applied": False, "errors": [f"{DATA_LINK} symlink missing"]}
        generation = os.path.basename(target)
        return self._attempt_reload(generation)

    # ---------- 查询 ----------

    def lookup(self, path: str) -> dict:
        """按请求路径查当前生效版本的后端。校验在后台进行，查询永远看到一致快照。"""
        with self._lock:
            active = self._active
            if active is None:
                return {
                    "available": False,
                    "reason": self._last_error or "no active configuration yet",
                }
            route = match_route(active.routes, path)
            if route is None:
                return {
                    "available": True,
                    "matched": False,
                    "path": path,
                    "version": active.version,
                    "generation": active.generation,
                }
            backend = active.backends[route.backend]
            return {
                "available": True,
                "matched": True,
                "path": path,
                "prefix": route.prefix,
                "backend_id": backend.id,
                "backend_address": backend.address,
                "version": active.version,
                "generation": active.generation,
            }

    def pause_state(self) -> dict:
        with self._lock:
            return {
                "paused": self._paused,
                "poll_interval_seconds": self.poll_interval,
                "validate_delay_seconds": self.validate_delay,
            }

    def status(self) -> dict:
        with self._lock:
            link_path = os.path.join(self.projected_dir, DATA_LINK)
            target = _target_of(link_path)
            active = self._active
            return {
                "projected_dir": self.projected_dir,
                "data_link_target": target,
                "current_generation": self._current_generation,
                "in_sync": (
                    target is not None
                    and os.path.basename(target) == self._current_generation
                ),
                "paused": self._paused,
                "active_version": active.version if active else None,
                "active_generation": active.generation if active else None,
                "loaded_at": active.loaded_at if active else None,
                "backend_count": len(active.backends) if active else 0,
                "route_count": len(active.routes) if active else 0,
                "last_scan_at": self._last_scan_at,
                "last_error": self._last_error,
                "reload_generation": self._reload_generation,
            }

    def active_config(self) -> Optional[dict]:
        with self._lock:
            active = self._active
            if active is None:
                return None
            return {
                "version": active.version,
                "generation": active.generation,
                "loaded_at": active.loaded_at,
                "backends": [dataclasses.asdict(b) for b in active.backends.values()],
                "routes": [dataclasses.asdict(r) for r in active.routes],
            }

    def failures(self) -> list[dict]:
        with self._lock:
            return [dataclasses.asdict(f) for f in self._failures]

    def events(self) -> list[dict]:
        with self._lock:
            return [dataclasses.asdict(e) for e in self._events]

    # ---------- 内部 ----------

    def _record_event(self, event: ReloadEvent) -> None:
        self._events.append(event)
        self._events = self._events[-MAX_EVENTS:]
