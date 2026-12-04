#!/bin/sh
# 容器入口：先发布首版投影（模拟 Pod 启动时 kubelet 写入 ConfigMap 卷），再启动服务。
set -eu

: "${CONFIG_PROJECTED_DIR:=/projection}"
INITIAL_SOURCE="${INITIAL_CONFIG_SOURCE:-./configs/v1}"

echo "[entrypoint] publishing initial projection from ${INITIAL_SOURCE} into ${CONFIG_PROJECTED_DIR}"
python -m tools.projection init "${CONFIG_PROJECTED_DIR}" "${INITIAL_SOURCE}"

echo "[entrypoint] starting probe service"
exec uvicorn app.main:app --host 0.0.0.0 --port 8000
