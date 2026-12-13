---
title: 测试体系
description: 零基础设施的后端测试怎么跑、tests/ 与 quality/tests/ 的分工、CI 四个 job。
---

# 测试体系

这套测试的设计前提是**零基础设施**：跑 `uv run pytest` 不需要 Docker、不需要 Postgres、不需要 Redis，也不需要真实模型网关。数据库相关的用例全部改成「直接调用函数或路由处理函数，协作者传替身」，Redis 用进程内 fakeredis。这样任何一条用例都能在本地跑完，改一行代码就能立刻知道有没有打破什么。

## 后端：功能测试，零基础设施

### 原则

| 原则 | 做法 | 反例（不要写） |
| --- | --- | --- |
| 不连数据库 | 直接调用服务层 / 路由处理函数，把 session、provider、redis 传替身 | 起一个 TestClient 连真库建表 |
| 不连真实 Redis | `tests/conftest.py` 注入进程内 fakeredis | 依赖本机 6379 上有 Redis |
| 不打真实模型 | 替身上游客户端或事件生成器 | 在用例里真的调一次 LiteLLM |
| 不起沙箱 | 替身 provider，`SANDBOX_ENABLED=false` | 真建一台容器 |
| 断言行为，不断言实现 | 断言返回内容与状态码，不断言内部调用次数（除非那是契约） | 断言「某方法被调用了 3 次」 |

### tests/ 的组织

用例按被测单元命名，一个文件一个单元：`tests/test_chat_service.py`、`tests/test_rate_limit.py`、`tests/test_sync.py`。名字用 `test_<单元>.py`，与源码模块同名，方便从失败用例反查实现。

`tests/conftest.py` 是唯一的全局装配点，三件事：

1. **环境变量在导入 `app` 之前设好**（模块级，不是 fixture 里）。`Settings` 与 `engine` 都在导入时构造，晚一步设置就来不及了：`APP_ENV=test`、`SANDBOX_ENABLED=false`、`SEARCH_CACHE_BACKEND=memory`。
2. **fakeredis 注入进程内 Redis 客户端**，并把 `close_redis()` 换成空操作。限流的 Lua 脚本走 `fakeredis[lua]`（依赖 `lupa`），否则 `eval` 会报 unknown command。`close_redis()` 原实现会把 `_client` 置 `None`，下一次 `get_redis()` 就会去连真实端口。
3. **每个用例前后复位进程级单例**：限流告警节流状态与搜索缓存 LRU。

并行时环境变量 `REDIS_KEY_PREFIX` 会带上 pytest-xdist 的 worker 名（`bennett-test_gw0` 这类），避免多个 worker 撞同一个键空间。

`pyproject.toml` 里三条 pytest 配置值得记住：

- `addopts = "-q -n auto --dist loadgroup --cov=app --cov-report=term"`：默认并行（pytest-xdist）并打印覆盖率。调试单个用例或要用 `--pdb` 时加 `-n0`。
- `--dist loadgroup` 让 `xdist_group` 生效：共享同一个外部资源（一次性数据库、固定端口）的用例组必须串行，否则两个 worker 会互相清掉对方的数据，症状是随机的「外键不存在」。没有 group 标记的用例照常打散。
- `asyncio_mode = "auto"`：异步用例直接写 `async def`，不用逐个包 `asyncio.run`。
- `asyncio_default_*_loop_scope = "session"`：整个会话共用一个事件循环。`app/db/base.py` 的 engine 是模块级单例，连接池里的 asyncpg 连接绑在创建它的事件循环上；「每个测试一个循环」会让第二个用例拿到上一个循环的连接，报 `Future attached to a different loop`——而那个报错发生在任何断言之前，看起来像「测试框架坏了」。

`testpaths = ["tests"]`，所以裸跑 `uv run pytest` **不会**收集 `quality/tests`；评测框架自测必须显式传路径。

### 需要真库的用例（默认跳过）

同步引擎与模型目录开关的核心语义写在 SQL 表达式里（`ON CONFLICT ... WHERE`、`RETURNING`、
`pg_advisory_xact_lock`、行级 `is_default`），没有可替换的仓储缝——用替身测等于测替身。
`tests/test_db_integration.py` 覆盖这部分，**默认整文件跳过**，CI 的常规用例不受影响。
同一个文件还覆盖：三张表（`usage_ledger` 的按用户/按模型汇总与月度已用口径、`admin_audit`
的按动作/操作者过滤与分页、`tool_audit` 的按用户/工具/来源过滤与库层 CHECK）落库读回、
三表的外键 `ON DELETE`（删用户后账本与工具审计 CASCADE、`admin_audit` actor SET NULL 行留存），
以及 schema 路径冒烟——空库经 `verify_schema_at_head` 走 `sql/init.sql` 建基线（版本 1）+ 生产
迁移目录 + 逐列/键/索引 guard，再用临时 `002` 迁移验运行器的加列、版本推进到 2 与幂等重跑。

这部分由 nightly 门禁自动兜底：`.github/workflows/nightly.yml`（workflow 名 **Nightly**）每天
UTC 02:17 由 `schedule` 触发，也可在 Actions 页手动 `workflow_dispatch`。它用 `services:` 起与
`docker-compose.yml` 同版本的 `postgres:17-alpine`、`redis:7-alpine`（`REDIS_URL` 指向后者；
集成文件本身只连 Postgres，文件级跳过条件只有 `SYNC_IT_DATABASE_URL` 一个，Redis service 则被
下面的应用启动冒烟真用上：就绪探针里的 redis 项与登录的会话缓存都落这台），job 名「真库集成测试
（nightly Postgres + Redis）」。**Nightly 红了看什么**：进 Actions 页点开当次 Nightly 运行——
「schema 冒烟（空库 init.sql + 迁移运行器 + schema guard）」step 红了先定位
`test_schema_migration_runner_on_empty_db_via_init_sql`；「真库集成测试（全文件）」step 再按失败
用例名分到同步引擎 / 模型目录 / 三张新表那一组；「应用启动冒烟」红看脚本打出的 uvicorn 日志尾部
（起不来多半在 lifespan 的建库/guard/装配期）；「沙箱链路冒烟」红先分清在 `docker build` 段、
opensandbox-server 起不来段还是 `smoke_sandbox.py` 段（脚本失败时打 server 日志尾部）。

同一 job 还跑两步进程级冒烟（逻辑都在 `scripts/nightly_smoke.sh`，workflow 只调用，两步失败都让
job 红、没有 `continue-on-error` 假绿）：

- **应用启动冒烟**（排在集成测试之前、空库上）：在同一组 PG/Redis service 上真起
  `uvicorn app.server:app` 进程，轮询 `/health/ready` 到 200（启动期 `sql/init.sql` + 迁移运行器 +
  schema guard 对真库全程执行），再用种子管理员走一次表单登录（`POST /api/auth/login`，204）与
  `GET /api/auth/me`。口令 `bennett-dev-2026` 是 `sql/init.sql` 注释里的仓库公开开发口令，只在这台
  一次性 service 库里生效；脚本内固定 `APP_ENV=development` 是为了让 init.sql 种子 INSERT 的生产
  闸门放行（production/staging 下该账号根本不会插入）——这与生产管理员走 `scripts/seed_admin.py`
  是两条无关的轨。排在集成测试之前是为了测空库冷启动这条路径；本步写下的行随后会被集成用例清表。
- **沙箱链路冒烟**（排最后）：`docker build` 构建 `bennett-sandbox:0.1`（构建失败即本步红）→
  `uvx opensandbox-server` 起本地 Docker 运行时（`docker/opensandbox.toml` 同源配置，只把端口写到
  一份临时副本；server 用隔离 HOME，sqlite store 每次都干净）→ `scripts/smoke_sandbox.py` 真建机、
  跑命令、传文件、验归属与超时、销毁。覆盖的是「provider 在真 server + 真镜像上成立」这一面；
  产物导出到对象存储不在这步内（脚本显式置空 `S3_ENDPOINT_URL`，冒烟脚本会明确打印跳过），生产
  K8s/Firecracker 运行时也不在这步内。runner 自带 docker 引擎是这步的前提（与 `ci.yml`
  deploy-config 的 `docker build` 同前提）；opensandbox-server 经 `uvx` 拉最新（与冒烟脚本头注释的
  本地人工命令同一形式），版本漂移打断兼容性时红落在 nightly 而不是 PR。

nightly 独立成文件而不进 `ci.yml`：常规 CI 的零基础设施（不启任何 service，逼用例不能偷连
真实依赖）原样保留在 PR 门禁里，真库与两步冒烟这一跑不阻塞合并、只留信号。这个文件仍不覆盖真实
S3、生产沙箱运行时（K8s/Firecracker）与真实模型 SSE 端到端（见下表「不测什么」）。

本地等价跑法与 nightly 相同（命令不变，新增用例都在全文件内，照样整文件跑）：

```bash
docker run --rm -d --name sync-it -e POSTGRES_PASSWORD=it -p 55432:5432 postgres:17-alpine
SYNC_IT_DATABASE_URL=postgresql+asyncpg://postgres:it@127.0.0.1:55432/postgres \
  uv run pytest tests/test_db_integration.py -q
docker rm -f sync-it
```

指向**一次性**的库：用例在每个用例前清空表。不复用 `DATABASE_URL` 就是这个原因。

两步进程冒烟的本地等价跑法（与 nightly 调用同一脚本；端口用备用值避免撞本机 dev compose）：

```bash
# 应用启动冒烟：临时 PG/Redis（与 nightly 同版本）+ 真 uvicorn + 种子登录
docker run --rm -d --name nightly-smoke-pg -e POSTGRES_PASSWORD=nightly-it -p 55432:5432 postgres:17-alpine
docker run --rm -d --name nightly-smoke-redis -p 56379:6379 redis:7-alpine
DATABASE_URL=postgresql+asyncpg://postgres:nightly-it@127.0.0.1:55432/postgres \
REDIS_URL=redis://127.0.0.1:56379/15 \
NIGHTLY_SMOKE_PORT=18000 \
  bash scripts/nightly_smoke.sh app
docker rm -f nightly-smoke-pg nightly-smoke-redis

# 沙箱链路冒烟：构建镜像 + 起隔离的 opensandbox-server + smoke_sandbox.py 全流程
# （默认端口 8080；本机 dev server 已占用时换空闲端口，脚本会改写临时配置的端口）
bash scripts/nightly_smoke.sh sandbox
# SANDBOX_SMOKE_PORT=18080 bash scripts/nightly_smoke.sh sandbox
```

沙箱的人工底层落点（只想单独调试某一层、或复现脚本内部的 server 时）：

```bash
docker build -f docker/sandbox.Dockerfile -t bennett-sandbox:0.1 .
OPENSANDBOX_INSECURE_SERVER=YES uvx opensandbox-server --config docker/opensandbox.toml
uv run python scripts/smoke_sandbox.py
```

第二条命令的前台进程就是 server 本体（另开终端跑第三条）；`OPENSANDBOX_INSECURE_SERVER=YES` 只对应
「回环、无 api_key 的一次性本地配置」（见 `docker/opensandbox.toml` 注释），生产必须配 api_key 且只在
内网暴露。人工方式默认连本机 8080 上已有的 server、产物导出会按当时的 `S3_*` 配置走或明确跳过，
与 nightly 那步「隔离 HOME + 备用端口 + 显式不测 S3 导出」的边界不同，调试时不要混为一谈。

### 常用命令

```bash
uv run pytest                          # 全量（并行）
uv run pytest -n0 tests/test_sync.py   # 串行调试单个文件
uv run pytest -k "cursor"              # 按名字筛
uv run pytest quality/tests -q         # 评测框架自测（独立目录，见下）
```

`-n0` 关并行。调试单个用例或要用 `--pdb` 时必须加：并行下断点与输出会互相穿插，且报错栈指向的是另一个 worker。

### quality/ 的自测

评测框架的测试放在 `quality/tests/`，**不放在仓库根的 `tests/`**。它刻意不依赖 `tests/conftest.py` 注入的环境变量与 fakeredis 替身，也不连 Postgres/Redis。谁改判分器，就在同目录看到它的用例；`pytest quality/tests` 单跑即可，CI 里也用它做独立的一道闸。

根 `tests/` 覆盖应用行为（路由、服务、同步引擎），`quality/tests/` 覆盖评测框架本身，两套互不拖累。

### 前端

两个前端的脚本完全一致：

```bash
cd client-frontend && npm run lint       # oxlint
cd client-frontend && npm run typecheck  # tsc --noEmit
cd client-frontend && npm test           # vitest run
cd client-frontend && npm run build      # tsc --noEmit && vite build
```

vitest 跑的是 **node 环境的纯逻辑测试**：`environment: 'node'`，`include: ['src/**/*.test.{js,ts}']`。仓库不装 jsdom，也没有 E2E 配置，所以 `.tsx` 测试不会被收集。依赖 IndexedDB 的模块在用例里 mock db（`chat-persistence.test.ts`）；不依赖运行时上下文的组件用 `react-dom/server` 出静态 HTML。

`npm run build` 本身就先跑 `tsc --noEmit`，CI 里保留独立的 typecheck 步骤是为了让「类型错误」和「打包失败」显示成两个不同的失败项。

### CI 的四个 job

`.github/workflows/ci.yml` 有四个 job：

| job | 跑什么 | 要不要服务 |
| --- | --- | --- |
| `backend` | `ruff check` → `ruff format --check` → `uvx pyright` → `pytest`（含覆盖率地板） | 不需要任何 service（零基础设施） |
| `quality` | `pytest quality/tests -q` | 不要任何服务 |
| `client-frontend` | lint → typecheck → test → build | 只要 Node |
| `admin-frontend` | lint → typecheck → test → build | 只要 Node |

四个 job 都不启动数据库/Redis/对象存储：`tests/conftest.py` 用进程内 fakeredis，其余协作者全部传替身。CI 不提供 service，反过来逼着用例不能偷偷连真实依赖——一旦某条用例需要真实库，它会在 CI 里直接失败，而不是被一份「恰好能连上」的环境掩盖。

## 不测什么

| 不测 | 原因 | 改用什么 |
| --- | --- | --- |
| 真实模型调用 | 花钱、慢、会漂移 | `quality/` 的 `--driver openai` 是发版前的人工动作；框架自测用 `--driver scripted` |
| 真实沙箱隔离 | 需要容器运行时 | 本地 Docker 运行时链路已由 nightly「沙箱链路冒烟」自动化（`scripts/nightly_smoke.sh sandbox` 调 `scripts/smoke_sandbox.py`，非常规 PR CI）；生产 K8s/Firecracker 隔离仍靠预发/人工验证 |
| 真实 Postgres / Redis / S3 行为 | 测试基座刻意不依赖它们，避免「跑个测试还要起环境」 | 用例只测逻辑；Postgres 的真实 SQL 语义（同步/模型开关、账本与两张审计表、迁移运行器与 schema guard）由 nightly 真库门禁覆盖，真 Redis 参与应用启动冒烟的就绪探针与登录；Redis 业务行为（限流计数等）与真实 S3 仍靠人工冒烟 |
| nightly 仍不覆盖的真依赖：真实 S3、生产沙箱运行时（K8s/Firecracker）、真实模型 SSE 端到端 | nightly 沙箱步测的是本地 Docker 运行时（产物导出显式跳过），没有对象存储、生产隔离运行时与模型上游；这三条链路的失败形态（桶不存在、Firecracker 池起不来、上游断流）与已覆盖面不是一类问题，混进来只会让红的原因不可读 | S3 走人工冒烟（compose 起 rustfs 后按 `S3_*` 配置跑 `scripts/smoke_sandbox.py` 等），生产沙箱运行时靠预发环境验证，模型端到端走 `quality/` 发版前人工评测；nightly 守的是「SQL 语义在真 PG 上成立 + 应用进程真启动 + 本地沙箱 provider 链路真建机」这三面 |
| 端到端请求链路 | 慢且脆，失败时定位成本高 | 直接调函数，替身协作者 |
| 文档样式 | 不是行为 | 死链由 VitePress build 检出 |

`evals/` 的行为回归评测会真的调上游模型、产生费用，**不在 CI 中运行**，是发版前的人工动作。

## 新增测试落点

| 你改的东西 | 测试放哪 | 命名 |
| --- | --- | --- |
| 后端服务层 / 路由 | `tests/` | `test_<单元>.py` |
| 评测框架（判分器、执行器、调优、安全、报告） | `quality/tests/` | `test_quality_<部件>.py` |
| 前端纯逻辑 | `client-frontend/src/**/` 与 `admin-frontend/src/**/` | `<模块名>.test.ts`（与源文件同目录同名） |
| 前端组件 | 同上，但只能测纯渲染逻辑 | `<组件名>.test.ts` |

后端用例用 `async def` 直接写断言；前端用例只测纯逻辑，依赖浏览器环境的部分不写。

覆盖率地板 `--cov-fail-under=70` 只在 CI 的命令里（`uv run pytest --cov-fail-under=70`），**不在** `addopts`：写进配置的话，本地跑单个测试文件覆盖不到全仓也会失败。这不是目标值，是「别继续往下掉」的地板（当前实测 74%）。大量用例刻意不连库，新增模块会把比例拉低，所以门槛留了余量。

## Lint 与格式

```bash
uv run ruff check .            # lint
uv run ruff format --check .   # 格式
uv run ruff format .           # 改格式
uvx pyright                    # 类型检查（basic；CI 用同一个命令）
```

pyright 刻意不进 dev 依赖（版本由 `uvx` 每次解析最新），所以本地与 CI 是**同一个命令**；
想复现某次 CI 的结果时把版本钉上：`uvx pyright==<版本>`。

ruff 配置在 `pyproject.toml`：`target-version = "py310"`、`line-length = 120`，规则集 `E, F, I, UP, B, SIM`，isort 的 `known-first-party = ["app"]`。E501 是开启的（没有 ignore），行长由 `ruff format` 兜底，所以 `ruff format --check` 这条检查保证「行长合规」不是靠人手维护。

## 相关源码

- `tests/conftest.py`：环境变量、fakeredis 注入、状态复位
- `pyproject.toml`：pytest 与 ruff 的全部配置
- `.github/workflows/ci.yml`：四个 CI job（零基础设施，不启 service）
- `.github/workflows/nightly.yml`：真库集成门禁 + 应用启动/沙箱链路冒烟（schedule + 手动触发，service 起 Postgres/Redis，逻辑在 `scripts/nightly_smoke.sh`）
- `quality/tests/README.md`：为什么评测自测不放在根 `tests/`
- `client-frontend/vite.config.js` 与 `admin-frontend/vite.config.js`：vitest 的环境与收集范围
- `evals/harness.py`：行为断言框架的纯逻辑（刻意不导入 `app`）
