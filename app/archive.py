"""试查留档存储：只保留最近写入成功的 100 条，重启后仍可凭编号复查。

设计要点：
  * 每条形如 ``{id, at, path, result, config}``，其中 ``config`` 是**当时实际加载**
    的路由表和后端表快照，而不是只记 version —— 同版号重新发布时仍能按旧表匹配；
  * 每次成功写入都把“最近 100 条”整文件原子重写（临时文件 + fsync + rename），
    因此只保留最近**写入成功**的 100 条，写失败不会留下半份或空编号；
  * 留档文件与投影目录完全独立，清理旧投影目录、容器带同名数据卷重启后，
    编号和快照都还在；
  * 写盘只占用留档自身的锁，不持有 ConfigStore 的锁，普通试查和自动换版不受影响。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from typing import Optional

MAX_ARCHIVES = 100


class ArchiveError(Exception):
    """留档不可用或写入失败；调用方应让当次请求报错。"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _fsync_directory(directory: str) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        # 某些文件系统不支持目录 fsync；rename 本身已经原子
        pass
    finally:
        os.close(fd)


def _valid_record(raw: object) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    archive_id = raw.get("id")
    if not isinstance(archive_id, int) or archive_id <= 0:
        return None
    if not isinstance(raw.get("path"), str) or not isinstance(raw.get("result"), dict):
        return None
    config = raw.get("config")
    if config is not None and not isinstance(config, dict):
        return None
    return {
        "id": archive_id,
        "at": raw.get("at") if isinstance(raw.get("at"), str) else "",
        "path": raw["path"],
        "result": raw["result"],
        "config": config,
    }


class LookupArchive:
    """文件型留档。``path`` 为 JSONL 文件，父目录不存在时首次写入创建。"""

    def __init__(self, path: str, max_records: int = MAX_ARCHIVES):
        self.path = path
        self.max_records = max_records
        self._lock = threading.Lock()
        self._records: list[dict] = []
        self._next_id = 1
        self._load_warning: Optional[str] = None
        self._load()

    # ---------- 启动加载 ----------

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                lines = fh.readlines()
        except FileNotFoundError:
            return
        except OSError as exc:
            # 路径暂时不可读不阻止服务启动；真正写留档时会明确报错
            self._load_warning = f"cannot read archive file: {exc}"
            return

        records: list[dict] = []
        ignored = 0
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                ignored += 1
                continue
            record = _valid_record(parsed)
            if record is None:
                ignored += 1
                continue
            records.append(record)
        if ignored:
            self._load_warning = f"ignored {ignored} malformed archive line(s)"
        self._records = records[-self.max_records:]
        if self._records:
            self._next_id = max(r["id"] for r in self._records) + 1

    # ---------- 写入 ----------

    def add(self, path: str, result: dict, config: Optional[dict]) -> dict:
        """追加一条留档；成功落盘后才返回并有编号，失败抛 ArchiveError。"""
        with self._lock:
            record = {
                "id": self._next_id,
                "at": _utc_now_iso(),
                "path": path,
                "result": result,
                "config": config,
            }
            records = (self._records + [record])[-self.max_records :]
            try:
                self._save(records)
            except Exception as exc:
                raise ArchiveError(f"cannot write lookup archive {self.path!r}: {exc}") from exc
            self._records = records
            self._next_id = record["id"] + 1
            return {"id": record["id"], "at": record["at"]}

    def _save(self, records: list[dict]) -> None:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".lookup-archives-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for record in records:
                    fh.write(
                        json.dumps(record, ensure_ascii=False, separators=(",", ":"))
                    )
                    fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, self.path)
            _fsync_directory(directory)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    # ---------- 读取 ----------

    def get(self, archive_id: int) -> Optional[dict]:
        with self._lock:
            for record in reversed(self._records):
                if record["id"] == archive_id:
                    # 返回副本，避免调用方修改内存里的留档
                    return json.loads(json.dumps(record, ensure_ascii=False))
        return None

    def summaries(self, limit: int = 20) -> list[dict]:
        """只返回列表展示所需的元数据，不含完整两张表。"""
        with self._lock:
            records = self._records[-limit:] if limit > 0 else []
            out = []
            for record in reversed(records):
                config = record.get("config")
                result = record.get("result") or {}
                out.append(
                    {
                        "id": record["id"],
                        "at": record["at"],
                        "path": record["path"],
                        "version": config.get("version") if config else None,
                        "generation": config.get("generation") if config else None,
                        "matched": result.get("matched"),
                        "backend_id": result.get("backend_id"),
                    }
                )
            return out

    def info(self) -> dict:
        with self._lock:
            return {
                "enabled": True,
                "file": self.path,
                "count": len(self._records),
                "retained_limit": self.max_records,
                "next_id": self._next_id,
                "load_warning": self._load_warning,
            }
