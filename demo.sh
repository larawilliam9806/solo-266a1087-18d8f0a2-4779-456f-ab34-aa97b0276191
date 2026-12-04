#!/usr/bin/env bash
# 端到端演示（可运行的 API 示例）。
#
# 容器内运行：  docker compose exec config-probe ./demo.sh
# 本机运行：    PROJ_DIR=./.projection ./demo.sh   （先跑 entrypoint 等价的 init 发布 v1）
#
# 覆盖场景：
#   0. 重置投影到 v1，健康检查
#   1. v1 生效后按路径查后端与版本
#   2. 可选留档：archive=true 返回编号；按编号复查一批路径（当时/当前两种配置）
#   3. 发布 v2：校验期间查询仍返回旧版本，校验完成后自动换版
#   4. 发布坏版本 v2-bad：校验失败，沿用旧配置，失败版本与原因可查
#   5. 暂停一次校验周期：暂停期间换投影不生效，恢复后只校验当前目标
#   6. stale fence：校验期间连续换两版，旧候选即使通过校验也不生效
#   7. 同版号换版复查：v2 重新发布但内容不同，按编号仍能区分当时/当前实际表
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
CONFIG_ROOT="${CONFIG_ROOT:-/app/configs}"
PYTHON="${PYTHON:-python}"

if [ -d /projection ]; then
  PROJ_DIR=/projection
fi
if [ -z "${PROJ_DIR:-}" ]; then
  echo "ERROR: 找不到投影目录，请在容器内运行或设置 PROJ_DIR" >&2
  exit 1
fi

section() { printf '\n========== %s ==========\n' "$1"; }
wait_for() {  # wait_for <描述> <jq 条件>
  local desc="$1" condition="$2" deadline=$(( $(date +%s) + 10 ))
  until curl -sf "${BASE_URL}/config/status" | jq -e "${condition}" >/dev/null; do
    [ "$(date +%s)" -lt "$deadline" ] || { echo "TIMEOUT waiting for: $desc" >&2; exit 1; }
    sleep 0.3
  done
  echo "ok: $desc"
}
publish() {  # publish <源目录> [版本目录名]
  local src="$1" name="${2:-}"
  if [ -n "$name" ]; then
    "$PYTHON" -m tools.projection publish "${PROJ_DIR}" "${src}" --name "${name}"
  else
    "$PYTHON" -m tools.projection publish "${PROJ_DIR}" "${src}"
  fi
}

section "0. 健康检查与初始状态"
# 默认把投影重置回 v1，保证演示可重复；留档在独立文件/数据卷中，不受影响。
# 想保留当前投影（例如验证重启后复查）可设 DEMO_RESET=0。
if [ "${DEMO_RESET:-1}" = "1" ]; then
  find "${PROJ_DIR}" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
  "$PYTHON" -m tools.projection init "${PROJ_DIR}" "${CONFIG_ROOT}/v1"
fi
curl -sf "${BASE_URL}/healthz" | jq .
wait_for "v1 生效" '.active_version == "v1"'
curl -sf "${BASE_URL}/config/status" | jq '{active_version, current_generation, in_sync, paused}'

section "1. 按请求路径查当前后端与生效版本"
curl -sf "${BASE_URL}/config/lookup?path=/orders/1001" | jq .
curl -sf "${BASE_URL}/config/lookup?path=/users-x" | jq .   # 边界匹配，落到 /

section "2. 可选留档：archive=true 拿到编号，按编号复查一批路径"
archived="$(curl -sf "${BASE_URL}/config/lookup?path=/billing/inv-1&archive=true")"
echo "${archived}" | jq .   # 成功写盘才附带 archive_id
archive_id="$(echo "${archived}" | jq -r '.archive_id')"
echo "留档列表（最近写入成功的记录）："
curl -sf "${BASE_URL}/config/archives?limit=5" | jq '{archive, archives}'
echo "按编号 ${archive_id} 复查：原结果 + 当时/当前配置逐路径匹配（当前仍是 v1）："
curl -sf "${BASE_URL}/config/archives/${archive_id}?path=/orders/1001&path=/users-x" | jq .

section "3. 发布 v2（模拟换 ConfigMap），观察校验窗口与自动重载"
publish "${CONFIG_ROOT}/v2"
echo "切换后立即查询（校验尚未完成，应仍是 v1）："
curl -sf "${BASE_URL}/config/lookup?path=/billing/inv-1" | jq '{version, prefix, backend_id}' || true
wait_for "v2 自动生效" '.active_version == "v2"'
curl -sf "${BASE_URL}/config/lookup?path=/billing/inv-1" | jq .

section "4. 发布坏版本 v2-bad（路由引用不存在的后端）"
publish "${CONFIG_ROOT}/v2-bad" "v2-bad"
deadline=$(( $(date +%s) + 10 ))
until [ "$(curl -sf "${BASE_URL}/config/failures" | jq '.failures | length')" -gt 0 ]; do
  [ "$(date +%s)" -lt "$deadline" ] || { echo "TIMEOUT waiting for failure record" >&2; exit 1; }
  sleep 0.3
done
echo "失败留档（出错版本 + 原因）："
curl -sf "${BASE_URL}/config/failures" | jq '.failures[-1]'
echo "当前生效版本（应沿用 v2）："
curl -sf "${BASE_URL}/config/status" | jq '{active_version, last_error}'

section "5. 暂停一次校验周期后再换投影"
curl -sf -X POST "${BASE_URL}/admin/pause" | jq .
publish "${CONFIG_ROOT}/v3"
echo "暂停期间等待一个校验周期（版本应保持 v2，in_sync=false）："
sleep 1.5
curl -sf "${BASE_URL}/config/status" | jq '{active_version, in_sync, paused}'
echo "恢复并对当前目标补一次校验："
curl -sf -X POST "${BASE_URL}/admin/resume" | jq .
wait_for "v3 在恢复后生效" '.active_version == "v3"'
curl -sf "${BASE_URL}/config/lookup?path=/pay/checkout" | jq .

section "6. stale fence：校验期间连续发布 v4 -> v5，v4 即使合法也不生效"
WORK="$(mktemp -d)"
mkdir -p "${WORK}/v4" "${WORK}/v5"
cat > "${WORK}/v4/backends.json" <<'JSON'
{"version": "v4", "backends": [{"id": "user-svc", "address": "http://10.9.9.4:8080"}]}
JSON
cat > "${WORK}/v4/routes.json" <<'JSON'
{"version": "v4", "routes": [{"prefix": "/", "backend": "user-svc"}]}
JSON
cat > "${WORK}/v5/backends.json" <<'JSON'
{"version": "v5", "backends": [{"id": "user-svc", "address": "http://10.9.9.5:8080"}]}
JSON
cat > "${WORK}/v5/routes.json" <<'JSON'
{"version": "v5", "routes": [{"prefix": "/", "backend": "user-svc"}]}
JSON

# 暂停期间发布 v4（只换 ..data，不触发校验）；恢复请求会在服务端同步开启
# 一个 validate_delay 长度的校验窗口，窗口内把 ..data 换成 v5，
# v4 校验通过时已过期 -> skipped-stale，保证演示结果与时序无关。
curl -sf -X POST "${BASE_URL}/admin/pause" >/dev/null
publish "${WORK}/v4" "demo-v4"
baseline_gen="$(curl -sf "${BASE_URL}/config/status" | jq '.reload_generation')"
curl -sf -X POST "${BASE_URL}/admin/resume" >/tmp/resume.out &
resume_pid=$!
deadline=$(( $(date +%s) + 5 ))
until [ "$(curl -sf "${BASE_URL}/config/status" | jq '.reload_generation')" -gt "${baseline_gen}" ]; do
  [ "$(date +%s)" -lt "$deadline" ] || { echo "TIMEOUT waiting for v4 validation to start" >&2; exit 1; }
  sleep 0.05
done
echo "v4 校验窗口已开启（reload_generation 已自增），窗口内发布 v5 取代它"
publish "${WORK}/v5" "demo-v5"
wait "${resume_pid}"
cat /tmp/resume.out | jq .
wait_for "v5 生效（v4 被跳过）" '.active_version == "v5"'
echo "事件流中的 stale 记录："
curl -sf "${BASE_URL}/config/events" | jq '.events[] | select(.kind == "skipped-stale")'
echo "applied 事件里不应出现 v4："
applied_versions="$(curl -sf "${BASE_URL}/config/events" | jq '[.events[] | select(.kind == "applied") | .version]')"
echo "${applied_versions}" | jq .
echo "${applied_versions}" | jq -e 'index("v4") == null' >/dev/null
rm -rf "${WORK}" /tmp/resume.out

section "7. 复查在换版之后，以及同版号换版：按当时/当前实际加载的表匹配"
echo "现在再次按编号 ${archive_id} 复查（当前已换到 v5，当时留档仍是 v1）："
curl -sf "${BASE_URL}/config/archives/${archive_id}?path=/orders/1001&path=/billing/inv-1&path=/pay/checkout" \
  | jq '{id, at, original, archived_config, current_config,
         paths: [.paths[] | {path,
           archived: (.archived | {version, prefix, backend_id, backend_address}),
           current:  (.current  | {version, prefix, backend_id, backend_address})}]}'

echo "同版号换版：再发布一份 version 仍写 v2、但路由/地址不同的配置"
WORK="$(mktemp -d)"
mkdir -p "${WORK}/v2-same-version"
cat > "${WORK}/v2-same-version/backends.json" <<'JSON'
{"version": "v2", "backends": [{"id": "user-svc", "address": "http://10.0.0.211:8080"}]}
JSON
cat > "${WORK}/v2-same-version/routes.json" <<'JSON'
{"version": "v2", "routes": [{"prefix": "/users", "backend": "user-svc"}]}
JSON
publish "${WORK}/v2-same-version" "demo-v2-same-version"
wait_for "同号 v2 生效" '.active_version == "v2" and .in_sync == true'
new_id="$(curl -sf "${BASE_URL}/config/lookup?path=/users/7&archive=true" | jq -r '.archive_id')"
echo "同版号新配置的留档编号：${new_id}"
curl -sf "${BASE_URL}/config/archives/${new_id}?path=/users/7&path=/orders/1001" \
  | jq '{archived_config, current_config,
         paths: [.paths[] | {path,
           archived: (.archived | {version, matched, backend_id, backend_address}),
           current:  (.current  | {version, matched, backend_id, backend_address})}]}'
echo "两个编号对应的 generation 不同（各自记录实际加载的版本目录）："
curl -sf "${BASE_URL}/config/archives?limit=3" | jq '[.archives[] | {id, version, generation}]'
rm -rf "${WORK}"

section "全部场景完成，最终状态"
curl -sf "${BASE_URL}/config/status" | jq .
echo "演示结束。可继续手动调用："
echo "  curl -s ${BASE_URL}/config/active   | jq ."
echo "  curl -s ${BASE_URL}/config/routes   | jq ."
echo "  curl -s ${BASE_URL}/config/backends | jq ."
