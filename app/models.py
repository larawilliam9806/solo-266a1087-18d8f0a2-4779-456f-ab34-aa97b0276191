"""领域模型与配置校验。

投影目录模拟 kubelet 为 ConfigMap 卷生成的结构：

    /projection/
    ├── ..data -> ..2026_12_04_10_30_00.123456   (相对符号链接，原子 rename 切换)
    ├── ..2026_12_04_10_30_00.123456/
    │   ├── routes.json
    │   └── backends.json
    └── ..2026_.../  (旧版本目录)

每次 reload 都通过同一个 ``..data`` 链接读取两张表，保证看到的是同一次投影。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

ROUTES_FILE = "routes.json"
BACKENDS_FILE = "backends.json"
DATA_LINK = "..data"


class ConfigError(Exception):
    """配置校验失败，errors 收集全部错误（而不是只报第一个）。"""

    def __init__(self, errors: list[str], version: str | None = None):
        self.errors = list(errors)
        self.version = version
        super().__init__("; ".join(self.errors))


@dataclass(frozen=True)
class Backend:
    id: str
    address: str


@dataclass(frozen=True)
class Route:
    prefix: str
    backend: str


@dataclass(frozen=True)
class Candidate:
    """一次通过校验、等待生效的候选配置。"""

    version: str
    generation: str
    backends: dict[str, Backend]
    routes: list[Route]
    loaded_at: str = ""


def _validate_http_url(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return "empty address"
    parsed = urlsplit(raw.strip())
    if parsed.scheme not in ("http", "https"):
        return f"address {raw!r}: scheme must be http or https"
    if not parsed.netloc:
        return f"address {raw!r}: missing host"
    return None


def _normalize_prefix(prefix: str) -> str:
    return prefix.rstrip("/") or "/"


def load_candidate(target_dir: str, generation: str, now_iso: str) -> Candidate:
    """从一次投影的版本目录读取并校验两张表，失败抛 ConfigError。

    校验规则：
      * 两个文件均为合法 JSON 且顶层是对象；
      * 都带非空 version 字符串，且两边一致（同一次投影）；
      * backends 非空，id 唯一，address 必须是 http(s) URL；
      * routes 非空，prefix 以 / 开头且唯一，引用的 backend 必须存在。
    """
    errors: list[str] = []

    def _load(name: str):
        path = os.path.join(target_dir, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            errors.append(f"{name}: file not found in projection {generation!r}")
        except json.JSONDecodeError as exc:
            errors.append(
                f"{name}: invalid JSON at line {exc.lineno} col {exc.colno}: {exc.msg}"
            )
        except OSError as exc:  # pragma: no cover - 磁盘类异常兜底
            errors.append(f"{name}: cannot read: {exc}")
        return None

    raw_backends = _load(BACKENDS_FILE)
    raw_routes = _load(ROUTES_FILE)
    if errors:
        raise ConfigError(errors)

    versions: list[str] = []
    for label, doc in ((BACKENDS_FILE, raw_backends), (ROUTES_FILE, raw_routes)):
        if not isinstance(doc, dict):
            errors.append(f"{label}: top level must be a JSON object")
            continue
        version = doc.get("version")
        if not isinstance(version, str) or not version.strip():
            errors.append(f"{label}: missing non-empty string field 'version'")
        else:
            versions.append(version.strip())
    if errors:
        raise ConfigError(errors)
    if versions[0] != versions[1]:
        raise ConfigError(
            [
                "version mismatch across the same projection: "
                f"backends.json={versions[0]!r} vs routes.json={versions[1]!r}"
            ]
        )
    version = versions[0]

    backends: dict[str, Backend] = {}
    backend_list = raw_backends.get("backends")
    if not isinstance(backend_list, list) or not backend_list:
        errors.append("backends.json: 'backends' must be a non-empty list")
    else:
        for index, item in enumerate(backend_list):
            if not isinstance(item, dict):
                errors.append(f"backends[{index}]: must be an object")
                continue
            backend_id = item.get("id")
            if not isinstance(backend_id, str) or not backend_id.strip():
                errors.append(f"backends[{index}]: missing non-empty 'id'")
                continue
            backend_id = backend_id.strip()
            if backend_id in backends:
                errors.append(f"backends[{index}]: duplicate backend id {backend_id!r}")
                continue
            url_error = _validate_http_url(item.get("address"))
            if url_error:
                errors.append(f"backends[{index}] {backend_id!r}: {url_error}")
                continue
            backends[backend_id] = Backend(
                id=backend_id, address=item["address"].strip()
            )

    routes: list[Route] = []
    route_list = raw_routes.get("routes")
    if not isinstance(route_list, list) or not route_list:
        errors.append("routes.json: 'routes' must be a non-empty list")
    else:
        seen_prefixes: set[str] = set()
        for index, item in enumerate(route_list):
            if not isinstance(item, dict):
                errors.append(f"routes[{index}]: must be an object")
                continue
            prefix = item.get("prefix")
            if not isinstance(prefix, str) or not prefix.startswith("/"):
                errors.append(f"routes[{index}]: 'prefix' must be a string starting with '/'")
                continue
            prefix = _normalize_prefix(prefix)
            if prefix in seen_prefixes:
                errors.append(f"routes[{index}]: duplicate prefix {prefix!r}")
                continue
            ref = item.get("backend")
            if not isinstance(ref, str) or not ref.strip():
                errors.append(f"routes[{index}] {prefix!r}: missing 'backend' reference")
                continue
            ref = ref.strip()
            if ref not in backends:
                errors.append(
                    f"routes[{index}] {prefix!r}: references unknown backend {ref!r}"
                )
                continue
            seen_prefixes.add(prefix)
            routes.append(Route(prefix=prefix, backend=ref))

    if errors:
        raise ConfigError(errors, version=version)

    return Candidate(
        version=version,
        generation=generation,
        backends=backends,
        routes=routes,
        loaded_at=now_iso,
    )


def match_route(routes: list[Route], path: str) -> Route | None:
    """最长前缀匹配，前缀边界按 '/' 切分，避免 /user 误匹配 /users。"""
    best: Route | None = None
    best_len = -1
    for route in routes:
        prefix = route.prefix
        boundary = prefix.rstrip("/") + "/"
        if path == prefix or path.startswith(boundary):
            if len(prefix) > best_len:
                best = route
                best_len = len(prefix)
    return best
