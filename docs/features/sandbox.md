---
title: 沙箱执行
description: 每用户一台执行环境：租约状态机、心跳与回收、容量、命令审计、reset 审批，以及 provider 契约。
---

# 沙箱执行

沙箱让模型能在**用户自己的**隔离环境里跑命令、读写文件。机器按用户分配：**一个用户跨所有会话共用一台**，不是一会话一台。

## 按用户一台，不是按会话

寻址只看 `user_id`。`session_id` 只记「最后是谁在用」，纯归因用途（排障时看这台机器最后给哪个会话用了），不参与寻址。

原因有两条：

- 用户在另一个标签页问「刚才那个文件还在吗」，如果按会话分配，答案只能是「不在」——同一个人的两台机器彼此看不见。
- 沙箱是重资源（默认 2 vCPU / 4 GB）。一个用户开十个会话就占十台。

数据库层面靠一个部分唯一索引兜底（`sql/init.sql`）：

```sql
CREATE UNIQUE INDEX IF NOT EXISTS ux_sandbox_lease_one_per_user
    ON sandbox_lease (user_id)
    WHERE state IN ('provisioning', 'ready', 'paused');
```

`paused` 也算活着——它随时能恢复，同一会话再建一台会让用户看到两个 workspace。

### 工具签名里没有身份

四个沙箱工具的签名里没有 `sandbox_id` / `user_id`。租约由服务端按 `current_sandbox_scope()` 解析，作用域由服务端从登录态注入。模型手里没有可伪造的句柄，越权在构造上不可达。

`session_id` 也不是身份：客户端可以谎报，但租约查询一律带 `user_id`，谎报只会拿到本用户自己的机器。

## 租约状态机

状态取值与 DB 里的字符串一致，历史行不会跟着迁移。七个取值定义在 `app/services/sandbox/lease.py` 顶部，迁移只有这五条：

| 迁移 | 触发 |
| --- | --- |
| `provisioning → ready` | 建机成功，同一条条件 UPDATE 写入 `provider_ref` |
| `provisioning → failed` | 建机失败或被取消 |
| `ready` / `paused` / `destroy_failed → destroying` | `mark_destroying` 抢到销毁权 |
| `destroying → destroyed` | 销毁成功，同时落 `destroy_reason` 与 `artifact_uri` |
| `destroying` / `provisioning → destroy_failed` | 销毁失败；或建机残留被回收循环标记 |

| 状态 | 含义 | 是否占容量 |
| --- | --- | --- |
| `provisioning` | 控制面在建机，`provider_ref` 还没拿到 | 是 |
| `ready` | 可执行 | 是 |
| `paused` | 暂时挂起，随时能恢复 | 是 |
| `destroying` | 正在拆 | **是** |
| `destroyed` | 已销毁，终态 | 否 |
| `failed` | 建机失败（终态） | 否 |
| `destroy_failed` | 销毁失败，等重试 | 否 |

`paused` 目前没有代码路径写入：`mark_destroying`、`find_destroyable` 与容量计数都认它，但没有任何接口会把机器挂起。它是预留取值，但读取侧必须继续认它——否则带这个值的行既不会被回收、也不会被复用。

`destroying` 也算占容量：provider 确认之前那台机器的 CPU/内存还没还给节点池，按它不占容量放行会打爆节点池。

### 状态迁移只能是一条条件 UPDATE

检查与改必须在同一条 `UPDATE ... WHERE state = ...` 里。这是并发正确性的基础：

- `mark_destroying` 抢销毁权，抢不到返回 `False`。回收循环与用户主动 reset 会同时在场，先读后写会把机器从长任务下面抽走。
- `mark_destroyed` 只允许从 `destroying` 迁移。
- `mark_destroy_failed` 接受 `destroying` 与 `provisioning`。

`destroying` 停留超过 `DESTROYING_STALE_SECONDS`（15 分钟）才算卡住，允许重抢。无条件地允许重抢会让两个并发回收者都满足条件各自提交。

### 建机的顺序不能反

```text
查活动租约 → 容量检查 → 插 provisioning 行 → commit
                                      ↓
                             provider.create()（建机）
                                      ↓
                     条件 UPDATE: provisioning → ready + provider_ref
```

先插行再建机。反过来的话并发会建出两台机器，而唯一索引只保护得了数据库。

建机失败（连 `CancelledError` 一起拦）时把行改成 `failed` 并独立提交：被取消的那台机器可能已经建出来了，停在 `provisioning` 的行会让这个会话以后每次都读回一台没有 ref 的租约。

### 一个不能自愈的边界

建机期间这行被别人从 `provisioning` 挪走时，代码会**响亮地失败**而不是猜着自愈：

```text
租约在建机期间离开了 provisioning（lease_id=..., ref=...）：机器需要人工回收。
```

因为这台机器的 ref 只在这一处出现过，静默吞掉就永远查不到它。

## 心跳与回收

回收必须**常驻**：触发条件是「没人发请求了」，挂在请求路径上就永远不触发。`main.py` 在同一个事件循环里起 `run_reaper(stop)` 任务。

### 两个时钟

| 时钟 | 存在哪 | 记什么 |
| --- | --- | --- |
| `last_activity` | PostgreSQL | 服务端观察到的工作：每次 exec 与文件读写成功后刷新一次 |
| 心跳 | Redis TTL 键 `sbx:hb:<lease_id>` | 客户端还在看这个会话 |

心跳走 Redis 是因为它是纯写放大：每 30 秒一次数据库 UPDATE，而键没了就等于心跳断了。TTL 取 `sandbox_idle_seconds`——一次心跳等于再给一个空闲窗口。

`last_activity` 与心跳的分工：心跳证明**客户端还在**，活动证明**机器还在被用**（用户关了页面但 agent 还在跑长任务）。

### 回收判定

回收循环每 60 秒跑一轮（`REAP_INTERVAL_SECONDS`），判定顺序：

```text
find_destroyable  →  候选集（不是「该杀的」）
     ↓
heartbeat_alive  →  心跳还活着就跳过
     ↓
mark_destroying  →  条件 UPDATE 抢销毁权
     ↓
export_workspace →  导出产物到对象存储
     ↓
destroy          →  拆机器
     ↓
mark_destroyed   →  落终态
```

候选集只给「可能该杀的」，调用方必须逐个复核心跳后再动手。心跳在 Redis、候选在数据库，两处时钟不共用一个 `now`，所以回收原因随候选一起返回（`DestroyCandidate.reason`），不在判定时重算——重算会让归因写错。

后台 run 灰度开启时，候选查询层还多一道排除（`find_destroyable` 的 NOT EXISTS 子查询）：`user_id` 在 `chat_run` 有在途行（queued/running/waiting_approval/paused）且未过 run deadline 的租约整条退出候选集——用户关了页没有心跳、审批等待与模型长推理的间隙都可能超过空闲阈值，机器不能在任务还等着它时被判空闲回收。双时钟关系：这只是不让 reaper 先拆，provider 侧硬顶超时到点仍真杀机器（排除不延长寿命）；run deadline 已被双 cap 收窄到 `hard_expires_at`，两口径一致。灰度关闭时该条件整体不进查询，候选语义与从前一致。

回收原因：`idle` / `hard_ttl` / `session_deleted` / `user_banned` / `user_reset` / `error`。其中 `session_deleted` 目前是保留取值：会话被删不会单独拆机器，因为机器按用户分，删一个会话不等于用户不用了。

同一轮还会扫 `provisioning` 超过 `sandbox_idle_seconds` 的残留行（控制面在建机中途被硬杀），把它们标成 `destroy_failed` 并告警——机器可能已经建出来了，但只有 provider 知道，所以不猜着销毁，留给人工核对。

销毁失败**不是终态**：落成 `destroy_failed`，下一轮回收会重新抢它（`mark_destroying` 允许重抢、`find_destroyable` 放进候选）。少一条路径就永久泄漏机器。

Redis 故障时回收会保守跳过这一轮：返回 `False` 会让回收循环瞬间拆掉全部机器。

### 两个绝对上限

| 上限 | 默认 | 语义 |
| --- | --- | --- |
| `sandbox_idle_seconds` | 600 秒 | 空闲回收：超过 `max(心跳, 最近活动)` 就销毁 |
| `sandbox_hard_ttl_seconds` | 14400 秒（4 小时） | 绝对上限：到点无论有没有心跳都销毁，产物照样先导出 |

只靠空闲回收的话，一个挂着不动的标签页可以永远占机。

## 客户端端点

七个端点都在 `app/api/sandbox.py`，都要求登录；**没有直接 exec 的接口**——那会多一个必须与工具层同等严格、却只服务「自己敲命令」的授权面。

| 端点 | 行为 |
| --- | --- |
| `POST /api/sandbox/heartbeat` | 永远 204。没有活动租约、Redis 写失败（只告警）、`SANDBOX_ENABLED=false` 也都是 204：有没有机器必须无法区分，心跳失败也不该在界面上冒错误 |
| `GET /api/sandbox/status` | 返回该用户最近一条租约（含已销毁的），界面据此说「已回收，产物在这里」；404 只有两种意思：「从来没有过环境」与「未启用执行环境」 |
| `GET /api/sandbox/artifacts` | 把 `artifact_uri` 同目录下的 `workspace.tar.gz` / `manifest.txt` 探测成预签名直链，白名单写死是为了不要 `s3:ListBucket`。启用时永远 200：没产物与对象存储未配置都返回空列表 |
| `GET /api/sandbox/commands` | 只读：返回当前用户全部租约的命令历史（联表 `sandbox_lease.user_id` 过滤；命令表没有用户列），按 `created_at DESC, id DESC` 分页（`limit` 默认 50、上限 200，`offset` 默认 0），响应带总数 `total`。沙箱未启用时 404；供「我的电脑」面板展示，不加限流 |
| `POST /api/sandbox/export-now` | 立即导出：无活动租约（或租约还没拿到机器）404；有活动租约时走与回收完全相同的 `export_workspace` 路径（套回收的操作超时 `wait_for`），成功后落键并按 `/artifacts` 同形状返回。导出尽力而为：provider/存储失败只记 warning 并返回当前已有产物清单（200），永不 500。对象键按租约确定、同键覆盖，导出本身幂等（按钮连点不另设锁） |
| `GET /api/sandbox/files` | 只读：枚举活机器上 `path` 子目录（可选的相对路径，默认根）下的文件，返回相对工作目录的 `path`/`size_bytes`/`modified_at` 与 `truncated`（条数上限 500 或 exec 采集截断时为真，不假装完整）。无活动租约时 200 空列表（与 `/artifacts` 同口径，面板轮询的常态不做成错误）；枚举失败同样降级空列表。`path` 收相对路径、服务端拼 `workdir + "/" + path` 后按路径段拒 `..` 与绝对路径，逃逸返回 400 且不进 provider |
| `GET /api/sandbox/files/download` | 只读下载单个活文件（`path` 必填，相对路径、校验同上）：经 provider `get_file` 读取，上限 10 MB（整文件经 HTTP 进服务端内存，不用产物的 200 MB 归档上限）。超限 413（文案提示先在对话里让模型缩小或打包）；不存在/无活动租约 404（不透 provider 细节）；其余失败 502。响应带 `Content-Disposition: attachment`（RFC 5987 文件名） |

读端点都接收 `session_id`，但都不参与查询：`/status` 只按 `Query(pattern=...)` 校验形状、不回显；`/artifacts`、`/commands`、`/files` 与 `export-now` 原样回显。机器按用户分。

## 容量

两个上限，都是**容量保护**而不是付费分级：

| 配置 | 默认 | 检查方式 |
| --- | --- | --- |
| `sandbox_max_per_user` | 1 | 数该用户 `OPEN_STATES` 的租约数 |
| `sandbox_max_concurrent` | 12 | 数全站 `OPEN_STATES` 的租约数 |

超限直接抛 `SandboxCapacityError`，**不静默排队**。全局锁会「节点池慢」升级成所有人排队；并发可能少量超发，这是有意的取舍。

两种上限抛的是同一个异常，工具层也都翻成同一句文案：「当前执行环境资源已满，请稍后再试。」——模型看不到是「你自己已有一台」还是「全站满了」，因为对它来说下一步都是「稍后再试」。

## 命令超时与输出截断

### 超时

模型给的 `timeout_s` 会被夹到 `[1, 300]`，默认 120 秒。300 这个上界必须小于一轮对话的总预算（`TOTAL_STREAM_BUDGET_SECONDS = 600`），否则它是一条不可达的承诺。夹紧而不是拒绝：越界值多是模型随手写的大数。

provider 必须自己保证到点终止——取消协程后容器里的进程还在跑，下一次 exec 会和它抢同一个 workspace。所以 OpenSandbox 后端把超时翻译成 `exit_code == -1` + `timed_out=True`，而不是抛异常。

超时文案是「命令超时（可调大 timeout_s 或缩小范围）」，不是「环境坏了」——后者会让模型去重建沙箱重跑同一条命令，只多花一次冷启动。

### 截断：前 4000 / 后 2000

```text
stdout：前 4000 字符 + ……（中间省略 N 个字符）…… + 后 2000 字符
stderr：前 1500 字符 + ……（中间省略 N 个字符）…… + 后 1500 字符
```

**必须留尾**：关键信息常在最后（安装结论、报错末行、`tail` 的输出），只截头会让模型看 4000 个进度条。

stderr 阈值比 stdout 短：几万行 stderr 多是重复报错，对新信息没有贡献。

截断在渲染层做，provider 返回的是未截断原文。阈值来源在 `app/services/sandbox/base.py`，是成本控制——一次 `npm install` 就能把一轮对话的 token 成本推高一个数量级。

### 路径与输入校验

读写文件只接受 `sandbox_workdir`（默认 `/home/sandbox/workspace`）下的绝对路径，`..` 按路径段拒绝（`a..b.txt` 是合法文件名，子串匹配会误杀）。越界不猜模型意图——猜错会读到无关的宿主内容，所以直接回「路径不可用：…只允许执行环境工作目录下的绝对路径」。

空命令同样在发请求前拦下：它会建一台机器然后什么也不做，第一次调用就白付一次冷启动。

## 命令审计

每次 exec 都写一条审计（`sandbox_command` 表）：

| 字段 | 内容 |
| --- | --- |
| `seq` | 租约内的序号，靠先锁租约行再取 `max(seq)+1` 保证并发唯一 |
| `command` | 清理后的命令原文 |
| `exit_code` / `duration_ms` / `output_bytes` | 执行元信息 |
| `output_head` | stdout 的截断文本（头 4000 + 尾 2000，中间标省略字数）；不含 stderr 与退出码 |
| `truncated` | 本次是否发生了截断（stdout 或 stderr 任一） |

审计不参与任何金额计算——计量只有 token。审计写失败只记日志：命令已经跑完，统计写入失败不该变成「环境不可用」。

## reset 审批

`sandbox_reset` 的风险等级是 `safe_write`，并声明 `manage` 权限：默认执行前需要用户批准；用户在输入框授予「环境管理」后才会跳过审批。它会销毁现有机器，下次执行时重新创建一个干净的，已安装的依赖与工作目录里的文件全丢。

流程（`app/tools/sandbox.py:sandbox_reset` → `app/services/sandbox/lease_service.py`）：

```text
claim_for_reset(user_id)
   ├─ lease is None  → 「当前会话还没有创建执行环境，无需重置。下次执行时会自动创建。」
   ├─ 没抢到销毁权    → 「当前执行环境正在创建或回收中，本次没有执行重置。请稍后重试；下一次执行会使用或创建环境。」
   └─ 抢到了
        ├─ provider.destroy() 成功 → finish_reset → mark_destroyed(reason=user_reset)
        └─ 销毁失败              → mark_failed → mark_destroy_failed(reason=user_reset)
```

销毁要求**幂等**：机器已经没了就是成功，不该让用户看到一次失败。停在 `destroying` 的租约在 `DESTROYING_STALE_SECONDS`（15 分钟）之内既不是活动租约、也不会被回收循环接手，是最容易永久泄漏机器的中间态——所以失败必须当场落成 `destroy_failed`，告警与重试才有东西可查，不用等那 15 分钟。

reset 不当场重建新机器：连续两次重置才不会白开两台。

## provider 契约

契约在 `app/services/sandbox/base.py`，是冻结接口——换后端不该动业务代码。

```python
class SandboxProvider(Protocol):
    name: str

    async def create(self, spec: SandboxSpec) -> SandboxHandle: ...
    async def exec(
        self,
        ref: str,
        command: str,
        *,
        timeout_s: int = DEFAULT_EXEC_TIMEOUT_S,
        workdir: str | None = None,
        owner_tag: str | None = None,
    ) -> ExecResult: ...
    async def put_file(self, ref: str, path: str, data: bytes, *, owner_tag: str | None = None) -> None: ...
    async def get_file(self, ref: str, path: str, *, max_bytes: int, owner_tag: str | None = None) -> bytes: ...
    async def list_files(self, ref: str, workdir: str, *, owner_tag: str | None = None) -> SandboxFileList: ...
    async def destroy(self, ref: str, *, owner_tag: str | None = None) -> None: ...
    async def is_alive(self, ref: str) -> bool: ...
```

几条约定：

- **失败必须用异常表达**，否则工具层只能猜。异常类型：`SandboxError` / `SandboxNotFound` / `SandboxCapacityError` / `SandboxTimeout`。
- **实现必须幂等、并发安全**，并自己保证资源不泄漏。
- **`owner_tag` 必须写进 provider 元数据并比对**：`sha256(user_id)[:16]`。用哈希而非原始 uuid——容器 label 会出现在日志与 `docker inspect` 里。归属不符抛 `SandboxNotFound`，且**不区分「不存在」与「不属于你」**：对外文案必须一致，否则这工具就是存在性探测器。
- **provider_ref 只在服务端流动**，从不出现在工具签名里。
- `get_file` 超 `max_bytes` 要抛错，不要静默截断。

### 后端

目前只有一个后端：`opensandbox`。本地用 Docker 运行时，生产用 K8s + Firecracker，两者共用同一套 API 与实现——不需要两个后端。

OpenSandbox 实现里有两个实测坑：

- 命令不能传 `uid/gid`，否则 `exit_code` 变 `None`、`stdout` 为空。
- 超时的表现是 `exit_code == -1` + `CommandExecError` 而非抛异常，必须翻成 `timed_out=True`。

## 产物导出

机器可以重建，用户算出来的结果不行。销毁前把 workspace 打包上传到对象存储（S3 协议）。

- 体积 ≤ `sandbox_artifact_max_bytes`（默认 200 MB）→ 打包成 `workspace.tar.gz`。
- 超限或量不出来 → 只导文件清单 `manifest.txt`（最多 200 条，按大小降序）。把「读不到」当成「很小」正是会把控制面读爆的那一次。
- **导出失败也要继续销毁**：否则对象存储抖一下就永久占着内存。
- 对象键带 `lease_id`：`sandbox/{user_id}/{lease_id}/{filename}`。同一会话重建多次环境，不带 lease_id 会让后一次导出覆盖前一次。

对象存储未配置时导出静默跳过，只告警。

**产物过期（可选，默认关）**：`SANDBOX_ARTIFACT_RETENTION_DAYS`（默认 `0` = 不下发任何规则，应用不改动既有桶策略）。设为 >0 时，启动期经 `ensure_bucket`（`app/services/storage/s3.py`）只对沙箱产物前缀（`S3_PREFIX/`，默认 `sandbox/`）下发一条固定 id `bennett-sandbox-artifacts` 的桶生命周期过期规则：该前缀下的 `workspace.tar.gz` 与 `manifest.txt` 在创建后 N 天由对象存储自动删除。规则按前缀圈定、绝不覆盖整桶——聊天附件在 `attachments/` 前缀下，不受任何影响；已有他方规则（其他前缀）合并保留，只替换本应用这一条（同前缀的他方过期规则会被取代，避免两条规则管同一批对象）。读不到已有规则（权限不足）或下发被存储拒绝时只记 warning、不阻断启动，本进程内不再重试，此时产物只是不会自动过期、照常留着。过期后 `sandbox_lease.artifact_uri` 行仍在、指向的对象已不存在，「我的电脑」按既有降级语义显示为空列表（`GET /api/sandbox/artifacts` 探测不到对象就跳过该条，不报错）。流程细节见设置表 `SANDBOX_ARTIFACT_RETENTION_DAYS` 一行。

运行中的机器也可以手动触发同一路径：`POST /api/sandbox/export-now` 立即整包导出并落键（`set_artifact_uri` 同时接受活动租约落键，回收时仍是先落键再销毁），面板随即就能下载归档，不必等空闲回收。回收逻辑的导出时机不变，手动导出不改变机器状态。

## 不可用时的降级

| 情形 | 表现 |
| --- | --- |
| `SANDBOX_ENABLED=false` | 四个工具不装配，模型看不到；提示词改写成「本轮没有隔离执行环境……不要假装跑过，也不要编造运行结果」 |
| 沙箱服务不可达 | 工具返回「执行环境暂时不可用，请稍后再试。」，对话其余部分照常 |
| 租约不存在或已回收 | 「执行环境不存在或已回收，请重试；下次执行会自动创建新环境。」 |
| 租约还在建机（`provisioning`，没有 `provider_ref`） | 「执行环境正在启动，请稍后再试。」——与「已回收」分开，因为下一步是等而不是重试重建 |
| 池满 | 「当前执行环境资源已满，请稍后再试。」 |
| 命令超时 | 「命令超时（可调大 timeout_s 或缩小范围）。」 |
| 路径越界 | 「路径不可用：…未执行任何操作；请改用工作目录下的绝对路径重试。」 |
| 没有登录 / 没有会话标识 | 「当前会话没有关联用户（未登录），无法使用执行环境。请直接依据对话内容回答，并说明你没有可用的执行环境。」 |

沙箱工具的失败**永远是返回文案，不抛异常**——工具契约是「永远返回文案，不把异常抛给模型」。

## 相关源码

- `app/services/sandbox/base.py` — provider 契约、截断阈值、超时上限、`owner_tag`
- `app/services/sandbox/lease.py` — 租约状态机、两个时钟、命令审计
- `app/services/sandbox/lease_service.py` — 一次工具调用需要哪几次 lease 写操作
- `app/services/sandbox/reaper.py` — 回收循环与强制销毁入口
- `app/services/sandbox/opensandbox.py` — OpenSandbox 后端实现
- `app/services/sandbox/artifacts.py` — 销毁前的产物导出
- `app/api/sandbox.py` — 心跳 / 状态 / 产物 / 命令历史 / 立即导出 / 活文件列表与下载七个客户端端点
- `app/tools/sandbox.py` — 四个工具的契约与渲染
- `app/runtime/scopes.py` — 沙箱作用域的注入与读取
- `sql/init.sql` — `sandbox_lease` / `sandbox_command` 表与唯一索引
