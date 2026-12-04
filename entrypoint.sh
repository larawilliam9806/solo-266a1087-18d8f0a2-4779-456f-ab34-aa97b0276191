#!/bin/sh
# 容器入口：投影目录为空时先发布首版（模拟 Pod 启动时 kubelet 写入 ConfigMap 卷），
# 已有数据卷（含 ..data 与旧版本目录）时原样沿用，重启不会覆盖或清空。
set -eu

: "${CONFIG_PROJECTED_DIR:=/projection}"
: "${CONFIG_ARCHIVE_FILE:=/data/lookup-archives.jsonl}"
INITIAL_SOURCE="${INITIAL_CONFIG_SOURCE:-./configs/v1}"

export CONFIG_PROJECTED_DIR CONFIG_ARCHIVE_FILE

if [ -n "$(ls -A "${CONFIG_PROJECTED_DIR}" 2>/dev/null)" ]; then
  echo "[entrypoint] reusing existing projection in ${CONFIG_PROJECTED_DIR}"
else
  echo "[entrypoint] publishing initial projection from ${INITIAL_SOURCE} into ${CONFIG_PROJECTED_DIR}"
  python -m tools.projection init "${CONFIG_PROJECTED_DIR}" "${INITIAL_SOURCE}"
fi

echo "[entrypoint] lookup archive at ${CONFIG_ARCHIVE_FILE}"
echo "[entrypoint] starting probe service"
exec uvicorn app.main:app --host 0.0.0.0 --port 8000
