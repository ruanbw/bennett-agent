---
title: 跨设备同步
description: IndexedDB 本地优先 + 服务端权威日志的同步协议：行级幂等 upsert、不透明游标、服务端发号与逐行拒绝。
---

# 跨设备同步

会话数据由浏览器持有（IndexedDB / Dexie），服务端只做镜像与排序依据。同步引擎是前端的一个模块级单例，登录后启动、登出停止；它把本机变更推上去、把服务端变更拉下来，两端最终一致。

**注意**：本地优先指的是「已同步过的内容断网不丢」，不是「可以离线进应用」。启动时要调 `/api/auth/me` 确认登录态，断网会停在登录页（当前没有 Service Worker）。

## 角色分工

| | 本机（IndexedDB） | 服务端（PostgreSQL） |
| --- | --- | --- |
| 谁生成 id | 客户端生成（`sess_` / `msg_` 前缀 + uuid） | 原样存为主键 |
| 谁决定顺序 | 不用本地顺序 | `seq`：服务端赋的会话内顺序 |
| 谁决定新旧 | `client_rev`：本地每次修改 +1（只用于让服务端拒绝更旧的重放） | `version`：服务端发号的单调版本，落库与拉取都以它为准 |
| 谁是权威 | 不是 | 是（内容与顺序都是服务端说了算） |

客户端的 `created_at` / `updated_at` 只用于展示排序，**不能作为同步判据**——两台设备的时钟本来就不一致。

拉回来的行是否落库，由 `client-frontend/src/lib/sync/mapping.ts:shouldApplyRemote` 决定，判据是**服务端 `version`**，不是 `client_rev`：

1. 本地有未推送的改动（`pending` / `error`）→ 保留本地，等 push 裁决；
2. 服务端墓碑 → **无条件落库**（删除是服务端权威的单向信号，不能被本地版本号挡住）；
3. 其余情况 → `row.version > 本地 serverVersion` 才覆盖。

用 `client_rev` 做这个判断是错的：它是客户端自己发的号，两台设备各改一次都会到同一个值，先到者的本地版本会把服务端推回来的权威行挡掉——会话会在其中一台设备上永久复活。

## 线上形状

两个端点的载荷都是 JSON（pull 的入参走 query string），字段名 snake_case，定义在 `app/schemas/sync.py`。

`POST /api/sync/push` 请求体：

- `conversations[]`：`id`、`title`、`model`、`reasoning_effort`、`is_pinned`、`deleted`、`client_rev`、`created_at`、`updated_at`。
- `messages[]`：`id`、`conversation_id`、`role`（只接受 `user` / `assistant`）、`payload`（任意 JSON 对象，正文、思考链、工具调用与结果整包透传）、`client_rev`、`created_at`。

响应：`version`（本次 push 之后的用户同步版本，纯重放时不变）、`accepted.conversations` / `accepted.messages`、`rejected[]`（每项 `kind` + `id` + `reason`）。

`GET /api/sync/pull` 响应：`cursor`（必须原样回传）、`has_more`、`conversations[]`、`messages[]`。消息行比会话行多一个 `seq`。

两个行模型（`ConversationIn` / `MessageIn`）与 `PushRequest` 都是 `extra="forbid"`：多传一个字段就 422，而不是静默丢掉。行 id 只允许 `[A-Za-z0-9_-]{1,64}`；`client_rev` 上限 2³¹−1、时间戳上限 9999 年——超界在入口变 422，否则会是 PG 整数溢出后的 500。

## 写路径：push（行级幂等 upsert）

`POST /api/sync/push` 一次提交会话行与消息行。服务端逐行判定，整批不会因为某一行坏掉而失败。

写入走 PostgreSQL 的 `INSERT ... ON CONFLICT DO UPDATE ... RETURNING`，条件是 `(user_id = 当前用户) AND (client_rev <= 本次修订号)`。判定仍逐行在内存里做（拒绝原因、配额、墓碑与纯重放短路都不变），通过判定的行收集后，会话与消息各用一条多值 `INSERT ... ON CONFLICT DO UPDATE ... RETURNING` 一次写入（更新取每行自己的 `excluded.*`），`RETURNING` 没返回的行按 `not_owned` 还原成拒绝。语义：

| 情况 | 结果 |
| --- | --- |
| 行不存在 | 插入 |
| 服务端 `client_rev` 更小 | 更新（覆盖） |
| 服务端 `client_rev` 更大 | 拒绝 `stale` |
| 服务端 `client_rev` 相同、内容完全一致 | 视为纯重放：只记账，不写库、不推进版本 |
| 服务端 `client_rev` 相同、内容不同 | 按内容应用并记一条 WARNING（客户端漏了 +1 的情况） |

纯重放不写库也不推进版本号，因此不会唤醒该用户的其它设备——否则每次重试都会把所有设备的 pull 叫醒一次再推一遍同样的行。

同一个 id 在一批里出现多次时，取 `client_rev` 最大的那条（重试拼接的批次会这样）。

整批写入在一个事务里；进程内另有一把 push 串行锁，因为配额判定是「先 COUNT 再 INSERT」，并发批次各自读到旧计数就会一起突破上限（只覆盖单进程）。万一撞主键——首次推送与它的重试同时在飞——整批重放一次，而不是把半批结果告诉客户端。

### 幂等的两个前提

1. **id 由客户端生成**。服务端发主键会让「重试」变成多一行。
2. **修订号单调递增**。服务端靠 `client_rev` 判断新旧；客户端漏了 +1 会让「同修订号不同内容」这种异常状态出现。

### 拒绝原因与客户端动作

| `reason` | 含义 | 客户端该做什么 |
| --- | --- | --- |
| `not_owned` | 这个 id 属于另一个用户（只会出现在会话行上） | 丢弃，不再重试 |
| `stale` | 服务端已有更新的 `client_rev` | 丢弃，并**强制一次全量重同步**（清游标从 0 拉）。理由：该行的服务端 `version` 在本地编辑之前就已越过游标，增量拉取不会再发它，只靠「等下一轮 pull 覆盖」会让本地视图与服务端永久分叉 |
| `too_large` | 消息 `payload` 序列化后超过 `SYNC_PAYLOAD_MAX_BYTES`（默认 256 KB）。只对消息行生效，会话行没有 payload | 停止重试，标 error；用户要自己删掉或导出那条内容 |
| `conversation_missing` | 会话不存在（不在本批，也不是自己名下的行）；消息行属于别人时也报这个原因 | 会话重新标 pending、消息留 pending，下一批先推会话 |
| `conversation_deleted` | 会话已被删除（墓碑已存在） | 丢弃，并同样触发一次全量重同步（否则墓碑拉不回来，本地会保留一个服务端已删的僵尸会话） |
| `quota_exceeded` | 触到单用户会话数或单会话消息数上限 | 标 error，等用户清理旧内容后手动「重新上传」 |

消息行不区分「这个 id 不是你的」与「这个 id 不存在」：两种都报 `conversation_missing`，否则可以拿消息 id 探测别人的行是否存在。会话行可以区分，因为 id 是 uuid v4，猜不出来。

拒绝是**逐行**的：同批其它行照常接受。前端把「永远不会成功」的原因（`stale` / `not_owned` / `conversation_deleted`）直接标成 synced，把「可能成功」的原因（`conversation_missing`）留在队列里重试，把「数据本身放不进去」的原因（`too_large` / `quota_exceeded`）标成 error 并给用户一个显式入口。

### 批量上限

单次 push 的行数上限是 `SYNC_PUSH_MAX_ROWS`（默认 200，会话 + 消息合计）。超了整批返回 400（`code=too_many_rows`），客户端按这个上限分批。客户端一次取 150 行，给服务端留余量。

批次组装还有一条约束：**消息所属的会话必须已经在服务端，或在同一批的会话列表里**（服务端先处理会话、再按 id 校验消息的会话归属，所以批内顺序不重要）。会话数超出一批时，引用这些会话的消息不能塞进同一批——那只会换回一堆 `conversation_missing`。

## 发号与空洞

`seq`（会话内消息顺序）与 `version`（拉取游标用的版本号）都由服务端赋值，客户端不能自己填。

- **会话内顺序**：`conversation.seq_counter` 自增，与消息插入同事务。回滚时序号一起回滚。`message.seq` 只在插入时赋值，之后内容再改（流式助手消息）也不动它——否则消息会在列表里跳位。
- **同步版本号**：每个用户一行 `sync_counter`，用 `INSERT ... ON CONFLICT DO UPDATE ... RETURNING version` 一条语句发号，行锁保证并发 push 不会拿到同一个号。

写入与发号**必须同事务**。分开就会出现「版本前进、行还没写」的空洞：客户端拉到的游标已经越过那条还没写的行，之后永远不会拉到它，数据静默丢失。

时间戳不能替代版本号：毫秒级时间戳在高频写入下会撞，同一毫秒的两行无法区分先后。

### 按块发号（block allocation）

一行一个号是行不通的：200 行的批次要发 ~600 次号（每行一个版本号 + 新消息再加一个 `seq`），而这整段往返**全程持着该用户的 advisory lock**，而连接层的 `lock_timeout` 只有 3 秒——同账号的第二台设备等锁一超时就是一个 500。

所以 push 一次要一整段号（每段 64 个）：`version + 64 ... RETURNING version` 给出 `[high-63, high]`，循环里从本地取。`seq` 同理（`conversation.seq_counter + N ... RETURNING seq_counter`）。

- 往返次数从 O(行数) 降到 O(行数/64)：200 行 ≤ 4 次发号。
- 没用完的号留成**空洞**，无害：`pull` 在没有更多行时直接把游标推到 head（`sync_counter.version`），根本不会停在空洞上；而「版本严格递增」只要求分配出去的值唯一，不要求连续。
- `seq` 的块大小取 `min(本批该会话还要插几条, 64)`，故意不多占号：`seq_counter` 同时是「这个会话已有多少条消息」的配额基数，恒取 64 会让「一条一条 push」的会话在 5000 条上限的 1/64 处就报 `quota_exceeded`。

## 读路径：pull（不透明游标）

`GET /api/sync/pull?cursor=...&limit=...&timeout=...`

`limit` 与 `timeout` 都只能把服务端的默认值**调小**：`limit` 取 `min(limit, SYNC_PULL_MAX_ROWS)`，`timeout` 取 `min(timeout, SYNC_LONG_POLL_SECONDS)`。客户端不能靠传大值把一次请求拉成无限长。

游标是不透明字符串（`v1:<version>`），客户端不许解析，服务端可以随时换格式——换了前缀之后旧游标会被当成「不认识」，返回 400 `invalid_cursor`（对客户端的动作与 410 相同：丢掉游标重拉）。

拉的是两路数据：会话行与消息行，各自有独立的行数上限（`SYNC_PULL_MAX_ROWS`，默认 500；前端每次取 300）。响应还受累计字节上限约束（`SYNC_PULL_MAX_BYTES`，默认 8 MB）：500 行 × 256 KB 最坏是 128 MB，一次就能把序列化与浏览器主线程一起拖死。字节截断至少保留一行，否则超大单行会让游标原地打转。

### 游标只在两路都拉完时才前进

这是最容易写错的一处。假设会话路被截断、消息路没被截断：

- 游标若取会话路的最后一行版本号 → 消息路里版本号更小的那些行会被永久跳过。
- 游标若取消息路的最后一行版本号 → 同理跳过会话路的行。

所以规则是：**只有一路被截断时取那一路的最后一行版本号；两路都被截断时取较小值**；两路都没截断时取服务端当前 head。多返回的行客户端会重复收到一次，无害——这是幂等的前提。

### 墓碑过期回收与 410

墓碑（`conversation.deleted=true`）是**删除信号**：它只在「还有设备没收到这条删除」时才有价值。没有回收路径时这张表只增不减，每次全量重拉都要翻完所有历史墓碑。

回收按保留期（`SYNC_TOMBSTONE_RETENTION_DAYS`，默认 30 天；0 = 永不回收）进行：

- 判据是 `conversation.tombstoned_at`，**服务端 `now()`**，只在 `deleted` false→true（或插入即墓碑）时写一次。客户端的 `created_at/updated_at` 是客户端可填的毫秒整数，填 1970 就能让刚写下的墓碑立刻过期——那样删除信号会对其它设备永久丢失。重复推同一条墓碑也不会给它续期。
- 一轮回收是**一条 CTE**：删掉过期墓碑、`RETURNING user_id, version`、按用户取 `max(version)`、再 upsert 进 `sync_counter.purged_before = GREATEST(现有, 新值)`。删行与记账同语句，中间不存在「墓碑没了、`purged_before` 还是旧值」的窗口。
- `pull` 拿游标和 `purged_before` 比：`0 < since < purged_before` 直接返回 410。客户端据此整库重拉，否则它会永远留着一条服务端已经删掉的会话——没有任何后续增量拉取能纠正它。
- `since == 0`（首次同步、或刚被 410 之后的全量重拉）**不**报 410：它本来就没有「已消费过的范围」，拉到的正是回收之后的当前全量；对它报 410 只会让客户端在「410 → 丢游标全量拉 → 又是 410」之间打转。
- 触发：启动时跑一次，之后由 lifespan 里的后台循环每 `SYNC_TOMBSTONE_SWEEP_INTERVAL_SECONDS`（默认 6 小时）跑一次；单轮失败只记日志，循环不退出。

### 长轮询

无变更时 pull 会挂起等待（`SYNC_LONG_POLL_SECONDS`，默认 25 秒）。等待方先订阅再查版本号：反过来的话，落在「查完」与「开始等」之间的写入会丢掉唤醒，只能白等到超时。

有三种情况直接返回、不挂起：

- 首次同步（不带游标）——客户端要的是全量；
- `has_more=true`——还有下一页要拉；
- 本次已经拉到数据。

唤醒信号走 Redis pub/sub（频道 `<redis_key_prefix>:sync_changes`，payload 是 user_id）：每个进程先在进程内保留每用户一个 `asyncio.Event` 的本地等待表，再用一条常驻转发任务把任意进程发布的消息按 user_id 路由回本地等待者，所以 **多 worker 部署时 A 进程的写入能唤醒 B 进程的等待方**。订阅仍须在查版本号之前完成。Redis 连不上或发布/订阅失败时，该进程的 notifier 失败即降级为纯进程内唤醒并打告警（计入 `redis_unavailable_total{reason="sync_notifier"}`）——此时多 worker 退化为等长轮询超时，但不再静默；恢复需重启进程或重置 notifier。

## 错误分类

| 状态码 | `detail` 里的 code | 含义 | 客户端动作 |
| --- | --- | --- | --- |
| 400 | `invalid_cursor` | 游标格式不认识 | 丢弃游标，全量重拉 |
| 410 | `resync_required` | 游标超出服务端当前版本（服务端回滚或换过库），或早于已回收的墓碑版本（`purged_before`） | 丢弃游标，全量重拉 |
| 400 | `too_many_rows` | 单次 push 行数超限 | 按 `SYNC_PUSH_MAX_ROWS` 分批 |
| 429 | — | 同步限流 | 按 `Retry-After` 退避 |

`400 invalid_cursor` 与 `410 resync_required` 对客户端的动作是同一件事：丢掉游标重拉。区别只是服务端能否解释原因。

### 游标反复失效的守卫

客户端对连续失效计数：第一次按原逻辑处理（丢游标 + 把本机数据全部标脏让下一轮 push 补回去），之后的重拉不再重复标脏（标脏会把整库重新推一遍，是风暴的主要放大器），超过 3 次就停下来报错，交给用户点「立即同步」。

不设这个守卫时，「拉 → 410 → 全量拉 → 推 → 拉 → 410」的循环能在一秒内打出几十个请求，最后把自己的账号打成 429。

## 冲突模型

同步是**最后写入者胜出**，但用修订号而不是时间戳判新旧：

- 同一行，两端都改：谁的 `client_rev` 大谁赢。`client_rev` 相等但内容不同时按内容应用并留日志。
- 服务端有的修订号更小 → 覆盖服务端行（正常的跨设备同步）。
- 服务端有的修订号更大 → 拒绝 `stale`，客户端放弃本机那次修改，等 pull 覆盖回来。面板单独计数提示，不静默丢弃。
- **删除是单向的**：墓碑不能被「未删除」的行复活。删除会话会级联删掉它的消息行。
- **新墓碑照样落库**：服务端没有这条会话时，`deleted=true` 的行**也**写成一条墓碑。离线期间「新建又删除」的会话，删除行可能先于创建行到达；不落墓碑时后到的创建会把它复活（用户删掉的东西自己回来了）。为任意 id 写墓碑并不比「为任意 id 创建会话」多给攻击者什么，两种都能预占 id、都能刷行，受同一套限流与行数上限约束。墓碑本身有保留期，过期会被回收（见上面的「墓碑过期回收与 410」）。

本机还有没推上去的内容时（`syncState` 为 pending 或 error），拉到的东西**不覆盖**本地：此时服务端那份是旧的。

## 客户端的调度

- 表级 hook 只负责**打标记**（`syncState = pending`），推送由明确时机触发：一轮生成结束、标签页隐藏、恢复在线、启动、以及用户改动会话（重命名 / 置顶 / 删除）。不是「每次写库都推一次」——流式生成期间每 800ms 写一次助手消息，按写入触发会把中间态反复上传。
- 拉下来的行必须走内部的同步写入路径，否则会被表级 hook 标成 pending 又推回去，形成拉/推无限循环。
- 长轮询超时**不算失败**：单次超时静默重试，连续 3 次才上报。浏览器冻结标签页会让定时器停走，恢复时立刻到期，把它当失败会误报「同步没保存」。
- 断网时停止发请求，等 `online` 事件重新排队；面板把断网显示成「会自动恢复」而不是「同步失败」。
- 标签页隐藏时不发长轮询（`timeout` 传 0）：挂一个 25 秒的请求，只会在切回来时立刻作废。
- 登出前有一次最后推送（2 秒预算），返回仍未推上去的行数，界面据此提示「这些内容会丢」。

## 对话侧水位 `sync_head`（服务端历史重建，灰度）

对话请求新增可选字段 `sync_head`（`ChatRequest`，整数、≥0），数值与 pull 游标 `v1:<version>` 中的 version 同源——即该用户的 `sync_counter.version`（**用户级**水位，`_head_version`），不是会话级 `seq`/`seq_counter`。前端在对话传输时只做透传：sync 引擎导出 `getSyncHead()`（内存里 pull 游标的数字部分，读不出形状就回 null 不发送），`chat-runs` 把它放进 `streamChat` 参数，请求体仍照常全量发送回放原文，本批不改客户端回放逻辑。

服务端只有在开关 `CHAT_SERVER_HISTORY_ENABLED` 开启、`sync_head` 与当前 head 相等、且当前会话按 `(id, user_id)` 归属当前用户并存在（非墓碑）时，才从 `message` 表按 `(conversation_id, seq)` 升序取最近窗口行重建历史；其余任何情况（含字段缺失、head 不等、会话不存在或不归属、副本形状对不齐）整批回落客户端回放。`sync_head` 是不可信整数，只用来选路径：填错回落，真正的归属判定在服务端双查，不经它授权。本节的写路径、发号与拉取语义本批不变——sync 依然只是镜像，服务端副本不是唯一权威（本轮未同步的提示词仍归客户端，见 [对话与流式事件](./chat.md#服务端历史重建灰度默认关闭) 的末尾规则）。重建适配与回落清单见 `app/services/server_history.py` 的模块 docstring，开关默认关的理由见 `docs/features/chat.md`。

## 相关源码

- `app/services/sync_service.py` — push / pull、发号、游标、拒绝判定
- `app/services/server_history.py` — 对话侧灰度：按 `sync_head` 从副本重建历史（默认关）
- `app/api/sync.py` — 两个端点与错误映射
- `app/schemas/sync.py` — 请求响应形状与拒绝原因枚举
- `app/services/sync_notifier.py` — 长轮询唤醒端口、进程内实现与 Redis pub/sub 实现
- `app/db/models/sync.py` — conversation / message / sync_counter 表
- `client-frontend/src/lib/sync/engine.ts` — 同步引擎主循环
- `client-frontend/src/lib/sync/mapping.ts` — 批次组装与远端覆盖判定
- `client-frontend/src/lib/sync/cursor-reset.ts` — 游标连续失效的计数与停止条件
- `client-frontend/src/lib/sync/long-poll.ts` — 长轮询超时的静默重试判定
