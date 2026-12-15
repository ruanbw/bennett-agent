---
title: 对话与流式事件
description: 一轮对话怎么跑：服务端无状态、SSE 分帧、全部事件类型、审批续跑与三段超时边界。
---

# 对话与流式事件

`POST /api/chat` 是唯一的对话入口。它返回一条 SSE 流，流里是类型化事件；服务端不留会话状态，历史每轮由客户端全量回放。

## 服务端无状态，客户端持有历史

请求体（`app/schemas/chat.py:ChatRequest`）带完整消息列表：

```json
{
  "model": "provider/gpt-4o",
  "reasoning_effort": "high",
  "messages": [
    {"role": "user", "content": "帮我跑一下这个脚本"},
    {"role": "assistant", "content": "好的",
     "tool_calls": [{"tool_call_id": "call_1", "tool_name": "sandbox_exec", "args": "{\"command\":\"ls\"}"}]}
  ],
  "context_anchor": {"message_index": 1, "context_tokens": 4210},
  "session_id": "sess_abc123",
  "permissions": ["read", "execute"],
  "approvals": {"call_1": true}
}
```

服务端对历史有几条硬约束，它们同时是防注入的边界：

- `role` 只允许 `user` / `assistant`。`system` 会被当成系统提示词注入，所以直接拒绝。
- 必须以 `user` 开头、`user`/`assistant` 严格交替、正常请求以 `user` 结尾。续跑审批时允许以带 `tool_calls` 的 `assistant` 结尾。
- `tool_calls` 只能挂在 `assistant` 消息上，且只接受 `tool_call_id` / `tool_name` / `args` 三个字段——**不接受结果**。回放结果等于允许伪造「删除已成功」。
- 单条消息 ≤ 32000 字符、单条 thinking ≤ 64000 字符、消息条数 ≤ 100、历史总量 ≤ 400000 字符、单个工具入参 ≤ 64000 字符。
- 单条 assistant 消息最多 50 个工具调用、单个 `tool_call_id` ≤ 200 字符、单次请求最多 50 条审批决定（`MAX_REPLAYED_TOOL_CALLS`、`MAX_TOOL_CALL_ID_CHARS`）。
- `permissions` 最多 32 个键，未知键 422；缺失表示使用服务端默认授权，`[]` 表示不预授权任何能力。
- 非文本内容分片直接拒绝，而不是静默丢弃：附件必须走消息上的 `attachments`（只带 id），正文只发文本。
- `attachments` 只能挂在 `user` 消息上，单条 ≤ 6 个、整份历史 ≤ 24 个；服务端按 `(id, user_id)` 校验归属。

请求体校验失败一律 422，请求体不进对话流。`approvals` 里的 id 还必须能在历史里找到，否则同样 422——不在历史里的 id 会让 pydantic-ai 抛内部错误。历史转换层（`app/services/chat_history.py`）保留了一组等价检查作防御，它失败时下发 `error` 事件而不是 422。

## 附件：上传一次，历史每轮只带 id

输入框支持选择、拖拽、粘贴图片与 UTF-8 文本文件。分两步：

1. `POST /api/attachments?filename=…`，请求体就是文件的原始字节。服务端按「扩展名 + 魔数」
   双匹配判定类型（PNG/JPEG/GIF/WebP，或 txt/md/markdown/csv/json/log/yml/yaml/xml/tsv、
   py/ts/tsx/js/jsx/mjs/cjs/go/rs/java/c/h/cpp/cc/hpp/cs/rb/php/swift/kt/kts/scala/sql、
   sh/bash/zsh/toml/ini/cfg/conf/vue 等纯文本扩展名），
   流式写入临时文件后放进对象存储，返回附件 id。
2. 发消息时，用户消息带 `"attachments": [{"id": "…"}]`。服务端取出原件：图片作为
   `BinaryContent` 交给多模态模型，文本按文件名包成文本块内联进 prompt。

为什么不让客户端每轮把文件带在消息里：历史是全量回放的。一张 10 MB 的图片 base64 后约
13 MB，六张就会撞穿 32 MB 请求体上限，而且模型每轮都会重新收到同样的字节。上传一次、
消息只带 id，回放时服务端从对象存储读原件——请求体只有几百字节，换设备也能看到历史里的图。

附件是用户私有的：下载端点按 `(id, user_id)` 鉴权后代理原件，不存在与不属于当前用户
都返回 404。单次请求有总量上限（默认 40 MB，其中文本 256 KB）：附件会一次性读进内存
再交给模型，而且文本没有降采样的余地。上传成功但从未被聊天引用的孤儿对象（发送失败、关页面）由回收循环按
`ATTACHMENT_ORPHAN_RETENTION_HOURS` 删除。


## SSE 分帧

服务端在 `app/api/chat.py:to_sse_frame` 一处把事件序列化：

```text
data: {"type":"content","delta":"你"}

data: {"type":"done"}
```

`model_dump_json()` 的紧凑分隔符会把裸换行转义成 `\n`，所以一帧永远是一行 JSON，帧之间是一个空行。客户端按 `/\r?\n\r?\n/` 分帧、按 `\r?\n` 分行、剥掉 `data:` 前缀。

响应头有两处特殊处理：

| 头 | 原因 |
| --- | --- |
| `X-Accel-Buffering: no` | 否则反向代理会把流式输出攒成一整块，用户看不到逐字输出 |
| 删掉 `Connection: keep-alive` | sse-starlette 在合并响应头后仍无条件写入该头，HTTP/2 禁止它，网关会重置流 |

另外三个传输层约束：

- **单次 send 超时 30 秒**。半开连接下 `await send` 会无限阻塞，一直占着上游额度。
- **前端 60 秒空闲看门狗**。连续 60 秒没收到任何字节就中止请求并按「回复可能不完整」收尾。sse-starlette 默认每 15 秒发一条 `: ping` 注释帧，活着的连接不会真的静默这么久。
- **客户端单帧 1MB 上限**（`client-frontend/src/lib/chat-transport.ts:MAX_FRAME_BYTES`）。只发字节不发空行的坏上游会让缓冲区无界增长；超限时结束读取、把这一轮标成不完整，已收到的内容照常显示。

## 全部事件类型

判别键是 `type`，契约在 `app/schemas/events.py`。下表按前端要做的动作排列：

| `type` | 关键字段 | 前端动作 |
| --- | --- | --- |
| `thinking` | `delta` | 追加到思考块；第一次收到时记思考起点 |
| `content` | `delta` | 追加到正文；正文与思考是两块，不混排 |
| `tool_call` | `tool_call_id`、`tool_name`、`args` | 插入一条「运行中」的工具记录；同 id 不重复插入 |
| `tool_result` | `tool_call_id`、`tool_name`、`result`、`outcome` | 把同 id 记录改成完成态；`outcome` 决定显示成功还是失败 |
| `clarification` | `tool_call_id`、`question`、`options`、`allow_custom_input` | 弹出选项卡片；允许时带自定义输入框 |
| `approval_required` | `tool_calls[]`（含 `args`、`description`、`risk_level`、`permissions`、`permission_labels`） | 渲染审批卡片，**本轮到此结束**，等用户决定后续跑；「本次会话允许」把 `permissions` 写回会话权限 |
| `fallback` | `from_model`、`to_model`、`reason` | 显示一行「已切换到备用模型」；不拼进正文 |
| `compaction` | `strategy`、`dropped_messages`、`truncated_messages`、`used_tokens_before/after`、`limit_tokens` | 显示一行压缩提示（含省了多少） |
| `usage` | `context_tokens`、`context_window`、`context_limit_tokens`、`output_tokens`、`cache_read_tokens`、`timing` | 更新上下文预算进度条与计时药丸 |
| `error` | `message`、`retryable`、`code` | 显示错误；`retryable` 决定是否给「重试」按钮 |
| `done` | — | 标记本轮正常结束 |

`outcome` 有四态：`success`、`failed`、`denied`、`interrupted`。前端不能把隔离后的错误文案当成一次成功调用。

事件流必以 `done` 或 `error` 收尾。

### 三个字段的口径陷阱

- `context_tokens` 是**最后一次请求**的 prompt token，不是本轮累加。
- `context_limit_tokens` 才是后端判超限时用的上限，与 `context_window` 不是一回事；预算按主模型算，备用模型接手的轮次它为空，前端退回窗口口径。
- `cache_read_tokens` 是 `context_tokens` 的子集，不是额外开销。

同一份提取出的用量在服务端分三路：下发 `usage` 事件给浏览器、累进进程内计数器（`chat_prompt_tokens_total` / `chat_completion_tokens_total`，重启归零、只作观测）、以及落一行持久账本 `usage_ledger`（权威记录，带 `user_id` 与会话标识 `session_id`）。账本落库是 best-effort（`app/services/usage_ledger.py`）：写失败只记日志，不影响本轮的 `usage` 事件与 `done` 收尾；上游没回 usage 时三路一起跳过，不补 0。账本按月汇总从 `GET /api/usage/me` 读（口径与分工见 [可观测性](../ops/observability.md)）。

上游瞬时失败的同模型重试是额外一次完整 prompt 计费：重试前会把那次尝试已产生的用量并进本轮（`merge_turn_usage`），所以 `billed_prompt_tokens` / `output_tokens` 是各次尝试之和，`context_tokens` 仍只取最后一次请求的上下文快照。进程内计数器与账本用的是同一份合并后的数。

计时（`usage.timing`）七个字段是同一个块：没量到就整块缺席，前端绝不补 0——`0 tok/s` 会被读成模型卡住。`tool_ms` 无工具时是真实的 0；`ttft_ms` 是各步首字延迟的平均值，一步都没量到就为空；`decode_ms` 与 `decode_tokens` 成对出现，只统计至少两个分片的步——单分片等于整段一次到达，拿它当分母会算出无穷 tok/s。

## 审批：只能分两段

SSE 是单向的，服务端无状态，所以「等用户点批准」不能靠阻塞。pydantic-ai 的机制是：需要批准的调用不执行，本轮输出变成 `DeferredToolRequests`，服务端把它翻成 `approval_required` 事件（`app/services/approval_flow.py`），**本轮到此结束**。

拦下调用的闸门是 `app/runtime/approval.py` 的 `ApprovalGate.before_tool_execute`：工具声明的权限没有全部授予、或风险等级为 `safe_write` / `dangerous` 且未被预授权时，执行前抛 `ApprovalRequired`；`ctx.tool_call_approved is True` 时直接放行，不再看等级（否则「批准了仍被拦」会让续跑死循环）。事件里的 `description`、`risk_level`、`permissions` 与 `permission_labels` 由 `app/services/approval_flow.py` 向 `ToolCatalog` 查得——参数常常看不出后果，而用户需要知道放开哪一项权限。

客户端要做的：

1. 把 `tool_calls` 原样持久化（含 `tool_call_id`、`args` 与 `permissions`）。
2. 用户逐条决定；选择「本次会话允许」时，把该调用需要的权限并入会话权限（`client-frontend/src/lib/permissions.ts`）。
3. 续跑时把决定放进 `approvals`（`tool_call_id` → 布尔），把更新后的 `permissions` 一起发回，并把带 `tool_calls` 的那条 assistant 消息原样回放。

服务端怎么认这是续跑：**看历史形状**——`approvals` 非空且历史最后一条是 assistant。只看 `approvals` 不够：客户端可能顺手带上旧审批记录，那种应按普通请求处理。

真正决定「要补哪些结果」的也是历史：`all_deferred_ids()`（`app/runtime/approval.py`）扫出「有调用、没有对应结果」的 `tool_call_id`，逐个从 `approvals` 取值，缺的填 `ToolDenied`。带了决定但历史里没有悬空调用时按普通请求处理，只记一条 WARNING。

两条硬规则：

- **缺失的决定一律按拒绝处理。** 关掉页面不能等于同意删除。
- 拒绝也要显式回灌 `ToolDenied`，并附一句「是用户拒绝、不是工具坏了」——否则模型会重试同一个调用（再弹一次审批框），或者编一个「已完成」的回答。

逐条拒绝时可以附一段理由（`approval_reasons`：`tool_call_id` → 字符串），模型收到的是原拒绝文案加上定界块里的理由（`【用户拒绝理由开始】…【用户拒绝理由结束】`，正文自带的同名定界符会被中和），并被要求不要换个说法重试同一件事；没填理由时文案与从前逐字一致。前端只在这一条选了「拒绝」时展开输入框（点「全部拒绝」不带理由，这是已核定的取舍），且只发送 trim 后非空的被拒条目。服务端单条上限 500 字符，超长截断不报错；理由只对拒绝条目生效，批准条目与未知 `tool_call_id` 的理由一律忽略。理由不进 `approval_token` 签名（回执仍只签 id、工具名与入参），也不落 `tool_audit`（拒绝审计照常只存参数哈希，见[安全设计](../design/security.md)）。

审批续跑是分段续跑：批准后服务端只执行那批被拦下的调用，模型接着往下走。审批轮次的帧顺序是 `usage` → `approval_required` → `done`：先说本轮用量，再确认要做什么。

## 澄清提问

澄清也是一个工具（`ask_user_clarification`），但事件层把它翻译成独立的 `clarification` 事件，客户端不必知道这个工具名。

校验规则只有一份实现（`app/runtime/clarification.py:normalize_clarification`），工具层与事件翻译层共用——规则写两处会出现「工具报错但弹窗已经弹了」，模型带新 `tool_call_id` 重试会绕过去重，用户看到两个弹窗。

规则：问题非空且 ≤ 500 字符，选项 2~10 个、每个 ≤ 100 字符，去重保序。`allow_custom_input` 默认允许。

一轮里同一个 `tool_call_id` 只弹一次（`seen_clarification_ids` 去重）。意图确认工具的结果事件不下发——它是 agent 循环的内部细节。

## 错误码与可重试性

`error` 事件的 `code` 只有三个取值，`retryable` 只决定客户端是否显示重试按钮：

| `code` | 含义 | 可重试 |
| --- | --- | --- |
| `context_overflow` | 上下文超限，重试必败 | false |
| `model_unavailable` | 模型已停用或不存在 | false |
| `internal_error` | 服务端自身出错（附错误编号） | true |

`code` 为空的路径是「没有归类结论」的失败：上游异常时 `retryable` 由状态码决定（400/401/403/404 为 false——同一个请求再发结果不变，其余为 true）；超出单轮总时长时为 true；历史非法时为 false。

内部异常原文只进日志，回给用户的只有一个 12 位错误编号（`_new_error_id()`）——异常原文可能含上游 URL、provider 上下文乃至密钥。

上游错误文案按状态码映射：400/404 →「模型不可用，请更换模型」，401/403 →「上游认证配置问题，请联系管理员」，429 →「上游限流，请稍后重试」，5xx 与超时 →「服务暂时不可用，请重试」。

## 备用模型切换

主模型返回 5xx / 429 / 超时 / 连接失败时自动切备用模型，并下发 `fallback` 事件。401/403/400/404 不切：同一套凭据或请求本身的问题，换模型也救不回来。

切换只发生在流打开阶段（中途失败不接管）。事件带 `reason` 类别短语（「上游限流」「上游 503」「请求超时」「连接失败」），上游错误原文只进日志。

静默切换会让能力差异被误判成模型变差，所以这件事必须可见。

## 标题生成

`POST /api/chat/title` 单独一个端点：把首条提示词交给一个不挂工具的专用 agent，产出 ≤ 20 字的标题。请求体允许 8000 字符（`MAX_TITLE_PROMPT_CHARS`），进模型前先截到 500 字符（`MAX_TITLE_INPUT_CHARS`）。

- 标题是装饰：上游超时只有 10 秒（`TITLE_TIMEOUT_SECONDS`），远小于流式的 120 秒空闲超时。
- 失败一律退回首行截断（15 字），再不行就是「新对话」，不冒泡给用户。
- 前端是 fire-and-forget：失败保留占位标题。

## 三段超时边界

| 边界 | 值 | 位置 | 语义 |
| --- | --- | --- | --- |
| 单轮总时长 | 600 秒 | `chat_service.TOTAL_STREAM_BUDGET_SECONDS` | 本轮对话的总体上界。超时中止并提示「生成超时，请重试」 |
| 上游空闲超时 | 120 秒 | `MODEL_UPSTREAM_TIMEOUT` | 多久没收到**数据**就放弃。不是总时长，长流式输出不会被切断 |
| 单次 send 超时 | 30 秒 | `chat.py:SSE_SEND_TIMEOUT_SECONDS` | 半开连接的兜底，防止 `await send` 无限阻塞占着上游额度 |

600 秒这一道是必要的外层上界：上游超时只管「多久没收到数据」，叠加 SDK 与网关的重试后，单轮仍可能拖到十几分钟。

重试规则：只在**还没向客户端产出任何事件**时才重试，`MAX_STREAM_ATTEMPTS = 2`（共 2 次尝试，即 1 次重试），退避 0.5 秒；只针对 5xx / 超时 / 连接类错误，429 不重试——再打一次只会加深限流。产出过事件再重试会让正文重复、有副作用的工具跑两次。

## 服务端历史重建（灰度，默认关闭）

开关 `CHAT_SERVER_HISTORY_ENABLED` 默认 **关**：关时本节整段不生效，历史仍由客户端回放的 `messages` 提供，行为逐字不变（`sync_head` 字段被忽略）。打开后，请求带 `sync_head` 且以下条件全成立时，服务端改用 sync 副本里已有的消息行按 `(conversation_id, seq)` 升序重建历史（`app/services/server_history.py`），下游的附件解析、上下文预算、压缩与转换全部吃这份重建结果；任一不成立整批回落回放：

1. `sync_head` 与当前用户的服务端 head 相等。head 是**用户级**水位（`sync_counter.version`，即 pull 游标 `v1:<version>` 的数字部分，`sync_service._head_version`），不是会话级数——会话内 `seq_counter` 只是发号计数，客户端无从知道它与服务端是否一致；用户级相等才证明客户端已经拉到服务端产生过的全部行。别的设备动过任何会话，head 就前进、这里自动回落，这是保守的那一侧。
2. 当前会话（`session_id`）在服务端存在、归当前用户且不是墓碑。归属按 `(id, user_id)` 双查（与 pull 同口径）；别人的 id 与「不存在」不作区分。`sync_head` 本身是不可信整数，只能触发路径选择，填错就回落，不构成越权面。
3. 副本形状能无歧义地适配成与回放等价的 `ChatMessage` 列表。适配镜像前端 `toReplayable` 的刻意取舍：不回放 `thinking`、不回放已执行的工具轨迹（那是展示记录，发了会变成悬空调用）、正文先剥结尾系统提示再判空、空 assistant 合成与前端逐字相同的占位/澄清文本、附件只留 id；形状对不齐（类型损坏、单条超字段上限、附件总数超整份上限等）整批回落，由客户端回放自带的裁剪兜底。

两处末尾规则是 local-first 的关键：

- **普通请求**：本轮提示词在发送瞬间还只是本地记录（sync push 是事后触发），副本里没有它。副本以 assistant 结尾时，只借请求体**末一条** user 消息补当前提示词，前缀历史以副本为准（请求体里的回放前缀被忽略，但仍照常过 pydantic 校验）；副本已以同一条提示词结尾（同步后重试）则直接用副本、不重复追加。副本尾部是另一条 user 说明两边已分叉，回落。
- **审批续跑**：要求副本末行正是那条待审批 assistant 行，用它的 `payload.approval.toolCalls` 合成末条消息（正文恒空、只带工具调用，与客户端回放的合成助手消息同形），且调用 id 集合须与 `approvals` 完全一致。重建历史照常走回执验签与 `build_resume_results_for` 的悬空判定——同样是指这份历史，两条路径的判定对象不变。
- **窗口**：取最近 30 行，与前端 `HISTORY_LIMIT` 同值同理回放只取最近 30 条。`seq` 空洞（块发号留号、墓碑删过的中间行）按升序自然跳过。重建时请求体带的 `context_anchor` 下标指的是回放数组的位置，与重建窗口不是同一份数组，故丢弃锚点退回从零估算最终历史；回落回放时锚点保持原样。
- **上限**：最终历史（无论来源）在 `stream_chat_events` 入口按 `MAX_HISTORY_CHARS` 同口径复查（`content` + `thinking` + 工具调用三字段），与入口对请求体的校验共用同一点——副本不受请求体字符上限，只查请求体等于给重建路径漏一道。

默认关的理由：这条路径改的是「模型看到的历史由谁提供」，一旦适配有细微不一致，症状会是模型答非所问而不是明确报错。一期先灰度观察重建与回放的转换一致性与回落率再考虑默认打开；并且一期客户端仍全量发送回放原文（回落路径与兼容校验都要它），所以 §4.3 展望里的四笔债——40 万字符回放带宽、token 估算、上下文锚点、审批验签——本期**一笔都还没有真正退掉**，只是把「服务端能按副本重建出与回放等价的历史」这条地基打好（锚点在重建路径上直接不用是这条路上第一个变化）。

## 后台运行（灰度，默认关闭）：断开续看

设计见 [后台运行与长任务](../design/background-runs.md)。开关 `CHAT_BACKGROUND_RUNS_ENABLED` 默认 **关**：关时本页前面所有行为逐字不变（同一条同步流、断开即终止）。打开后一轮对话变成服务端一个可断开续看的 **run**：

- 发起仍是 `POST /api/chat`（或 `POST /api/chat/runs` 回 202 不流式）。生成在服务端的 detached 任务里跑，当前连接只是个观看者：**关页面、切后台被回收、网络抖动都只断观看，不再把这一轮作废，工具也不会重跑第二次。**
- 每条事件先落服务端事件日志（Redis List，seq 从 1 起等于下标 +1，保留期默认 24h），再推给当前观看者。响应头带 `X-Chat-Run-Id`；老客户端不认这个头也没关系（回退到该用户唯一的在途 run 做绑定）。
- 刷新/重进会话时，前端按记录里落库的 run 标识和游标调 `GET /api/chat/runs/{id}/events?after_seq=N` 续看：先回放、再跟随，直到终态或停在审批等待段尾。日志过期回 410，客户端改读快照 + 同步消息。
- 审批仍是两段式，只是两段绑同一行：段尾进 `waiting_approval`，决定后用同一条续跑请求（带 `run_id`）起新段，seq 在 run 内连续。一用户同时只有一个在途 run（已有时新发起回 409）。
- 总时限从 600 秒换成 run 的 `deadline`（默认 3600 秒，由 `CHAT_BACKGROUND_RUN_MAX_SECONDS` 控制），并被沙箱硬 TTL 双 cap 收窄；段内仍是既有流式生成，预算参数只是把线拉到 run 剩余时长。
- 取消已落地：点「停止」会先调 `POST /api/chat/runs/{id}/cancel` 记下取消意图，再断本地观看；执行器在下一个分片检查点把 run 收尾成 `cancelled`（正在跑的单条工具调用不会被立即掐断）。请求超时或调不通也会断本地观看，服务端意图以 DB 为准。
- 沙箱回收已排除在途 run 的用户，worker 死亡由启动清扫按存活键判死；跟随唤醒仍是轮询，常驻死亡检测与 pub/sub 唤醒留待后续。

## 相关源码

- `app/api/chat.py` — SSE 端点、模型白名单校验、思考等级校验、事件序列化
- `app/api/chat_runs.py`、`app/services/chat_run_service.py` — 后台 run 端点与 detached 编排（灰度）
- `app/schemas/chat.py` — 请求体契约与全部输入边界
- `app/schemas/events.py` — 事件类型定义（判别键 `type`）
- `app/services/chat_service.py` — 预算、压缩、历史转换、重试、事件产出的编排
- `app/services/event_translation.py` — pydantic-ai 流事件 → `ChatEvent`
- `app/services/approval_flow.py` — 审批事件构造与续跑结果
- `app/services/chat_history.py` — 客户端历史 → pydantic-ai 消息序列
- `app/services/server_history.py` — 灰度：从 sync 副本重建历史（默认关，回落回放）
- `app/services/upstream_errors.py` — 上游错误分类与用户文案
