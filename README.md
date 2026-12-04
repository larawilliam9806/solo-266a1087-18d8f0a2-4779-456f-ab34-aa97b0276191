# ConfigMap 投影试查服务（FastAPI）

值班员更换 ConfigMap 后，需要确认 Pod 里的应用**实际在用哪一套路由**。本服务模拟
kubelet 对 ConfigMap 投影卷的 `..data` 符号链接原子切换，应用发现换版后自动校验并重载，
并提供按请求路径查询“当前后端 + 生效版本”的试查 API。

## 模拟的 kubelet 投影结构

```
/projection/
├── ..data -> ..2026_12_04_06_15_22.066999      # 相对符号链接，rename(2) 原子切换
├── ..2026_12_04_06_15_22.066999/               # 旧版本目录（默认保留）
│   ├── routes.json
│   └── backends.json
└── ..2026_12_04_06_16_36.352619/               # 新版本目录
    ├── routes.json
    └── backends.json
```

与真实 kubelet 行为一致的点：

* 每次发布先写完整的新版本目录（0777 目录 / 0644 文件），再把临时符号链接
  `rename` 成 `..data`，应用永远要么看到旧版、要么看到新版，不会看到半份配置；
* 两张表（路由表 `routes.json`、后端地址表 `backends.json`）始终通过**同一个
  `..data` 链接**读取，保证属于同一次投影；
* 旧版本目录默认保留（kubelet 同样保留若干历史目录），可用 `--prune` 清理。

## 配置文件格式

`backends.json`

```json
{
  "version": "v2",
  "backends": [
    {"id": "billing-svc", "address": "http://10.0.0.13:8080"}
  ]
}
```

`routes.json`

```json
{
  "version": "v2",
  "routes": [
    {"prefix": "/billing", "backend": "billing-svc"}
  ]
}
```

校验规则（任一不通过即整版拒绝，沿用原配置）：

1. 两个文件都是合法 JSON、顶层为对象；
2. 两边 `version` 都是非空字符串且**一致**（同一次投影不能跨版本拼表）；
3. `backends` 非空、id 唯一、address 必须是 http(s) URL；
4. `routes` 非空、prefix 以 `/` 开头且唯一；
5. **每条路由引用的 backend 都必须在后端表中存在**（需求硬性约束）。

## 关键行为设计

| 需求 | 实现 |
| --- | --- |
| 发现换版自动重载 | 后台线程每 `CONFIG_POLL_INTERVAL` 秒 `readlink ..data`，目标变化才触发 reload |
| 同一投影读两张表 | reload 只按当前 `..data` 解析出的版本目录读文件，不混用路径 |
| 路由引用的后端必须存在 | `app/models.py` 校验阶段逐条核对，错误聚合后一次性返回 |
| 校验时仍可查询 | 校验在锁外执行；查询走锁内不可变快照，reload 期间请求不阻塞、不中断 |
| 加载失败沿用原配置 | 失败只写留档，不替换 `_active`；首版失败时查询返回 503 并说明原因 |
| 出错版本和原因可查 | `GET /config/failures`（含 generation、version、完整错误列表、时间、applied=false） |
| 暂停一次校验再换投影 | `POST /admin/pause` 期间不发起任何校验；`resume` 后对当前目标补一次 |
| 旧候选通过校验也不能生效 | 校验期间用 generation + 自增 attempt 做 **stale fence**，生效前复检 `..data`，已被新版取代则记 `skipped-stale` 并丢弃 |
| 按请求路径查当前后端和版本 | `GET /config/lookup?path=/orders/123`，最长前缀 + 路径边界匹配（`/users` 不会误匹配 `/users-x`） |

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/healthz` | 存活探针 |
| GET | `/config/status` | 生效版本、`..data` 目标、in_sync、暂停态、最近错误等 |
| GET | `/config/active` | 当前生效的完整两张表 |
| GET | `/config/routes` | 当前路由表 |
| GET | `/config/backends` | 当前后端地址表 |
| GET | `/config/lookup?path=/orders/123` | 按请求路径查后端地址 + 生效版本 |
| GET | `/config/failures` | 失败留档（最近 20 条，含出错版本与原因） |
| GET | `/config/events` | reload / 暂停 / 恢复 / 拒绝 / stale 事件流（最近 50 条） |
| POST | `/admin/pause` | 暂停校验 |
| POST | `/admin/resume` | 恢复并立即补校验当前投影 |
| POST | `/admin/reload` | 强制对当前投影再 reload 一次 |

交互式文档：服务启动后访问 `http://localhost:8000/docs`。

## 用 Docker Compose 启动

```bash
docker compose up --build
# 另开终端，一键演示全部场景：
docker compose exec config-probe ./demo.sh
```

手动换版（模拟换 ConfigMap）：

```bash
docker compose exec config-probe \
  python -m tools.projection publish /projection ./configs/v2
docker compose exec config-probe \
  python -m tools.projection publish /projection ./configs/v2-bad --name v2-bad
```

环境变量：`CONFIG_PROJECTED_DIR`（默认 `/projection`）、`CONFIG_POLL_INTERVAL`
（默认 0.2s）、`CONFIG_VALIDATE_DELAY`（模拟校验耗时，compose 里设为 1.2s 便于观察竞态）。

## 不用容器的本地运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m tools.projection init ./.projection ./configs/v1
CONFIG_PROJECTED_DIR=$PWD/.projection CONFIG_VALIDATE_DELAY=1.2 \
  uvicorn app.main:app --reload
# 另开终端：
PYTHON=$(which python) PROJ_DIR=$PWD/.projection CONFIG_ROOT=$PWD/configs \
  BASE_URL=http://localhost:8000 bash demo.sh
```

## 自测

```bash
pip install -r requirements.txt
python -m pytest tests/ -v
```

测试覆盖：首版加载与边界匹配、合法换版、坏配置拒绝且沿用旧版、两表版本不一致、
JSON 损坏、首版失败无生效配置（HTTP 503）、暂停/恢复、暂停期坏版本恢复时被拒、
stale fence、**校验窗口内查询不阻塞**、后台线程自动换版，以及全部对应 HTTP 接口。

### 实测结果（2026-12-04，本机 Python 3.11）

* `pytest tests/`：**14 passed**；
* 真实 uvicorn 进程 + `demo.sh` 端到端连跑 **2 次均通过**，五个场景逐一验证：
  1. v1 生效，`/config/lookup?path=/orders/1001` 返回 order-svc 与版本 v1；`/users-x` 按边界规则落到 `/`；
  2. 发布 v2 后校验窗口（1.2s）内查询仍返回 v1，窗口结束自动切到 v2，`/billing/...` 命中 billing-svc；
  3. 发布 v2-bad（路由引用 billing-svc/missing-svc 两个不存在后端）→ 整版拒绝，`/config/failures`
     留档含出错版本 `v2-bad` 与两条具体原因，生效版本保持 v2（随后场景 4 在 v2 基础上继续）；
  4. pause 后发布 v3，一个轮询周期后仍是 v2 且 `in_sync=false`；resume 后补校验并切到 v3，`/pay/checkout` 命中 pay-svc；
  5. 暂停发布 v4、恢复即开启校验窗口、窗口内发布 v5 → v4 校验通过但被判 `skipped-stale` 不生效，
     applied 事件只有 v1/v2/v3/v5，最终 v5 生效；
* 额外验证：首版即坏时 lookup/active 返回 503 且原因可读；`/admin/reload` 对坏投影重复拒绝；`/docs` 与 `/openapi.json` 可访问。

## 已知限制 / 未完成项

* **Docker 镜像未在本环境实际构建**：当前环境没有 docker 守护进程，仅做了 compose YAML、
  Dockerfile 与 shell 脚本的静态语法检查；`docker compose up --build` 需在有 Docker 的机器上验证（结构与本地 uvicorn 运行方式一致）。
* 校验器只做结构与引用完整性校验，不做后端地址的网络探活（真实探活需要调用方可控的超时/重试策略）。
* 失败留档与事件流保留在内存中（最近 20 / 50 条），进程重启即清空；未做持久化。
* 单进程内线程安全；多副本部署时各 Pod 独立轮询各自的 ConfigMap 卷，本服务不做副本间协调。
* `CONFIG_VALIDATE_DELAY` 是为演示竞态人为加入的固定耗时，生产场景应替换为真实校验逻辑并设为 0。

## 目录结构

```
app/            FastAPI 服务（main 接口层 / store 轮询与切换 / models 校验与匹配）
tools/          kubelet 风格投影切换 CLI（init / publish）
configs/        v1、v2、v2-bad、v2-mismatch、v3 示例配置
tests/          pytest 自测
demo.sh         端到端可运行 API 示例（curl + jq）
Dockerfile / docker-compose.yml / entrypoint.sh
```
