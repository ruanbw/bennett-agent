---
title: 后台运行与长任务
description: 把单轮对话解绑为可断开续看的后台任务：方案、状态机、事件日志与时钟治理。
---

# 后台运行与长任务

> 状态：**一期最小切片 + 二期三件已实施**（灰度开关默认关，见文末「实施状态」两节；二期其余项未实施）。
> 一句话结论在 §2 末尾：采用「断开续看」（方案 A）——生成与 HTTP 解耦，事件落服务端日志，
> 重连只回放加续看；真正可恢复的 agent 检查点（方案 C）在本机 `pydantic-ai 2.31.1` 上只能
> 做到审批分段边界，不做中途接管。

## 1. 问题定义与非目标

### 1.1 现状：一轮对话就是一次 HTTP 请求

`POST /api/chat`（`app/api/chat.py:279` 的 `chat_stream`）在处理器上下文里**同步**消费
`stream_chat_events()` 生成器并逐帧写 SSE。它的几根硬约束：

- **客户端断开即终止本轮。** `_iterate_with_total_budget()`（`app/services/chat_service.py:244`）
  的注释明说 `CancelledError`（客户端断开）必须原样上抛；`stream_chat_events` 对它的处理
  同样是上抛（`chat_service.py:871`），结算口径记为 `stopped`。关页面、切后台被浏览器回收、
  网络抖动断开，效果相同：本轮作废。
- **单轮总预算 600s。** `TOTAL_STREAM_BUDGET_SECONDS = 600`（`chat_service.py:120`），
  deadline 在流循环开始时定死（`chat_service.py:703`），超了抛 `StreamTimeoutError`。
- **占着在途名额。** 请求进来先占 `inflight_stream_slot()`（`app/api/chat.py:292`，
  `app/services/rate_limit/inflight.py:157`），单账号上限 `CHAT_MAX_INFLIGHT_STREAMS = 3`，
  计数 TTL `INFLIGHT_STREAM_TTL_SECONDS = 900`。名额释放挂在响应对象与生成器两处
  `finally`（`InflightSlotReleaser`，`app/api/chat.py:47`）。
- **上游重试只能整轮重来、且只在没产出事件时。** `MAX_STREAM_ATTEMPTS = 2`
  （`chat_service.py:124`）的前提是 `emitted` 为假：产出过事件再重试会正文重复、
  有副作用的工具跑两次——这条注释（`chat_service.py:766`）是整篇设计的出发点之一。
- **历史由客户端回放。** 服务端不存对话状态，`POST /api/chat` 每次携带完整历史，
  服务端入口限制 `MAX_HISTORY_CHARS = 400_000`、`MAX_HISTORY_MESSAGES = 100`
  （`app/schemas/chat.py:13-14`）。服务端**已有**的持久化只有 sync 镜像
  （`conversation` / `message` 表，`(conversation_id, seq)` 唯一，见 `sql/init.sql:115-131`）、
  `usage_ledger`（每轮一条，`sql/init.sql:243-259`）、`tool_audit`（`sql/init.sql:212-236`）。

### 1.2 哪些任务撞 600s 墙（算术口径）

先立七只时钟，后面所有数值都从这里推。它们互相独立、互不续命（沙箱那四只单命令 / 空闲 / 硬顶 / 心跳在 §5.3 再展开）：

| 时钟 | 值 | 位置 | 语义 |
| --- | --- | --- | --- |
| 单轮总时长 | 600s | `chat_service.TOTAL_STREAM_BUDGET_SECONDS` | 一轮的总体上界，含重试与退避 |
| 上游空闲 | 120s | `settings.model_upstream_timeout`（`app/config/settings.py:447`） | 多久没收到数据就放弃单个上游请求；长流只要在产出就不受它切 |
| 单条沙箱命令 | ≤300s | `MAX_EXEC_TIMEOUT_S`（`app/services/sandbox/base.py:33`） | 模型能给的 `timeout_s` 上限；外层防线 `SANDBOX_TOOL_TIMEOUT_SECONDS = 300 + 60`（`app/tools/__init__.py:39`），`sandbox_reset` 那条是 480s（`:47`），两者都必须小于 600，上界有测试钉住 |
| 沙箱空闲回收 | 600s | `settings.sandbox_idle_seconds`（`settings.py:232`） | `max(心跳, last_activity)` 超过它且没有心跳否决就销毁（`app/services/sandbox/lease.py:296` 的 `find_destroyable`） |
| 沙箱硬 TTL | 14400s（4h） | `settings.sandbox_hard_ttl_seconds`（`settings.py:240`） | 绝对上限，provider 侧 `timeout=hard_ttl`，心跳**不能**否决（`app/services/sandbox/reaper.py:91-99`） |
| 审批回执 TTL | 900s | `settings.approval_token_ttl_seconds`（`settings.py:481`） | 用户挂着审批卡多久内回来还有效；一次性消费（Redis `SET NX` 记 `jti`，见 `app/services/approval_token.py`） |
| 在途名额 TTL | 900s | `INFLIGHT_STREAM_TTL_SECONDS`（`app/services/rate_limit/inflight.py:30`） | 与上同值纯属巧合，语义是「进程被杀后多久能回收计数」，不是续命窗口 |

600s 预算下，三类任务先撞墙（全部是算术下界，不依赖猜测）：

1. **长命令链**：单条 exec 可以合法地吃掉 300s（`MAX_EXEC_TIMEOUT_S` 的注释就写了是为
   「容得下 `npm install` / 跑一次测试」取的 300，`base.py:31-32`）。`npm install`（≈300s）
   → 模型读输出再决策 → `npm run build`（≈300s），**仅这两条就饱和 600s**，
   还没算中间的模型往返（每次往返的 prompt 随历史增长）。真实链路 `install → build → test`
   三段必然超。
2. **多步 agent 循环**：一轮 = N 次「模型请求 + 工具调用」。每步模型请求至少有首字延迟与
   解码时间、工具至少有网络往返；10 步 × 每步 60s 是常态区间（长思考模型单步可达上百秒，
   上游空闲上限就是 120s）。步数没有硬性总上限挡在 600s 之前——预算是唯一刹车，
   刹车一踩整轮以 `StreamTimeoutError` 收尾（`chat_service.py:875-885`），已执行的工具
   副作用不回滚、未完成的任务无人接续。
3. **慢上游叠加重试**：重试一次就要重打一遍全量 prompt（`chat_service.py:895` 注释点明
   这是一次额外计费），退避与路由切换都吃同一份 600s（`:897`）。上游在 120s 空闲线上反复
   挣扎的轮次，预算先耗尽在等待上。

**量化缺口（未决，见 §10 Q1）**：仓库里没有服务端持有的「每轮 turn_ms / 步数分布」数据——
`UsageTiming.turn_ms` 只随事件下发客户端（`app/schemas/events.py:74-86`），`usage_ledger`
只落 token 不落耗时。所以「600s 以下任务占比」无法从现有数据回答；上面的三类是按时钟
算术划的下界，不是实测分布。定 §5 的新总时限之前应先补这一维统计或直接按算术上限设计。

### 1.3 非目标

明确不做（写在这里是为了防止实施时顺手扩范围）：

- **不做定时任务 / 工作流编排。** 没有 cron、没有多任务 DAG、没有任务间依赖。
  一个 run 就是「一轮对话被拉长后的形态」。
- **不做跨进程重启恢复在途执行流。** 断点续跑的粒度只到**分段边界**（见 §2.3 的定义：
  一个 segment 结束、下一个 segment 开始之间）。进程在 segment 中途死亡，该 segment
  的运行态不可恢复，run 标记失败（§5.5）。不假装能从中间状态续跑。
- **不支持中途接管修改。** run 跑起来之后不接受「改 prompt」「插一句话 steering」。
  重连只能看（事件回放 + 续看），审批决定是唯一的中途输入（且只在分段边界，§4.4）。
- **不突破沙箱硬 TTL。** run 的总时限再大，沙箱机器到 `hard_expires_at` 照样拆
  （§5.2）；run 不能延长机器的寿命。
- **不改现行 `/api/chat` 的形状与老客户端路径。** 后台 run 是并存的新服务端能力，
  用设置开关灰度（§4.1），不原地升级到可能让老客户端解析失败。
- **不在第一期解决 sync 长轮询的多 worker 唤醒问题。** 同源、但分开演进（§6.3）。

## 2. 方案选型

### 2.1 三案对照

| | A. 断开续看（生成与 HTTP 解耦） | B. 客户端重发（现状） | C. 可恢复的 agent 检查点 |
| --- | --- | --- | --- |
| 生成在哪跑 | 服务端 detached 任务，HTTP 只是个订阅者 | 客户端那条 SSE 连接上 | 服务端，但声称能在任意点冻结/恢复执行流 |
| 断开后 | 任务继续跑，事件进日志；重连按游标回放 + 续看 | `CancelledError` 上抛，本轮终止（`chat_service.py:251`） | 期望从冻结点继续 |
| 600s 墙 | 换成 run 级总时限（§5.2），segment 内仍是流式预算参数 | 600s 原地不动，或调大（但沙箱四只时钟照样在，见 §5） | 理论上可无限续，但见能力边界 |
| 恢复粒度 | segment 边界（审批停顿点 / 轮次终点） | 无（重发整轮） | 声称任意点，实际见 §2.3 |
| 工具副作用 | 只跑一遍；重连不重放生成、只重放事件日志 | **重跑一遍**（见 §2.2） | 取决于冻结点选取，落在工具执行中途则同 B |
| 新基建 | run 表 + 事件日志（Redis）+ detached 任务 + 跟随端点 | 无 | 序列化整条执行流（本机版本不存在这层，§2.3） |

### 2.2 为什么 B（现状）在长任务上不可靠

现状的「恢复」手段是用户手动重新提问，或者客户端拿已落库的部分内容重发一轮。
它的结构性问题是**工具副作用重跑**：

- 服务端自己已经把这一刀写进代码：重试的前提是「产出过事件就不能再来一遍」，
  理由原文是「否则正文重复、有副作用的工具跑两次」（`chat_service.py:766`，
  `MAX_STREAM_ATTEMPTS` 注释在 `:122-124`）。这个约束在「一次 HTTP 请求内」靠 `emitted`
  标志守住；一旦这轮被断开终止、用户重新提问，`emitted` 归零，整轮从头开始，
  刚才已经 `sandbox_write_file` 写了一半的文件、已经 `sandbox_exec` 装了一半的依赖，
  模型看到的是「新一轮、没有上文细节」（历史里只有客户端落库的部分正文，
  `saveProgress` 的半截内容，见 `client-frontend/src/lib/chat-persistence.ts:44-52`），
  会重新规划、重跑——文件被二次写入、`npm install` 在半成品 `node_modules` 上再跑。
- 调大 600s 不是 B 的修复：单命令上限 300s（`base.py:33`）是 provider 级硬顶，
  调大总预算只放行「更多步」，断开仍旧整轮作废；且客户端断开时容器里的进程
  并**不会**随协程取消而停（`base.py:18-19` 明说取消协程后容器进程还在跑、
  下一次 exec 会和它抢 workspace），重发一轮就是和上轮没死透的进程抢同一台机器。

### 2.3 C 的能力边界（以本机 pydantic-ai 2.31.1 实际 API 为准）

依据：在 worktree 里 `uv run python` 对本机安装的 `pydantic-ai 2.31.1`
（`pyproject.toml:20` 声明 `pydantic-ai>=2.31.1`，`uv.lock` 锁 2.31.1）实测签名与源码。
先说能序列化的（都实测了往返）：

- **消息序列可序列化**：`pydantic_ai.messages.ModelMessagesTypeAdapter.dump_json()` /
  `validate_json()` 对 `ModelRequest` / `ModelResponse` 往返成功；
  `AgentRunResult.all_messages_json()` / `new_messages_json()` 返回 JSON bytes。
  消息里有现成的中断标记：`ModelRequestState = Literal['complete', 'interrupted']`，
  `ModelResponseState = Literal['complete', 'incomplete', 'suspended', 'interrupted']`。
- **工具停顿点可恢复（这正是本仓审批在用的机制）**：`DeferredToolRequests`（字段
  `calls` / `approvals` / `metadata`）作为一轮的输出类型，
  下一轮用 `DeferredToolResults` 以相同 tool_call_id 续跑。
  `Agent.run()` / `run_stream_events()` 的签名里也带 `run_id`、`conversation_id`、
  `deferred_tool_results`、`cancellation_token` 入参。
- **取消有现成句柄**：`CancellationToken`（进程内对象，`cancel()` / `cancelled`），
  `AgentRunEvents`（`run_stream_events` 的返回值类型）带 `cancel()` 方法；
  句柄直接在 run_stream_events 的 docstring 里被点名（「The handle can cancel the
  whole run」「Must be used as an async context manager so the background run task
  is deterministically cleaned up when the consumer stops iterating early」）。

再说**不能**序列化的（这决定了 C 的天花板）：

- **执行中的流上下文整体不可序列化。** `run_stream_events` 的 docstring 写明后台任务在
  「第一次迭代时」才启动、且必须用 async context manager 包住才能确定性清理——
  这是一个活在单个事件循环里的 `asyncio` 任务加 httpx/OpenAI 流式连接，
  没有任何公开 API 把它冻成 bytes 再在另一个进程里解冻。本机核对的 `run` /
  `run_stream_events` 全签名里**没有 pause / resume 入参**。
- **工具执行中途不可恢复。** 沙箱 exec 正 await 在 provider 上时冻结点落不下来；
  强行取消只杀协程、容器进程还在跑（`base.py:18-19`）。`state='interrupted'` 的
  语义是「这一轮到此为止、把残缺应答记成中断应答」（本机包内
  `pydantic_ai/messages.py` 里 `INTERRUPTED_TOOL_RETURN_CONTENT` 的注释），不是「从这句继续」。
- **本仓注入的运行态全是进程内的。** 一轮流开始前打开的四个上下文
  （`app/services/chat_service.py:754-762` 的 `cache_scope`、`sandbox_scope`、
  `tool_audit_scope` 都是 `ContextVar`，定义在 `app/runtime/scopes.py:19-88`；
  `collect_fallbacks()` / `collect_tool_failures()` 是进程内收集器；
  `TurnTimer` 是内存计时器）——这些和 `AgentRunDeps`（`frozen dataclass`，
  权限集合可重建）一样，都只能在新 segment 启动时重新注入，不能随检查点迁移。

结论：C 在本机版本上**只在分段边界成立**——即一轮正常结束、或 `DeferredToolRequests`
停顿（审批）这两处。这正是现状的审批两段式已经在用、且靠**客户端回放历史**实现的东西
（见 [权限与审批](./permissions.md)）。把检查点下沉到服务端存储消息 bytes，
省掉的是客户端回放，不是新增了恢复能力；中途冻流需要框架层支持，本机版本没有。

### 2.4 推荐：A（断开续看），C 的分段边界序列化留作后续期

**推荐方案 A：生成从 HTTP 请求上解绑，服务端起 detached 任务继续跑，事件按 seq 落日志，
客户端断开/刷新/换设备后按游标回放并续看；不支持中途接管修改。** 核心理由三条：

1. 它直接解决 B 的两个病根（断开整轮作废、副作用重跑），且不需要框架不存在的能力：
   detached 任务就是把 `stream_chat_events()` 的消费方从「SSE 响应」换成「后台任务」，
   编排、预算、审批闸门、异常隔离全部原样复用。
2. 它和现有数据底座同向：会话/消息已经是服务端权威镜像（sync），
   `usage_ledger` / `tool_audit` 已经是「每轮落一行」的服务端账本，
   run 表与事件日志是这条线的自然延伸，不是另起炉灶。
3. C 的真实部分（分段边界的消息序列化）可以以后叠加（§8 第四期），
   届时省的是客户端回放流量与跨设备审批续跑的形状；现在先上 A，
   不必为一个本机版本不支持的冻流能力等框架。

术语约定（下文都按这个用）：

- **run**：一次后台任务的完整生命周期（一轮可能被拉长的对话），由后述 `chat_run` 一行表示。
- **segment**：run 内部的一次 `stream_chat_events()` 调用。审批停顿（`DeferredToolRequests`）
  是 segment 的正常终点，一个 run 可以有多个 segment 串联，事件 seq 在 run 内连续递增、
  不因 segment 切换重置。

## 3. 数据模型

### 3.1 run 记录：新表 `chat_run`，Postgres 权威

新表（进 `sql/init.sql`，列与 `app/db/models/` 下新模型逐字一致，老规矩见
[数据模型](./data-model.md)）：

| 列 | 形状 | 说明 |
| --- | --- | --- |
| `id` | UUID 主键，服务端 `uuid4` 生成 | 与 pydantic-ai 的 `run_id` 入参是两回事（那个是框架内标识）；本表 id 是对外寻址键，生成与命名见 §9 |
| `user_id` | UUID FK → `"user"`，`ON DELETE CASCADE` | 归属判据，所有读写都带它（与 `message.user_id` 冗余列同理） |
| `conversation_id` | VARCHAR(64) 可空 | 客户端 `session_id`（`sess_<...>`）。可空是因为现行请求不强制带会话：不带时 run 照样跑，只是 §3.4 的服务端落消息路径对它不可用 |
| `state` | VARCHAR(16) + CHECK | 取值见 §3.2 |
| `segment_no` | INTEGER | 已启动的 segment 序号，从 1 起 |
| `last_seq` | BIGINT | 最后一个已落日志事件的 seq（0 = 无事件），`§3.3` 的写回点 |
| `model` | VARCHAR(255) | 启动时解析出的模型路由键（存键名，不存目标/密钥；续 segment 时重新解析 snapshot） |
| `client_message_id` | VARCHAR(64) 可空 | 客户端那条助手消息的 id（§7 恢复入口靠它对齐落库行），服务端只存不用做寻址 |
| `deadline_at` | TIMESTAMPTZ | run 级硬 deadline（§5.2 算出后写入），executor 每个事件循环复核 |
| `cancel_requested_at` | TIMESTAMPTZ 可空 | 取消请求时刻，非空即「已请求、未必已生效」（§4.3） |
| `worker_id` | VARCHAR(64) 可空 | 当前 segment 所在进程的实例 id（仅供记录，不是路由键；判「worker 死了」的存活另靠 Redis 存活键，§6） |
| `error_code` | VARCHAR(32) 可空 | 终态失败的类别短语（如 `timeout`、`worker_lost`、`approval_expired`），只存类别不存原文（与 `StreamError.code` 同纪律，`app/schemas/events.py:163-172`） |
| `created_at` / `updated_at` / `finished_at` | TIMESTAMPTZ | 服务端时刻；`updated_at` 每次状态迁移与 `last_seq` 写回时刷新 |

索引：`(user_id, created_at DESC)` 供「我的在途 run」列表；
部分唯一索引限并发（§5.1）：

```sql
CREATE UNIQUE INDEX ux_chat_run_one_active_per_user
    ON chat_run (user_id)
    WHERE state IN ('queued', 'running', 'waiting_approval', 'paused');
```

与沙箱租约的 `ux_sandbox_lease_one_per_user`（`sql/init.sql:181-183`）同型：
并发上限靠数据库谓词兜底，不靠「先查后写」。

有意克制的一列缺席：请求原文（历史、`ChatRequest` 整包）**不进 run 表**。
segment 启动瞬间历史在内存里（任务闭包持有），进程死了就丢——这是 §1.3「不恢复在途流」
的直接后果，也是隐私面最小的落法。第四期若做服务端检查点续跑再单独立项评审（§8）。

### 3.2 状态机与合法迁移

迁移只能用条件 `UPDATE ... WHERE state = <期望值>` 一条语句完成
（`app/services/sandbox/lease.py:535` 的 `mark_destroying` 是现成先例：
CAS 抢占、先读后写在并发下必错）。合法迁移表：

| 从 | 到 | 触发 | 说明 |
| --- | --- | --- | --- |
| `queued` | `running` | worker 领 segment（§6） | CAS 是「只有一个生产者」的保证点 |
| `queued` | `cancelled` | 用户在启动后立刻取消 | 不起 segment |
| `running` | `waiting_approval` | segment 以 `DeferredToolRequests` 正常结束并发出 `approval_required` 事件 | 先落事件再迁移，迁移失败（已被取消）则不续 |
| `running` | `completed` | segment 以正常终态（`done`）结束 | 终态 |
| `running` | `failed` | segment 级错误（上游终败、超时、worker 丢失被清扫判定，§5.5） | 终态；`error_code` 记类别 |
| `running` | `cancelled` | 取消在 segment 中途生效，流被 `cancel()` 中断并收尾 | 终态；事件日志尾部补一条 `interrupted` 类事件（§4.3 的时序） |
| `running` | `paused` | 仅后续期：cancel-at-boundary（停止键在工具执行中按下）等到 segment 边界才生效、且不是审批边界 | 一、二期不产生此迁移（见下注） |
| `waiting_approval` | `running` | owner 递交决定、回执验签并一次性消费通过（§4.4） | 新 segment，`segment_no + 1` |
| `waiting_approval` | `paused` | 审批回执过期（900s）且无人递交决定，由清扫转入 | 一期实现此迁移；只表示「停在边界、无活任务」，不表示能自动续 |
| `waiting_approval` | `cancelled` | owner 取消 | 无活任务，直接迁移 |
| `paused` | `running` | 第四期才允许（边界检查点续跑） | 一期此迁移不存在：`paused` 只能等其续跑能力上线或被取消/过期 |
| `paused` | `cancelled` / `failed` | owner 取消 / 恢复窗口过期清扫 | 终态 |
| `completed` / `failed` / `cancelled` | — | — | 终态，无出边；重复请求命中终态直接回当前快照（幂等） |

关于 `paused` 的定位（重要，先讲清再实现）：中途找一个「安全暂停点」在本机框架上不存在
（§2.3，流中途只有 `cancel()`，断点即中断）。所以 `paused` 在本设计里只表示
**无活任务、停在分段边界**的两种情形上：审批过期、以及后续期的主动暂停。
任何「跑着跑着按暂停、原地冻住」的语义都不成立，一期不实现
`running → paused` 与 `paused → running` 两条边
（`waiting_approval → paused` 是过期清扫的落点，一期实现），
schema 里先把取值放进 CHECK（反正改表不维护增量迁移，多一个枚举值零成本）。

### 3.3 事件日志：Redis List 热存，seq 即下标

事件就是现行 `ChatEvent` 本体（`app/schemas/events.py:176-189` 的判别联合，
经 `to_sse_frame` 同款 `model_dump_json()` 序列化，`app/api/chat.py:167-171`）。
存储建议：

- **Redis List**，键 `{redis_key_prefix}:chat_run:{run_id}:events`（前缀风格与
  `app/services/rate_limit/inflight.py:53-54` 的 `_key()` 同源）。
  一次事件 = 一次 `RPUSH`，元素是事件 JSON 原文；**seq 从 1 起，等于 List 下标 +1**
  （`LRANGE key (after_seq) -1` 即「seq 大于 after_seq 的部分」，seq=0 是「什么都没见过」的游标）。
- **单生产者写**：一个 segment 同一时刻只有一个 executor 任务（§3.2 的 CAS 保证），
  seq 分配不需要发号器；executor 把 `last_seq` 顺手写回 `chat_run` 行
  （与事件 append 同一个循环里，每批事件后一次短命 session），
  这样快照端点不必读 Redis 就能答「到第几条了」。
- **为什么不逐事件落库**：`content` / `thinking` 是按上游分片逐条产出的增量
  （`ContentDelta` / `ThinkingDelta`，`events.py:10-20`），长回答可达数千条；
  逐条写 Postgres 是纯写放大且要管 seq 分配事务。
  DB 只需要 run 行。Redis 挂了或被淘汰导致日志丢失的处置在 §4.2（410）与 §6.4。
- **是否合并增量**：`content`/`thinking` 逐片落 List 有条数膨胀问题（长回答上万条），
  但合并（攒 200ms 再落一条聚合 delta）会改变事件流形状、重连回放要与实时流一致。
  一期接受逐片落，靠保留期与单 run 体积上限控制（上限值见 §10 Q5）；
  若条数成为实测问题，二期再在 executor 侧做 100~200ms 的增量合并
  （语义等价，前端 reducer 只认 delta 累加）。
- **保留期**：键的 TTL 在 run 进入终态后重置为保留窗口（建议默认 24h，§10 Q5 未决），
  活跃期间每次 RPUSH 顺带 `EXPIRE` 到「deadline + 保留窗口」防中途过期。
  到期删除与 `approval:used:*` 键同为 Redis 自然过期，不需要 GC 循环。
  注意与 §9 的隐私窗配合：保留期就是事件原文在服务端的存活期。
- **尾部唤醒**：follower 需要「有新事件」的提示。一期用 List 长度轮询
  （follower 每 250~500ms `LLEN` 比对，§4.2），不引入 pub/sub——
  与 `sync_notifier` 的教训正好互补：通知只是提示，事实永远按 seq 读 List，
  丢一条提示最坏延迟一个轮询周期，不丢事件。

### 3.4 终态消息如何进 sync 通道：一期先不写，三期再评估代写

现状客户端是终态消息的唯一作者：`saveFinal`（`chat-persistence.ts:61-71`）落 IndexedDB
后 `requestPush()` 推 sync；`saveProgress` 只落本地不上传（`:68` 注释明说）。
sync 服务端写入的规则（`sync_counter.version` 发号、`conversation.seq_counter`
发 seq、`client_rev` 拒绝旧重放）全在 `app/services/sync_service.py:514` 的 `push()` 一处单写。

**一期决定：服务端不直接写 `message` 行。** 终态仍由发起客户端经现行通道落库推送，
服务端只写 run 行与事件日志。理由：

- 服务端代写必须自建 payload：客户端的 `RunState → MessageRecord` 映射
  （`runFields()`，`chat-persistence.ts:19-42`：通知剥离、partOrder、审批字段、
  `stopped`/`incomplete` 结算）是单点实现，服务端再写一份就是两个作者写同一行，
  字段漂移迟早发生。
- `client_rev` 的归属是个死结：行修订号由客户端 Dexie 表级 hook 在写入时盖
  （`client-frontend/src/db/index.ts:128-141`），服务端代写时发不出正确号。
  现行冲突规则是「`client_rev` 更大者胜、同号内容不同按内容应用并告警」
  （`sync_service.py:681-690`）——服务端若以 `client_rev=0` 占位，客户端后来推送
  同 id 消息能覆盖（号更大），规则自洽但要求服务端 payload 与客户端可能推送的行
  在语义上可互相覆盖，这个等价性本身就是一大块工作。

代价写明：一期里**发起设备不回来，别的设备就看不到这条终态消息**（run 在服务端
完成了、事件日志可回放，但 sync 镜像里没有这行）。发起设备回来后按 §7 的恢复入口
重连拉事件、自己拼成消息落库推送，链路补齐。

**后续期候选（§8 第三期，需单独 spike，§10 Q2）**：服务端在 run 终态时按现行协议代写 `message` 行：
在 `push` 同款事务里取 `version` 与 `seq`（`_SeqBlocks` 的块发号逻辑在
`sync_service.py:211-248`，可复用不用重造），`client_rev` 写 0，payload 由服务端
事件重放 reducer 生成（要求把客户端 reducer 的语义移植为服务端纯函数，并有测试钉住
「同一事件序列两端拼出同一 payload」）。裁决规则不新造：服务端行与客户端后推行同 id
相遇时，靠既有「号大者胜、同号看内容」规则收敛，发起设备的那行是权威（它才是
`saveFinal` 的作者），服务端行只是「发起者还没回来时的占位镜像」。

回放与服务端副本不一致时（不论哪期）裁决只有一条：**消息以 sync 通道
（`client_rev` 与 `version`）为准，事件日志永远不是历史来源**。下一轮对话的历史一律走客户端回放的
synced 消息（现行 `loadContextMessages`），事件日志只服务「看这轮发生了什么」。
这条是刻意的：两个真相源喂模型是上下文漂移的温床。

## 4. API 形状

六个端点（目标形状，分期挂载见 §8），新文件 `app/api/chat_runs.py`
（装配进 `app/server.py` 的 router 列表），共用现有鉴权与限流依赖。
形状先给表，细节跟在后面：

| 方法 | 路径 | 认证 | 说明 |
| --- | --- | --- | --- |
| POST | `/api/chat/runs` | Cookie | 发起 run，202 + `{run_id, state, last_seq}`；body 是现行 `ChatRequest` 全量（`app/schemas/chat.py`），行为与 `/api/chat` 同校验同前置检查 |
| GET | `/api/chat/runs/{run_id}` | Cookie（owner） | 快照：`{state, segment_no, last_seq, error_code, deadline_at, cancel_requested}` |
| GET | `/api/chat/runs?state=active` | Cookie | 自己的在途 run 列表（§7 刷新恢复入口），只回 `queued/running/waiting_approval/paused` |
| GET | `/api/chat/runs/{run_id}/events?after_seq=N` | Cookie（owner） | SSE 跟随：先回放 `seq > N`，再续看；游标过期 410 |
| POST | `/api/chat/runs/{run_id}/cancel` | Cookie（owner） | 请求取消（§4.3），202 + 快照 |
| POST | `/api/chat/runs/{run_id}/approvals` | Cookie（owner） | 递交审批决定并续 segment（§4.4），202 + 快照，失败按现行回执错误语义回 4xx |

### 4.1 发起：新端点并存，不原地升级 `/api/chat`

决定新端点并存、灰度开关控制。原地升级（首帧带 `run_id` 再继续流）否决的理由：

- 现行客户端对 SSE 事件按 `type` 判别全集（`app/schemas/events.py:176-189`），
  加一帧新类型要么被默默吞掉、要么炸；且 `chat_stream` 的前置拒绝
  （月度预算 429 `app/api/chat.py:127-164`、模型解析 400/503 `:174-195`）发生在
  响应头之前，升级后拒绝形态要全体重新定义。
- 灰度需要一个能整体关掉的开关：新端点用设置 `background_runs_enabled`
  （默认关）与 capabilities 快照里加一个布尔位（`app/api/capabilities.py` 是现有能力面），
  老客户端零感知，关掉开关只影响新端点 404，不影响对话主路。

发起处理顺序与现行 `chat_stream` 对齐，但名额语义不同（§5.1）：
`enforce_chat_rate_limit` 依赖 → `enforce_monthly_token_budget()` →
`resolve_request_model()` / `validate_reasoning_effort()` →
在短命 session 里插入 `chat_run` 行（`state=queued`，唯一索引挡并发超限，
撞索引回 409）→ **同请求内 spawn segment 任务并把状态迁到 `running`**
（或把行留 `queued` 交给同进程的领取循环，§6.1 二选一，实现期定，
一期倾向 spawn 后 CAS，理由见 §6）→ 返回 202 JSON（**不是** SSE：
发起响应不流式，客户端拿 `run_id` 后自己开 events 流跟随）。

模型 snapshot 只在启动这一刻用：run 行存模型路由键；工具权限意图
（`permissions` 快照）与 sandbox/cache 作用域在 segment 启动时由 executor 重新构造
（domain 规则与现行「每轮开始时解析一次权限」一致，`chat_service.py:692-694`）。
注意已发出去的高权限剥离依赖 step-up grant 的逐轮重查
（`has_step_up_grant`，`chat_service.py:682-688`）：续 segment 时同样重查，
不沿用首个 segment 的判定——已批准的工具在第二个 segment 里仍要过闸门与当时的授权。

### 4.2 重连续看：游标语义与「不重不丢」

- **游标是 `after_seq` = 客户端已见的最大 seq**（不是下一条）。换设备从 0 起 = 全量回放：
  前端已有的 `applyEvent` reducer（`client-frontend/src/lib/chat-store.ts`）能直接吃回放重建 UI，
  与实时流走同一条路（事件类型与形状不变是这里的前提）。
- **保证的形状**：服务端**只追加不改写** List 已有元素；跟随端点先取一遍
  `last_seq` 基线再按 seq 拉、进入续看循环（避免「读完到订阅之间漏一条」——这正是
  `app/services/sync_notifier.py:38-41` 为 sync 长轮询写明的坑，
  `subscribe` 必须在查版本号之前；这里对应的做法是：先取 `LLEN` 基线、再进续看循环、
  每轮都以 `after_seq` 为唯一事实，通知（轮询到的长度变化）只作唤醒提示）。
- **实时性 vs 简单**：一期 follower 用轮询 List 长度（建议 250ms 起步、终态即停）。
  长任务的事件密度低（工具间隔以秒计），250ms 延迟不可感；换 Redis pub/sub 的收益
  是毫秒级延迟，成本是订阅生命周期管理，二期再说（§10 Q8）。
- **游标过期（410）**：键不存在或 `after_seq` 大于当前 List 长度（run 刚被清理）、
  或保留期已过 → `410` + `code=run_events_expired`。形状照 sync 的
  `410 resync_required` 先例（`app/services/sync_service.py` 的 `pull`，游标落后于
  `purged_before` 时整库重拉）：客户端对 410 的动作是「放弃事件回放，
  改读 run 快照 + sync 拉终态消息」，不重试同一个游标。
- **重复投递的容忍**：`after_seq` 语义保证不重；但 reconnect 时客户端若给小了游标，
  服务端会重放已见区间——前端 reducer 对增量类事件（`content` delta）不幂等。
  约定 follower 端以 `seq <= last_seen_seq` 直接丢弃（seq 随每帧下发，
  SSE 帧带 `id: <seq>`），这是客户端一行的事，不把幂等责任推给协议。

### 4.3 取消：谁能取消、怎么跨进程传达

- **权限**：仅 run 的 owner（§9）。管理端一期不开取消口（未决 Q6）；
  封号是现成替代路径（`destroy_leases_for_user` 已覆盖拆沙箱，
  `app/services/sandbox/reaper.py:206-219`）。
- **传达**：两层。
  1. **权威层（DB）**：`POST .../cancel` 在短命 session 里条件更新
     `cancel_requested_at`（仅当行处于非终态），提交后唤醒——与 sync 的
     「提交之后再唤醒」同序（`sync_service.py:746-748`）。
  2. **提示层（Redis）**：提交后写键 `{prefix}:chat_run:{run_id}:cancel` = `"1"`，
     TTL 取到 run deadline。executor 在消费事件的循环里每轮先查这个键。
- **executor 如何响应**：executor 每消费一条事件前检查取消标志，并在
  `await anext` 上套一层分片等待（片长 ≤2s）以便工具执行期间也能探到标志
  （分片等待必须把取下一事件的任务 shield 起来反复 `wait`，不能反复
  `wait_for(anext)`——后者超时即取消该 `anext`、把生成器关掉，现行
  `_iterate_with_total_budget` 正是拿这个语义当总超时用的，`chat_service.py:262`）；
  探到后调 `CancellationToken.cancel()`（本机 2.31.1 在 `run_stream_events` 签名里
  的现成入参，§2.3）中断 agent 流。**前提**：`stream_chat_events` 现在内部自己调
  `agent.run_stream_events(...)` 且不传 token（`chat_service.py:789-796`），
  取消功能上线（二期）前必须给该函数加一个可选的 `cancellation_token` 参数透传
  （默认值保持现行路径不变）；一期 executor 的分片等待只用来刷存活键与核对 deadline。
- **取消不等于立刻停**：agent 被中断后，正在跑的沙箱命令进程不随协程消失
  （`base.py:18-19`），segment 要等工具层收尾（最坏等到该命令 300s 超时）才发出终态。
  这段时间快照里 `state` 仍是 `running`、`cancel_requested=true`，UI 显示「正在取消」
  （与沙箱租约进 `destroying` 中间态同一种诚实）。取消请求本身 202 立即回，不等停完。
- **进程若不等 executor**：worker 死了、标志没人消费，清扫器按 §5.5 把 run 判 `failed`
  而不是假装 `cancelled`——取消是意图，终态要诚实。

### 4.4 审批在后台 run 里：保留两段式，停在分段边界

决定：**不发明 run 内阻塞等待**，沿用现行两段式，只是两段的载体从
「两次 HTTP 请求」变成「同一 run 的两个 segment」。

- run 撞到未授权工具时，行为与现行逐字一致：闸门在
  `ApprovalGate.before_tool_execute` 抛 `ApprovalRequired`
  （`app/runtime/approval.py:189`），当前 segment 以 `DeferredToolRequests` 结束，
  executor 先发 `usage`、再发 `approval_required`（顺序与 `chat_service.py:846-861`
  相同，含 `approval_token` 与待批的参数快照），然后把 run 迁到 `waiting_approval`。
- owner 在任意客户端点决定后调 `POST .../approvals`
  （body 带 `messages` 回放、`approvals`、`approval_token`、`permissions`，
  与现行续跑请求同字段）：
  服务端先以条件更新抢迁移 `waiting_approval → running`（抢不到回 409 并附当前快照，
  别的设备刚批过的局面），随后以与现行续跑**完全同一套**的校验续跑：
  `verify_approvals`（`app/services/approval_token.py`，绑 user + session +
  「id、工具名、规范化入参」三元组、900s TTL、Redis 一次性消费 `jti`、Redis 不可用
  失败关闭——[权限与审批](./permissions.md) 里整套语义一字不改），
  历史形状与决定组装走现行 `build_resume_results_for`（缺决定按拒绝）。
  历史本体仍由客户端在决定请求里回放（现行 `loadContextMessages` 的约定不变），
  服务端在分段边界不另存历史。
- **与 900s 的关系，一期保持 900s 不动**：回执过期 = 验签失败回 422（可重试错误），
  run 不自动终止——停在 `waiting_approval` 等清扫窗口（见下）转 `paused`，
  用户的出路与现行相同：重新审批（客户端用已落库的待批记录重发一轮两段式，
  或后续期重签，§10 Q3）。「过期即自动拒绝并继续」不在一期：自动拒绝等于替用户做决定，
  与现行「缺失的决定一律按拒绝、但要明确告诉模型是用户拒绝」的口径冲突
  （[权限与审批](./permissions.md) 的失败关闭表）。
- **沙箱时钟在等待期**：等待期间没有命令在跑、`last_activity` 不会刷新，
  空闲回收（600s）会先于回执 TTL（900s）到期。处置定在 §5.3：
  回收扫描排除「有在途 run 的用户」的租约（硬 TTL 除外），
  等待期占机上限就是回执窗口本身（900s），有界。
- **为什么不用 run 内阻塞等待**：pydantic-ai 的审批出口设计成「抛异常 → 本轮以
  `DeferredToolRequests` 结束」（`app/runtime/approval.py:9` 的注释明说服务端无状态且
  SSE 单向所以不阻塞）。改成「工具里 await 一个 Redis 决定」等于在框架的
  capability 里另造一个等待协议：绕开回执的一次性消费、把 worker 任务与三把
  `ContextVar` 作用域长时间钉住、进程重启即全损。分段边界方案什么都不绕，
  还白得跨进程存活（§6.2）。

## 5. 资源与时钟治理

### 5.1 并发上限：每用户一个在途 run，与在途流名额分开算

- **在途 run 每用户 1 个**（设置 `background_run_max_active_per_user`，默认 1）。
  依据不是保守主义，是沙箱结构：`sandbox_max_per_user` 默认 1
  （`settings.py:253-260`），一个用户就一台机器、一个 workspace；
  两个 run 在同一 workspace 并发 exec，命令互相覆盖任务假设
  （`sandbox_command.seq` 是按租约排的，两个任务的命令交错落盘，排查与续跑都没法对齐）。
  计数含 `waiting_approval` 与 `paused`（一律占名额；前者还占机），
  落法是 §3.1 的部分唯一索引——撞索引回 409，`Retry-After` 给当前 run 的预计剩余（deadline 减 now，粗略即可）。
- **与在途流名额的关系**：发起 run **不占** `inflight_stream_slot`
  （它的生成不挂在 HTTP 上，占名额只会让「发了个 run 然后关页」把自己的 3 条流名额锁死）。
  防绕过额度的手段是把 run 本身限死到 1：单用户全部生成并发仍是
  「3 条交互流 + 1 个后台 run」，且 run 的 segment 不走名额、走唯一索引，
  两套计数不互通（在途计数在 Redis、run 计数在 PG，各自权威，§6.4 谈 Redis 不可用时 run 还在不在）。
- **follow 连接不计名额**：看客连接（events SSE）与生成无关，
  但要防一个 run 被开几十条跟随连接吃连接池——单 run 跟随连接数设上限
  （建议 3，设置可调，超了回 429「观看连接过多」），未决值见 §10 Q5。
- **全局上限**：沙箱侧已有 `sandbox_max_concurrent` 默认 12（`settings.py:261-265`）挡机器数；
  run 侧一期不再叠加全局数，靠每用户 1 个 + 机器上限约束（纯聊天 run 不占机器的上限是缺口，记 §10 Q5）。

### 5.2 总时限：600s → run deadline，沙箱 4h 真天花板

- 设置 `background_run_max_seconds`：**建议默认值 3600（1h）**，启动时算一次
  `deadline_at = created_at + 该值` 写进 run 行。依据：3600 是现行 600 的 6 倍，
  按 §1.2 的算术相当于 12 条满额 300s 命令、或数十步常规工具步；
  取 4h（沙箱硬 TTL 的满格）当默认值等于默认允许一个 run 钉住一台机器 4 小时，
  与 `sandbox_max_concurrent=12` 的池容量明显不成比例。3600 是建议值不是物理量，
  §10 Q1 需要 turn 分布数据来校准，改默认值只是改设置与 run 行计算点，不动结构。
- **沙箱真天花板点名**：`sandbox_hard_ttl_seconds` 默认 14400，
  provider 建机时直接用它当超时（`app/services/sandbox/opensandbox.py:255`），
  到点无论有没有心跳都销毁且回收循环不让它被否决（`reaper.py:91-99`）。
  所以 run 的有效时限是双 cap：
  `min(deadline_at, lease.hard_expires_at)`——但后者启动时不知道（租约可能在 run 前就建好、
  也可能第一个工具调用时才建）。实现约定：executor 在 segment 启动时、以及每消费一条事件后，
  顺带读一次当前活跃租约（`get_active_lease(user_id=...)`，与工具层同口径），
  把 `hard_expires_at` 与 `deadline_at` 取小写回（仍是同一列，取小后单调不增，永不向后放宽）；
  工具层内部不需要新钩子。
  机器先于 run 到期时，工具层走既有降级（`SandboxNotFound` 被 `app/runtime/guard.py`
  降级成失败结果回灌模型），模型自己决定继续还是收尾——run 不因此假装重启机器。
- **segment 内预算参数化**：`_iterate_with_total_budget` 的预算来源现在是模块常量
  （`chat_service.py:703` 的 `deadline = loop.time() + TOTAL_STREAM_BUDGET_SECONDS`）。
  后台路径必须把「剩余 run 时限」当参数传进 `stream_chat_events`，
  否则 segment 内还会撞 600s 墙（一整轮多步任务是一个 segment，§2.4 术语）。
  实现点：`stream_chat_events(..., total_budget_seconds: float | None)`，
  `None` 时沿用模块常量（现行路径不变）；后台传 `deadline_at - now`。
  触发时走的仍是 `StreamTimeoutError` → `error` 事件路径（`chat_service.py:875-885`），
  executor 据此把 run 判 `failed` + `error_code=timeout`。

### 5.3 心跳与续命职责：谁在保护这台沙箱

现状续命链是客户端的：页面每 30s（`settings.sandbox_heartbeat_seconds:248`）
打 `POST /api/sandbox/heartbeat`，端点只写 Redis 的 `sbx:hb:<lease_id>` 键
（`touch_heartbeat`，TTL = 空闲阈值 600s，`app/services/sandbox/lease.py:735-740`）。
回收候选有两道豁免：`last_activity` 新鲜（服务端观察到的 exec/文件活动，
`touch_activity` 在 `lease.py:523`），或心跳键活着（`heartbeat_alive`）。
两者都没了且超过空闲阈值 → 拆。**这套在后台 run 下不够用，有两个洞：**

1. **无页面时心跳断**：用户关了页，run 还在跑。工具在跑时 `touch_activity` 顶得住
   （活动证明机器在用，`settings.py:236-237` 的注释就是写给这个场景的）；
   但模型长推理/长输出的跨步间隙（上一次工具结束到下一次工具开始，中间隔着一整个
   模型请求，可达数百秒）可能超过 600s 而机器闲置，出现「run 活着、租约被判空闲」。
2. **审批等待期**（§4.4）：主动等待、必然超过 600s。

处置（不做假活动）：回收扫描 `find_destroyable` 的候选集里，
**排除 `user_id` 在 `chat_run` 里有 `queued/running/waiting_approval` 行的租约**
（一条 `NOT EXISTS` 子查询，与 tombstone 回收按服务端时刻判据同一风格）。
理由选它而不选「executor 定期 `touch_heartbeat` / `touch_activity`」：
后者伪造了「客户端在看 / 机器在动」的信号，回收数据的语义会被 run 的存在污染，
且等待期要不要续命要等新造的周期任务；前者是把事实写明——「有个后台任务在等它」，
且占机时长被 run 的 deadline 与审批窗口天然封顶。硬 TTL 候选（`reason=hard_ttl`）
**不在排除之列**：4h 是真天花板，run 再重要也顶它（§5.2 的双 cap 已经保证 run 侧先收尾）。
`paused` 不排除：它不占机（一期只是边界状态），租约该回收照常回收。

心跳本体（浏览器那条）不废：它证明的是「有人在看」，与 run 存在正交；
页面在时照常打，页面不在时由 run 行存在性兜底。

### 5.4 预算落账：随 segment 完成时刻，不随 run 启动时刻

- 落账点不变：`record_turn_usage` 在 `build_usage_event` 里被调用
  （`chat_service.py:731-735`，落库细节在 `app/services/usage_ledger.py:96-143`：
  独立 session、best-effort、异常吞掉只记日志），
  `created_at` 取 DB `now()`（`sql/init.sql:254`）。后台路径一个 segment 的全部工具
  往返与模型调用只在 segment 终点落一行，与现行「一轮一行」同构。
- 月度拦截 `enforce_monthly_token_budget`（`app/api/chat.py:127-164`）只在发起新对话时查：
  run 启动时查一次（与现行 `/api/chat` 同点同口径），**跨月长跑的后续 segment 不复查**
  （与现行「在飞轮次可冲过预算」的取舍同源，注释在 `api/chat.py:142-144`）。
  跨月账目按落账时刻自然分月（12 月底启动、1 月落账的 segment 记 1 月），
  预算月份以落账月为准——这对用户是「下月额度被上月启动的 run 吃掉」，
  接受理由与在飞冲过同源；是否在 segment 边界复查拦截列 §10 Q9。
- `tool_audit` 同样不变：每个工具调用经 runtime 包装点在执行结束时落一行
  （`app/runtime/audit.py`），与 run 的存活无关；`deferred` 行在闸门抛
  `ApprovalRequired` 前记（`app/runtime/approval.py:111`）。**run 存在不改变审计行形状，
  审计是现成的隐私边界（见 §9）**。

### 5.5 进程重启：在途 segment 判失败，边界状态天然幸存

- **segment 中途进程死**：run 行卡在 `running`。处置 = 清扫判死，不续跑（§1.3）。
  判据：executor 每 ≤2s 在 Redis 刷新 worker 存活键
  `{prefix}:chat_run:{run_id}:worker`（值就是 `worker_id`，TTL 30s）——用这个而不是
  run 行 `updated_at`，因为长工具执行（300s）期间不产事件、`updated_at` 不动会误判。
  清扫器（挂在 `main.py` 的常驻循环旁，或二期独立）：`state=running` 且存活键消失
  超过宽限（建议 90s）→ 条件更新判 `failed`/`error_code=worker_lost`，
  并往事件日志补一条终态事件（`error`，`retryable=true`，文案与现行中断口径一致：
  「生成意外中断，请重试」）。清扫必须全程条件更新（`WHERE state='running'`），
  防与「原 worker 其实没死、只是卡了」的 executor 抢终态——手慢的一方按 CAS 结果回滚；
  判死后原 executor 若还活着回来 append，会发现自己先 CAS 抢 `running` 失败，
  立即停产（executor 每个事件循环已经在查取消标志，同样查状态迁移）。
  清扫器在二期落地（§8）；一期滞留的 `running` 行在快照上仍显示 `running`，
  但存活键缺失，列表/详情据此可标注「疑似中断」——一期接受这个缺口，
  不在最小切片里再塞一个常驻循环。
- **边界状态重启幸存**：`waiting_approval` / `paused` 没有活任务，
  进程死了只是没人看管；审批决定请求到达任何 worker 都能 CAS 起新 segment（§6.2）。
  这是免费的、也是 §2.3 意义上唯一真实的「检查点」。
- **已终态 run**：重启无影响，行与日志（若未过期）都在。
- **不可做的事**：worker 重启后按 run 行把 `running` 自动重放为新 segment
  （历史不在服务端，§3.1；且重放会重跑未落定工具，§2.2 的老问题）。

## 6. 多 worker

### 6.1 任务落哪个进程

一期：**segment 由接受发起请求的那个进程执行**（当场 `asyncio.create_task`，
任务对象挂进程级注册表，本设计建议落在 `app/services/` 下新模块
（如 `chat_run_service.py`），与 `chat_service` 分工：后者只管「一轮怎么流」，
前者管「run 的生命周期与事件落盘」）。不用 DB 队列（`queued` 状态保留，
但一期 queued 只是「已落行、任务尚未起」的瞬态，走请求内 CAS 直接转 `running`）。
引入 DB 抢单队列（worker 轮询领活）是两进程以上部署的自然演进，
届时 `queued → running` 的 CAS 抢单点已在本设计里，不必改状态机。

理由不选「队列先行」：仓库现无任何队列基建（常驻循环只有沙箱回收
`run_reaper`，`app/services/sandbox/reaper.py:183`）；
先把解绑与日志做通，队列是运力优化而非正确性需求。

### 6.2 其他进程怎么看到状态与事件

| 面 | 谁写 | 谁读 | 介质 |
| --- | --- | --- | --- |
| run 状态、`last_seq` | executor（segment 所在进程） | 任意进程的快照/审批/取消端点 | Postgres（权威，状态迁移全走条件更新） |
| 事件正文 | executor（单生产者，§3.2） | 任意进程的跟随端点 | Redis List（§3.3） |
| 取消提示 | cancel 端点（任意进程） | executor | Redis 键（提示）+ DB `cancel_requested_at`（权威兜底，executor 每轮双查） |
| worker 存活 | executor（≤2s 刷新） | 清扫器 | Redis 短 TTL 键（§5.5） |

审批决定落在任意进程可以工作，靠的正是状态机 CAS：哪个进程先把
`waiting_approval → running` 抢下，哪个进程起续 segment；历史由客户端在决定请求里
回放（§4.4），不依赖任务亲和性。不需要 sticky session——与现行「后端可水平扩容」
的[架构决定](./index.md)同路。

### 6.3 与 sync 进程内唤醒表同源问题的关系：不做、但声明

现行长轮询唤醒只有进程内实现 `InMemoryNotifier`
（`app/services/sync_notifier.py:45-87`，模块 docstring 自己写明多 worker
时 A 进程写入唤不醒 B 进程等待方、静默等超时；[安全设计](./security.md) 的
已知限制第 5 条也点名过）。本设计的跟随端点**不依赖**它：事件可见性走 Redis List
（任意进程可读），新鲜度靠轮询提示（§3.3）。所以：

- 后台 run 正确性**不**以修好 `sync_notifier` 为前置；
- 但多 worker 部署下 run 的终态跨设备可见性仍被它拖住：
  发起设备本地 `saveFinal → requestPush` 后，其他进程挂着的 pull 要等长轮询超时
  才醒（写在 §3.4 的代价里）。这条要在部署文档里与已知限制第 5 条一起声明，
  不假装 run 顺带解决了它。
- 远期两者可以同批换 Redis pub/sub（端口形状 `ChangeNotifier` 已经是为替换留的），
  那是独立批次，不在本设计排期内。

### 6.4 Redis 不可用时

run 的事件面在 Redis 上，Redis 挂 = 看不见也续不了看。处置定为**失败关闭、不降级**，
与审批回执 Redis 不可用的先例同理（放行的代价是无声丢事件然后假装完整）：

- append 失败：executor 中止 segment、run 判 `failed` + `error_code=event_store_unavailable`，
  服务端日志高声告警（已 `warn_throttled` 的计数器通道在 `app/services/redis_client.py` 有先例）。
  不学限流那样降级到进程内计数——降级后别的进程跟随端点是全盲的，比失败更坏。
- 状态面（PG 行）不依赖 Redis，跟随端点在 Redis 恢复后、List 未被淘汰的前提下
  能按 seq 续看（§4.2 的 410 只在真过期时触发）。

## 7. 客户端改造面

现行客户端生成链是挂模块级而非 React 组件的
（`client-frontend/src/lib/chat-runs.ts:13-14` 注明切换会话/卸载都不中断请求），
分工是 `chat-transport`（传输）、`chat-store`（内存 run 状态机，`applyEvent` 归约事件）、
`chat-persistence`（Dexie 落库）与 `chat-runs`（编排）。run 化在这四层上都是增量：

### 7.1 chat store 的 run 生命周期

| 阶段 | 现行 | run 化后 |
| --- | --- | --- |
| 发送 | `executeRun` 起 fetch 并消费 SSE | `executeRun` 先 `POST /api/chat/runs` 拿 `run_id`（失败仍走原错误路径），再调新传输 `streamRunEvents(run_id, afterSeq)` 跟随；`applyEvent` 一行不改（事件同形） |
| 断开 | abort fetch = 服务端本轮终止 | 关闭 follower **不取消 run**；「停止」按钮改调 `POST .../cancel`（§4.3），网络断只影响观看 |
| 重连 | 无（流没了就没了） | 同页重连带内存 `lastSeq`；页面刷新后靠落库的游标字段（下行）恢复 |
| 终态 | `saveFinal` + `requestPush` | 不变；终态事件（`done`/`error`/`approval_required`）到达时执行同一收尾（§3.4 一期口径） |

`RunState`（`chat-store.ts:57-61`）新增服务端字段：`serverRunId: string | null`、
`lastSeq: number`（每收到一帧更新）。这两个字段要走持久化：`runFields()`
（`chat-persistence.ts:19-42`）加 `serverRunId` / `lastSeq` 两键写进助手消息记录，
否则刷新即丢游标。`saveProgress` 的节流落库（PARTIAL_FLUSH_INTERVAL_MS）顺带把游标写下，
最多丢一个节流窗的增量，重连回放补齐（seq 保证不重不丢的前提是 §4.2）。

### 7.2 页面刷新后的恢复入口

入口点在会话消息加载之后（`ChatProvider` 的 `dbMessages` 回读路径，现行注释在
`chat-runs.ts:207-217`）：回读到一条 `incomplete` 且带 `serverRunId` 的助手消息时，
`GET /api/chat/runs/{id}` 问快照：

- `running` / `waiting_approval` → 造一个同 id 的内存 run 并重连跟随（UI 与实时流无异）；
- 已终态但事件未过期 → 从 0 回放事件、归约器拼出完整消息、`saveFinal` 落库补推
  （这就是 §5.5「发起设备灭了又活」的恢复链，一期唯一能自愈的丢终态情形）；
- 已终态且事件过期（410）→ 回放不可得，只能按现行「半截显示」口径提示用户重新提问；
  这条数据丢失窗口在 §10 Q5 里（保留期决定它有多大）。

跨会话/跨设备发现：侧边栏现行「哪些会话在跑」只认本页内存
（`getRunningSessionsKey()`，`chat-store.ts:111-114`）。一期加一个来源：
App 启动时 `GET /api/chat/runs?state=active` 取自己的在途 run，
与本地内存集合合并展示角标；切到对应会话时按上面流程接管观看（只读跟随）。

### 7.3 与离线队列 / 审批卡只读副本的交互

- **离线队列**：sync 引擎的离线待推队列（`client-frontend/src/lib/sync/engine.ts`）
  只推终态行（`saveProgress` 不上传，`chat-persistence.ts:68`），run 期保持此约定：
  在途 run 在离线设备上看不见（事件在服务端），设备联网后按 §7.1 从落库游标续看。
  发起请求本身离线（run 还没在服务端建行）不在一期范围：用户消息留在本地队列，
  联网后行为仍是「现在不存在自动重发整轮」的现状，不因 run 化悄悄改变。
- **审批卡**：待批状态现行从消息记录派生（`pendingApproval`，
  `client-frontend/src/lib/chat-message.ts:298-319`；必须落库的原因在
  `chat-persistence.ts:37-40`）。run 期形态不变：`approval_required` 事件经归约写进
  记录的 `approval` 字段并随终态推 sync。另一设备/另一标签看到卡是现行同步语义的
  自然结果；其决定动作在 run 模式下改走 `POST .../approvals`（§4.4），
  服务端 CAS + 回执一次性消费裁决谁赢——输家拿到 409/422 与最新快照，
  本地卡片据此清掉或刷新（现行 `clearMessageApproval` 路径不改）。
  跨标签互斥：现行生成路径有 `multi-tab` 的 run 锁（`chat-runs.ts:16-19`），
  run 模式下锁语义改为「同会话同时只有一个标签能发起/决定/取消」，
  其他标签只读跟随且按钮禁用——仲裁点仍然在服务端（CAS），锁只是少发无谓请求。
- **登出**：现行 `abortAllRuns()`（`chat-runs.ts:126-130`）中止在途 fetch。
  run 化后登出**不**取消服务端 run（旧账号的 run 归账号所有，新登录是另一个账号，
  看不见也管不了它；跟随连接随 cookie 失效在下次请求被拒）。这里要刻意改掉一个反射动作：
  「用户点了登出就该停掉正在跑的东西」在同步模型里成立、在 run 模型里不成立，
  文案上 UI 应在退出登录前提示「有 N 个后台任务仍在运行」而不是默默取消。

## 8. 实施分期

每期是一个可独立提交、可单独上线的批次；期与期之间没有「半套开关」状态。
建议从一期起每期单独写实施 PR 并跑 §8 表内验证，设计文档不承诺日历时间表。

| 期 | 范围 | 新表 / 新设置 | 验证方式 | 主要风险 |
| --- | --- | --- | --- | --- |
| 一期：最小切片（事件日志 + 只续看 + 审批分段） | §3.1 表 + §3.3 事件 List + §4 端点（cancel 除外，二期挂）+ executor detached 任务 + `stream_chat_events` 预算参数透传（token 参数留二期取消用）+ 客户端 follow 与刷新恢复（§7.1/§7.2）；审批走 §4.4 的分段续跑（客户端回放历史不变） | 新表 `chat_run`；设置：`background_runs_enabled`（默认关）、`background_run_max_seconds`（默认 3600）、`background_run_max_active_per_user`（默认 1）、`background_run_event_retention_seconds`（默认 86400） | 零基建单测（tests/ 约定）：seq 分配与游标回放、状态机迁移表逐条、唯一索引撞限、跟随断开后 segment 仍完成、审批分段续跑与现行两段式等价、schema 守卫（`tests/test_schema_guard.py`）；集成冒烟起后端 + 测试替身模型跑完一条长任务中途断开 follower | executor 任务生命周期与 SSE 名额释放（`InflightSlotReleaser`）的交互：detached 任务绝不能被响应对象 `__call__` 的 finally（`api/chat.py:95-101`）带走；Redis List 体积膨胀在真实模型分片密度下未测 |
| 二期：取消与可观测硬化 | §4.3 取消全链路（token 透传 + 双查 + 「正在取消」快照态）、§5.3 回收排除子查询、§5.5 worker 存活键 + 清扫判死、跟随改 pub/sub 唤醒（替换轮询）、run 指标（终态分布、时长直方图、事件条数，标签守有限集合纪律如 `_provider_label`，`chat_service.py:229-234`） | 无新表（`cancel_requested_at`、`worker_id` 列一期已建）；设置加存活键 TTL 与清扫宽限 | §5.3 的 reaper 单测（在途 run 租约不被判 idle、硬 TTL 仍拆）；§5.5 的判死与 CAS 抢单测（双清扫者、假死复活）；取消在 300s exec 中按下→快照先见「正在取消」、终态才落 `cancelled` 的集成用例 | 取消与 guard 降级（`app/runtime/guard.py`）的交互：token 取消打断的工具调用会被异常隔离层翻译成失败结果回灌模型——我们要在它生效**之前**截获终态，不让「已取消」变成「工具失败后模型继续答」 |
| 三期：服务端终态代写 sync（评估门） | §3.4 后续期候选：服务端归约器 + 代写 `message` 行（`client_rev=0` 占位、复用 `_SeqBlocks`），客户端推送覆盖收敛 | 无新表；需评估是否给 `message` 表加来源标记列（如 `payload._server_written` 或独立列）——有则改 `sql/init.sql` + 模型 + schema 守卫 | 同一事件序列双端 payload 等价性测试；发起设备永不回来时其他设备经 pull 能看到终态且下一轮历史无漂移；客户端后推覆盖不产生重复行（同 id 同 seq） | 两作者同行漂移（§3.4）；此期只有在产品确认「跨设备即时可见」值得这块成本时才做，结论写回本文档再动手 |
| 四期：分段边界检查点（可选） | segment 结束时落 `new_messages_json()` bytes（新列或新表，存前评审）；续 segment 可由服务端自有历史起跑（免客户端回放）；`paused → running` 启用；审批过期后服务端重签新回执（§10 Q3 的裁决落地在此） | 新表 `chat_run_segment`（或 run 行加列，评审定）；历史 bytes 是敏感数据，保留期与 §9 同步评审 | 检查点往返与客户端回放续跑的等价性（工具决定、权限快照逐项）；重签回执的防重放（新 `jti`、旧回执仍一次性）；过期 bytes 使续跑不可能时回退现行两段式 | 服务端开始持有完整对话历史，隐私面与威胁模型实质变化（现在历史只在 sync payload 里、服务端被动镜像）；§10 Q7 的恢复窗口语义在此定义 |

另注：`sync_notifier` 换 Redis pub/sub 是与第四期无关的独立批次（§6.3），
两边都受益但不互相阻塞。

## 9. 安全

逐项对应本设计的每个新面。既有纪律不重述，只标延续点：
日志脱敏与审计契约见[安全设计](./security.md)、工具审计只存哈希与键名见
`app/db/models/tool_audit.py:8-11`。

- **run 的越权读取**：`run_id` 是服务端 `uuid4`（122 位随机），不可枚举；
  但仍按「不可猜不等于可信」处理：所有端点以 `(id, user_id)` 双条件查行，
  不属于当前用户与不存在**统一回 404**（与附件端点
  「不存在与不属于当前用户都返回 404，避免存在性探测」的现行口径一致，
  `docs/design/api.md` attachments 节；sync 消息侧同理，
  `sync_service.py:670-673`）。列表端点只回自己名下的行。
  run_id 进日志可以（它不是凭据），事件内容不进日志（只记 run_id、seq、state）。
- **事件保留期的隐私**：事件日志里有 `ToolCall.args`（JSON 文本，
  `events.py:27-30`）与工具结果——注意这与 `tool_audit` 的「绝不落参数值」**不是同一类数据**：
  审计表是运维面（管理端可查），args 在里面是纯泄露；
  事件日志是用户自己会话内容的回放面，等价物早已在 `message.payload` 里
  （sync 的 mapping 把 `toolCalls` 与 `approval` 一起推服务端镜像，
  `client-frontend/src/lib/sync/mapping.ts:368-373`）。
  纪律因此定为：事件面只对 owner 开放（管理端一期不开）、保留期短（§3.3，
  与对话正文在 sync 里的长期镜像比它短一个量级）、不进任何日志/指标标签；
  `tool_audit` 的只存哈希纪律原样保留且不被事件面侵蚀——两套数据分工不变：
  审计答「发生过什么」，事件答「这轮长什么样」。
- **审批回执进事件日志**：`approval_required` 事件含 `approval_token`，
  落进事件 List 后等于把回执存了保留期。这可接受的理由与边界：回执本身防的正是此事——
  绑 user + session、900s 过期、一次性消费（§4.4）。保留期后的旧回执回放只会被验签拒绝。
  但回执绝不进 URL、日志行与快照端点响应（快照只回 state/seq/error_code）。
- **取消权限**：owner 唯一（§4.3），走与对话入口同一账号限流桶
  （`enforce_chat_rate_limit`，`app/api/chat.py:111-124`），
  状态迁移走条件更新，重复取消幂等（命中终态回当前快照，不报错）。
  审批决定端点同桶限流：它是能让工具真执行的手，爆破回执的面由 HMAC + 时效挡住，
  限流是第二道。
- **发起侧的滥用面**：run 数被唯一索引锁在每人 1 个在途（§5.1），
  时限被 deadline 锁住，成本被月度预算在发起时刻挡住（§5.4）；
  纯聊天 run（不占沙箱）的配额缺口记 §10 Q5。
- **跟随连接与会话撤销**：跟随端点在连接建立时解析一次登录态，
  长连接期间账号被封、改密失效与现行 SSE 同口径（连接活到自然结束，
  新请求被拒）——不为此单独加周期复查，一致优先。

## 10. 未决问题

每条写明：缺什么信息才能定、定错的代价。不在此列的都已在正文拍板。

- **Q1 run 总时限默认值（3600）与 segment 数上限**。缺：每轮 `turn_ms`、
  步数、工具耗时的生产分布（现行只有下发客户端的 `UsageTiming`，服务端不落耗时）。
  代价：默认值太小，长任务仍撞墙；太大则单 run 长时间占机占额度。
  解法路径：二期指标里先把 run 时长直方图与「被 deadline 杀死的 run」计数落下，
  再回头校准默认值（改设置即可，不动结构）。
- **Q2 服务端是否代写终态消息（三期做不做）**。缺：产品是否要求「发起设备离线时，
  其他设备也能看到结果」——这是三期唯一收益。代价：双作者同行（§3.4）是长期维护税。
  在拿到明确需求之前三期不启动。
- **Q3 审批过期后的服务端重签**。`waiting_approval → paused` 后、
  用户回来想「按刚才那批继续」时，能否由服务端凭事件日志里的 args 重新签发回执。
  技术上可行（`sign_approvals` 的输入 claims 都在事件里），安全上等于把回执的
  签发面从「段末即时签发」扩展到「事后任意时刻重签」，TTL 与一次性消费仍在，
  但「用户当时看到哪一版 args」要靠事件日志的完整性兜底。缺：安全评审结论。
  一期口径：不重签，走现行重新审批（§4.4）。
- **Q4 同一用户同时开交互流与后台 run 时的沙箱 contention**。一台机器、两个任务源
  交错 exec 的语义（§5.1 的理由对并发 run 成立，对「1 run + 1 交互轮」同样成立，
  但交互轮里也可能是用户在看的短命令）。缺：产品定性——是硬禁（run 期间交互轮的
  sandbox 工具回「等后台结束」）、是软提示、还是接受交错。涉及改动面在工具层作用域。
- **Q5 事件保留期、单 run 体积上限、跟随连接数、全局 run 上限的数值**。
  缺：部署的 Redis `maxmemory` 与淘汰策略（全淘汰会让事件面先死的顺序不可控）、
  真实事件条数密度。先按建议值（24h / 跟随 3 条 / 全局靠机器数）上线，
  二期指标里带上单 run 条数分布再定死。
- **Q6 管理端对他人 run 的可见性与强制取消**。缺：admin 是否需要能看在途 run
  与强制停（类比沙箱封禁拆机）。一期定为不开（§9），需要时补 admin 端点 +
  审计行（`admin_audit` 记 who/what，`sql/init.sql:268-280` 同型）。
- **Q7 `paused` 的恢复窗口与语义**。`paused` 只能在分段边界存在（§3.2），
  恢复需要服务端持有历史（四期）。缺：窗口多长、窗口内数据放哪、过期即 `failed` 还是
  永久停在 `paused` 占名额。一期 `paused` 只进不出（等取消或四期），这一条是四期的准入条件。
- **Q8 跟随实时性要求**（轮询 250ms 起步是否可感）。缺：真实网络下 follower 的
  体感阈值；长任务场景延迟远小于工具间隔，预期无感，但要在意「thinking 逐字滚动」
  的贴身跟随场景。pub/sub 替换成本在二期评估。
- **Q9 segment 边界的预算复查**。跨月长跑不在中途复查月度预算（§5.4），
  若运营发现有人借长 run 绕预算，需要在 segment 边界加一档
  `get_month_spend` 复查（`app/services/usage_ledger.py:164-191` 现成）。
  缺：是否真有绕用实例的观测（账本按月可直接查）。
- **Q10 run 无 `session_id` 的终态处置**。现行请求不强制会话（`ChatRequest.session_id`
  可空），无会话的 run 终态在三期也不能代写 `message`（复合外键要求会话行存在，
  `sql/init.sql:128-129`）。缺：三期前决定——是发起时就要求带 `session_id`
  （建议，四期历史存储也以会话为锚）、还是代写路径对无会话 run 直接放弃。

## 实施状态（一期最小切片）

一期已落地（提交见 `feat(chat): detach generation into tracked runs with resumable event replay`），
灰度开关 `chat_background_runs_enabled` **默认关**；关时同步流、审批两段式、断开终止逐字不变，
`/api/chat/runs*` 一律 404。已落地与未做如下对照，分期仍以 §8 表为准：

**已落地**

- §3.1 `chat_run` 表（模型 `app/db/models/chat_run.py`、迁移 `sql/migrations/002_chat_run.sql`、
  `schema_version` 基线推进到 2）与 §3.2 状态机条件迁移；一期实际产生的迁移是
  `queued → running`、`running → waiting_approval/completed/failed`、
  `waiting_approval → running`，以及读路径机会式 `waiting_approval → paused`（回执窗过期，
  无常驻清扫）。`cancelled` 与 `paused` 取值已进 CHECK 但一期不产生对应迁移，
  `running → paused`、`paused → running` 两条边按 §3.2 注不实现。
- §3.3 事件日志：Redis List `{prefix}:chat_run:{run_id}:events`，单生产者 RPUSH，
  **seq 从 1 起等于下标 +1**（0 是「什么都没见过」的游标）；活跃期每次 append 续 TTL 到
  「deadline + 保留期」、终态重置为保留窗（`chat_background_run_event_retention_seconds`，
  默认 86400）。条数上限 `chat_background_run_max_events`（默认 100000）：超限整 run 判
  `failed`/`event_log_full`，不截断头部（截断会整体挪动下标、破坏 §3.3 的 seq 口径）。
- §4 端点（cancel 除外，二期）：`POST /api/chat/runs`（202）、`GET /api/chat/runs/{id}`、
  `GET /api/chat/runs?state=active`（兼 `/active` 同义）、`GET .../events?after_seq=N`
  （回放 + 250ms 轮询跟随、410 `run_events_expired`、owner 双查统一 404）、
  `POST .../approvals`（202，抢不到 409）。
- §5.1 每用户一个在途 run（部分唯一索引 `queued/running/waiting_approval/paused`，
  撞限 409 带 `Retry-After`）、§5.2 总时限 `chat_background_run_max_seconds`（默认 3600，
  §10 Q1 建议值）+ `stream_chat_events(total_budget_seconds=...)` 参数透传（`None` 仍是 600）、
  沙箱硬 TTL 双 cap（segment 启动与每批回写/节流分片时读租约 `hard_expires_at` 收窄 deadline，
  只窄不宽）；§5.4 预算口径（发起时查一次、续段不复查、落账仍随 usage 事件）。
- §6.1 一期进程内 detached 任务（`app/services/chat_run_service.py` 的 executor）：
  分片等待（片长 2s）守 deadline，事件先落日志再扇给本进程观看者；三个 ContextVar 作用域由
  `stream_chat_events` 内部注入、detached 任务里不丢（测试钉住）。§6.4 事件写失败**失败关闭**
  （判 `failed`/`event_store_unavailable`，不降级续跑）。
- §7 前端最小恢复：响应头 `X-Chat-Run-Id` 回填、`serverRunId`/`lastSeq` 进内存 run 与本机
  落库记录、`streamRunEvents` 跟随传输、会话回读后按快照续看（同 run 只试一次、跨标签锁、
  410 保持半截显示）；`capabilities.background_runs` 布尔位。
- 与 §4.1 的一处取舍：除新端点外，灰度路径同时挂在 `POST /api/chat` 本身（建 run + 起任务 +
  初始观看流），因为一期前端零改动的灰度价值优先；老客户端不认新响应头也能用
  （续跑回退绑唯一在途行），开关关时该路径整段跳过。

**未做（留二期起，见 §8）**

- §4.3 取消端点、`CancellationToken` 透传与「正在取消」快照态；`cancel_requested_at` 列已建。
- §5.3 沙箱回收排除在途 run 用户（代码在 `find_destroyable` 留 TODO 标记）——灰度打开时
  沙箱仍可能在 run 中被空闲回收，工具走既有降级。
- §5.5 worker 存活键与判死清扫（行卡 `running` 的滞留面一期可见、不可判死）。
- §4.4 的同步 422：审批验签仍在段内权威完成，一次性消费使「端点同步预验回 422」与段内验签
  不能共存，一期改为 202 + 验签失败回 `waiting_approval`（`error_code=approval_expired`）；
  §4.2 的 pub/sub 唤醒（现为轮询）、§3.4 服务端代写 sync（三期）、§2.3 分段检查点（四期）均未做。

## 实施状态（二期：取消、回收排除、启动清扫）

**已落地**（其余二期项——跟随 pub/sub 唤醒、run 指标——未做，仍在后续期）：

- §4.3 取消全链路：`POST /api/chat/runs/{run_id}/cancel`（202 + 快照，归属双查统一 404，
  灰度关时整体 404，与对话入口共用账号限流桶）；取消意图存既有 `cancel_requested_at` 列
  （§3.1 的存储位，一期已建、本批不加列），DB 权威 + `{prefix}:chat_run:{run_id}:cancel`
  Redis 提示键双查；`waiting_approval`/`paused`/`queued` 无活任务直接 CAS 落 `cancelled`
  终态，已终态幂等回快照。与 approvals 并发以 CAS 定序，后到的续跑回 409。
- executor 分片检查点生效：与 deadline 检查同一处（片长 2s，不新加轮询循环），另在每条事件
  落日志前探提示键覆盖事件密集期。`CancellationToken` 已透传进 `stream_chat_events`
  （`None` 时同步路径不变）；探到后先 cancel 句柄再收生成器、补「生成已取消」终态事件、
  落 `cancelled`（`error_code=cancelled_by_user`，不存原文）。分片间在跑的沙箱命令不被掐断
  （既有语义），快照 `cancel_requested=true` 即「已受理、将收尾」，不承诺立即停工具。
  取消不删事件日志，续看在 `cancelled` 后回放完即结束。前端停止键在灰度在途时先调本端点
  再断本地跟随，收尾走既有 stopped 渲染（「已停止」）。
- §5.3 回收排除：`find_destroyable` 候选查询在灰度开启时加 `NOT EXISTS` 子查询，排除
  `user_id` 有在途状态行（与部分唯一索引同集：queued/running/waiting_approval/paused）且
  `deadline_at > now` 的租约；开关关时条件整体不进查询。**与 §5.3 原文的一处裁决差异**：
  本批按实施口径把硬 TTL 候选与 `paused` 一并纳入排除（原文为硬 TTL 除外、paused 不排除）；
  双时钟下这不延长机器寿命——provider 侧 timeout 到点仍真杀机器，排除只是不让 reaper 先拆，
  且一期双 cap 已把 run deadline 收窄到 `hard_expires_at`，故与硬顶的实际重叠仅 cap 复核
  节流窗（10s 量级）。双 cap 口径已复核与排除一致（segment 启动 + 攒批回写 + 分片节流三点收窄）。
- 启动清扫（§5.5 的启动一次落法，非原设计的存活键常驻循环）：lifespan 在接客前调
  `sweep_orphaned_runs_on_startup`，残留 `queued`/`running`/`waiting_approval` 判
  `failed`/`worker_restarted` 并补终态事件，`paused` 只按既有机会式口径（过回执窗判
  `failed`/`approval_expired`，不另发明第二套）；清扫失败只记日志不阻断启动。
  **多 worker 已知缺陷（不假装解决）**：清扫按单进程假设成立（本进程接客前未起过 segment，
  非终态行必是上进程残留）；多 worker 下每个进程启动都会误判别进程在跑的 run——正解仍是
  §5.5 的 worker 存活键 + 常驻清扫宽限，前置条件是先落存活键，留后续期。

一期一节「未做」清单里 §4.3 取消、§5.3 回收排除两项已由本节落地；§5.5 存活键判死以
上段的启动清扫部分替代，常驻循环未做。

## 相关源码

- `app/api/chat.py` — 现行入口、名额占位（`chat_stream`、`InflightSlotReleaser`）、月度预算拦截
- `app/services/chat_service.py` — `TOTAL_STREAM_BUDGET_SECONDS`、`_iterate_with_total_budget`、重试与 `emitted` 纪律、`build_usage_event` 落账点
- `app/services/rate_limit/inflight.py` — 在途名额（上限 3、TTL 900）与 Redis 键风格
- `app/runtime/approval.py`、`app/services/approval_flow.py`、`app/services/approval_token.py` — 审批两段式与回执（900s、一次性、`verify_approvals`）
- `app/runtime/scopes.py` — 三把进程内 `ContextVar` 作用域（§2.3 的不可序列化运行态）
- `app/services/sandbox/base.py`、`app/services/sandbox/lease.py`、`app/services/sandbox/reaper.py`、`app/api/sandbox.py` — 四只沙箱时钟、租约 CAS、心跳与回收排除改造点
- `app/services/sync_service.py`、`app/services/sync_notifier.py` — 终态入 sync 的发号与冲突规则、进程内唤醒的已知缺口
- `app/services/usage_ledger.py`、`app/db/models/tool_audit.py` — 账本落账口径与审计隐私契约
- `app/schemas/events.py` — 事件契约本体（回放面与实时面共用同一联合）
- `client-frontend/src/lib/chat-store.ts`、`chat-runs.ts`、`chat-persistence.ts`、`chat-transport.ts` — 客户端 run 状态机、编排、落库与传输
- `sql/init.sql` — `message` / `usage_ledger` / `tool_audit` 现行表；`chat_run` 将加于此

相关文档：[一轮对话的链路](./request-lifecycle.md)、[权限与审批](./permissions.md)、
[数据模型](./data-model.md)、[安全设计](./security.md)、[跨设备同步](../features/sync.md)。
