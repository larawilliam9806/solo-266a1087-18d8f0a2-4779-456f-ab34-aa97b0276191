"""kubelet 风格投影卷切换工具。

模拟 kubelet 更新 ConfigMap 卷时的原子操作：
  1. 新建带时间戳的版本目录 ``..YYYY_MM_DD_HH_MM_SS.微秒/``（或显式 --name）；
  2. 写入 routes.json / backends.json（0777 目录、0644 文件）；
  3. symlink 到临时名再 os.rename 原子替换 ``..data``；
  4. 默认保留旧版本目录（与演示“旧候选”场景配合），--prune 才清理。

用法：
  python -m tools.projection init   /projection /path/to/v1
  python -m tools.projection publish /projection /path/to/v2
  python -m tools.projection publish /projection /path/to/v2-bad --name v2-bad
  python -m tools.projection publish /projection /path/to/v3 --prune
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from datetime import datetime

from app.models import BACKENDS_FILE, DATA_LINK, ROUTES_FILE


def _timestamp_name() -> str:
    return ".." + datetime.now().strftime("%Y_%m_%d_%H_%M_%S.%f")


def _check_source(source: str) -> None:
    # 只检查两张表存在；JSON/语义校验是应用侧的职责（kubelet 也会原样投影坏数据）
    missing = [
        name
        for name in (ROUTES_FILE, BACKENDS_FILE)
        if not os.path.isfile(os.path.join(source, name))
    ]
    if missing:
        raise SystemExit(f"source dir {source!r} missing files: {', '.join(missing)}")


def _write_version_dir(source: str, projection: str, name: str) -> str:
    target = os.path.join(projection, name)
    os.makedirs(target, mode=0o777, exist_ok=False)
    for filename in (ROUTES_FILE, BACKENDS_FILE):
        with open(os.path.join(source, filename), "r", encoding="utf-8") as src:
            payload = src.read()
        fd, tmp_path = tempfile.mkstemp(dir=target)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as dst:
                dst.write(payload)
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, os.path.join(target, filename))
        except BaseException:
            os.unlink(tmp_path)
            raise
    return target


def _swap_data_link(projection: str, name: str) -> None:
    """symlink 到临时名再 rename，模拟 kubelet 的原子 ..data 切换。"""
    link_path = os.path.join(projection, DATA_LINK)
    tmp_link = os.path.join(projection, f".tmp-data-{os.getpid()}")
    if os.path.lexists(tmp_link):
        os.unlink(tmp_link)
    os.symlink(name, tmp_link)  # 相对目标，容器内同样有效
    os.rename(tmp_link, link_path)


def _prune_old(projection: str, keep: str) -> list[str]:
    removed: list[str] = []
    for entry in os.listdir(projection):
        full = os.path.join(projection, entry)
        if entry.startswith("..") and entry != DATA_LINK and entry != keep and os.path.isdir(full):
            for name in os.listdir(full):
                os.unlink(os.path.join(full, name))
            os.rmdir(full)
            removed.append(entry)
    return removed


def init_projection(projection: str, source: str) -> str:
    if os.path.exists(projection) and os.listdir(projection):
        raise SystemExit(f"projection dir {projection!r} exists and is not empty")
    os.makedirs(projection, mode=0o777, exist_ok=True)
    name = _timestamp_name()
    _check_source(source)
    _write_version_dir(source, projection, name)
    _swap_data_link(projection, name)
    print(f"initialized projection at {projection} -> {name}")
    return name


def publish(
    projection: str,
    source: str,
    name: str | None = None,
    prune: bool = False,
) -> str:
    if not os.path.isdir(projection):
        raise SystemExit(f"projection dir {projection!r} not found; run 'init' first")
    _check_source(source)
    name = name or _timestamp_name()
    if os.path.exists(os.path.join(projection, name)):
        raise SystemExit(f"version dir {name!r} already exists under {projection}")
    _write_version_dir(source, projection, name)
    _swap_data_link(projection, name)
    print(f"published {name}; {DATA_LINK} now points to {name}")
    if prune:
        removed = _prune_old(projection, keep=name)
        if removed:
            print(f"pruned old version dirs: {', '.join(removed)}")
    return name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="kubelet 风格 ConfigMap 投影切换工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="初始化投影目录并发布首版")
    p_init.add_argument("projection")
    p_init.add_argument("source")

    p_pub = sub.add_parser("publish", help="发布新版本（原子切换 ..data）")
    p_pub.add_argument("projection")
    p_pub.add_argument("source")
    p_pub.add_argument("--name", help="版本目录名，默认 kubelet 风格时间戳")
    p_pub.add_argument("--prune", action="store_true", help="切换后删除旧版本目录")

    args = parser.parse_args(argv)
    if args.command == "init":
        init_projection(args.projection, args.source)
    else:
        publish(args.projection, args.source, args.name, args.prune)
    return 0


if __name__ == "__main__":
    sys.exit(main())
