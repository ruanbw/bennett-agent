---
title: 权限与审批
description: 输入框里的权限选择如何落到执行闸门：权限模型、预设与自定义、无状态续跑、行业方案对照与安全边界。
---

# 权限与审批

审批解决的是「模型自作主张」：工具一旦执行，副作用就发生了。此前的做法是**每一次**写入或执行都停下来问一次，安全但啰嗦——用户很快会形成「无脑点批准」的肌肉记忆，审批反而失去意义。

这一版在输入框里加了一个权限选择器：用户先表达「本会话允许 Agent 做什么」，Agent 执行时只在越出授权范围时打断。审批从「每个动作一次」变成「一次意图表达 + 边界处的例外」。

## 先看行业怎么做

三类产品的取舍可以作为参照：

| 产品 | 机制 | 关键取舍 |
| --- | --- | --- |
| Claude Code | 会话级 permission mode（manual / acceptEdits / plan / auto / dontAsk / bypassPermissions）+ allow / ask / deny 规则 | 模式决定基线，规则叠加；deny 规则在所有模式下都生效，allow 规则不能穿透 deny |
| Cursor | Run mode（Auto-review / Allowlist / Run Everything）+ `permissions.json` 自然语言指令 + 沙箱 | 默认让沙箱承担隔离，分类器只处理越界调用；「运行一切」明确标注为接受风险 |
| Codex | `approval_policy`（on-request / never / granular）+ `sandbox_mode` | 审批策略与沙箱边界是两个独立维度，组合出不同自治等级 |

三条共同结论：

1. **执行权在应用，不在模型。** Claude Code 的文档写得很直白：权限规则由 Claude Code 执行，不由模型执行。模型可以「请求」，但不能「决定」。
2. **预设降低决策成本，自定义保留精确控制。** 只给复选框会让普通用户面对七个陌生开关；只给预设又会让高级用户被最粗的档位绑住。
3. **审批必须可恢复，且失败关闭。** 用户不回应、关页面、网络断开，都不能等价于同意。

本项目采用「预设 + 自定义」的轻量组合：不引入分类器（没有额外的模型调用与误判面），也不做跨项目的规则文件（当前是单部署会话级产品）。真正执行判定的是服务端的一个 capability，而不是提示词。

## 权限模型

权限与风险等级**正交**，不能互相替代：

- `RiskLevel` 回答「这次调用有多不可逆」，用于 UI 提示与兜底拦截；
- `Permission` 回答「用户是否已经预先授权这一类能力」，用于减少重复审批。

七个权限键（`app/runtime/permissions.py`）：

| 键 | 名称 | 覆盖的能力 | 默认 |
| --- | --- | --- | --- |
| `read` | 读取数据 | 读文件、搜索结果等只读内容 | 授予 |
| `write` | 写入文件 | 创建、修改、删除工作区文件 | 逐次询问 |
| `execute` | 执行命令 | 运行 shell、脚本、安装依赖 | 逐次询问 |
| `network` | 联网访问 | 搜索引擎、网页抓取、外部网络接口 | 授予 |
| `external` | 外部工具 | MCP 第三方 server 的工具 | 逐次询问 |
| `manage` | 环境管理 | 重置/销毁隔离执行环境 | 逐次询问 |
| `dangerous` | 高风险操作 | 不可恢复的破坏性操作 | 逐次询问，且不在任何预设里 |

默认授权是 `read + network`，与加入权限功能前的行为完全一致：只读与联网自动执行，写入/执行/外部工具仍然每次询问。

### 预设

| 预设 | 包含 | 适用场景 |
| --- | --- | --- |
| 每次询问（`ask`，默认） | `read` `network` | 审阅每一个有副作用的动作 |
| 标准（`standard`） | `read` `write` `network` | 让 Agent 改文件，但执行命令仍要确认 |
| 自动执行（`auto`） | `read` `write` `execute` `network` `external` | 长任务、减少打断 |
| 自定义（`custom`） | 任意组合 | 精确控制，或显式放开 `dangerous` |

`auto` 刻意不包含 `manage` 与 `dangerous`：即使选择「自动执行」，重置执行环境与高风险操作也应当逐次确认。要连它们一起放行，只能进入自定义并单独勾选，界面上这两项以红色呈现。

### 工具如何声明权限

`ManagedTool` 新增 `permissions` 元数据，登记在 `app/tools/__init__.py`：

| 工具 | 权限 |
| --- | --- |
| `tavily_search` | `network` |
| `sandbox_read_file` | `read` |
| `sandbox_write_file` | `write` |
| `sandbox_exec` | `execute` |
| `sandbox_reset` | `manage` |
| MCP 工具 | `external`（由 `RiskAnnotatingToolset` 统一补注解） |
| `ask_user_clarification` / `get_current_time` | 无 |

没有声明权限的写入类工具仍然会被风险等级拦下。这是有意的失败关闭：漏声明的后果是「多问一次」，而不是「静默放行」。

## 执行判定

闸门仍在 `app/runtime/approval.py` 的 `ApprovalGate.before_tool_execute`，判定顺序：

1. 工具声明的权限没有全部授予 → 拦；
2. 风险等级缺失或未知 → 拦；
3. `SAFE_WRITE` / `DANGEROUS`：如果工具声明了权限且已全部授予，视为用户预授权，放行；没有权限声明则仍拦；
4. 其余等级（`READ_ONLY` / `INTERACTIVE`）放行。

第 1 条对只读工具同样生效：用户取消「联网访问」后，搜索工具也应该先问一次，而不是因为风险等级是只读就绕过用户的明确选择。

权限集合通过 pydantic-ai 的 `deps` 传入，而不是 ContextVar：

```python
@dataclass(frozen=True)
class AgentRunDeps:
    permissions: frozenset[str] = field(default_factory=lambda: DEFAULT_PERMISSIONS)
```

`Agent` 用 `deps_type=AgentRunDeps` 装配，每轮 `run_stream_events(..., deps=AgentRunDeps(...))` 传入。同一个缓存 Agent 可以被不同会话、不同权限选择复用，装配期不固化任何人的授权。

## 一次完整的请求链路

```text
输入框选择权限
  → localStorage: bennett.permissions.v1.<session_id>
  → POST /api/chat { permissions: ["read","execute"], ... }
  → ChatRequest 校验权限键（未知键 422）
  → stream_chat_events 解析为 AgentRunDeps
  → ApprovalGate 按工具 metadata 判定
      ├─ 已授权 → 直接执行
      └─ 未授权 → 抛 ApprovalRequired
            → DeferredToolRequests → approval_required 事件
            → 客户端持久化待审批调用
            → 用户「批准一次」或「本次会话允许」
            → 续跑：approvals + approval_token + 更新后的 permissions
```

### 事件契约

`approval_required.tool_calls[]` 新增两个字段：

```json
{
  "type": "approval_required",
  "tool_calls": [
    {
      "tool_call_id": "call_1",
      "tool_name": "sandbox_exec",
      "args": "{\"command\":\"ls\"}",
      "description": "在用户自己的执行环境里跑一条 shell 命令……",
      "risk_level": "safe_write",
      "permissions": ["execute"],
      "permission_labels": ["执行命令"]
    }
  ],
  "approval_token": "<v3 回执串，格式见下>"
}
```

`approval_token` 是 HMAC 回执（`app/services/approval_token.py`），续跑时必须原样带回。
原因很直接：服务端无状态，闸门只看「这次调用被标记为已批准」，分辨不出那是用户点的批准
还是客户端编的。没有回执时，自己拼一条含工具调用的历史 + `approvals{id: true}` 就能执行
任意 `DANGEROUS` 工具。

回执的格式是 `v3.<iat>.<jti>.<mac>`，MAC 的输入是
`(user_id, session_id, iat, jti, 本次待批调用的 [id, 工具名, 规范化入参])`：

| 字段 | 作用 | 少它的后果 |
| --- | --- | --- |
| `calls` 三元组 | 绑定「用户看到并批准的那几条调用」 | 换一个工具、改一个参数，签名照样对得上——用户批的是 `ls`，执行的是 `rm -rf` |
| `s`（会话） | 回执只在这一轮 `session_id` 里有效 | 从旧会话泄漏出去的回执能在新会话里换成执行 |
| `iat` | 时效，窗口 `-60s ≤ now - iat ≤ APPROVAL_TOKEN_TTL_SECONDS` | 旧回执可以用到 `AUTH_SECRET` 轮换为止 |
| `jti` | 每份回执唯一的 16 字节随机数，用于一次性消费 | 同一份回执可以无限次原样重放 |

入参先规范化再进 MAC：客户端回放的是 JSON 文本、签发时是模型给的对象，`{"a":1}` 与 `{"a": 1}`
是同一个调用，不该因此判成伪造。

**一次性消费。** 验签通过后，服务端在 Redis 里 `SET approval:used:<user_id>:<jti> 1 NX EX <回执剩余寿命>`：
返回「已存在」就是重放，直接拒绝。用 `SET NX` 而不是「先读后写」，是因为后者在两个并发续跑
同时到达时会双双读到「不存在」然后都放行——那正是要堵的那条路。`EX` 取回执的剩余寿命而不是
固定值，记录与回执同时过期，键不会无界堆积。

**Redis 不可用时失败关闭。** 没有消费记录就无法区分「第一次使用」与「重放」，而这两种情况里
只有一种是安全的默认：拒绝续跑（`warn_throttled("approval_token", …)` 记一次降级指标和告警，
用户收到的是可重试的错误）。反过来放行等于把「一次性」变成「无限次」，代价不对等。

**校验顺序是刻意的**：版本/形状 → 时效 → 会话与内容 MAC → 一次性消费。错会话、错内容、过期
的请求都在写消费记录**之前**被拒，所以伪造者随手发一个错会话的回执，不会把合法用户那次
续跑要用的回执烧掉。

**取舍：续跑失败 = 重新审批。** TTL 默认 15 分钟（`APPROVAL_TOKEN_TTL_SECONDS`，下限 60），
过期、换了会话、回执已被用过、Redis 抖动，结果都是「这次续跑不成立，请重新发起本轮」。
这是刻意的：回执不是长期通行证，「挂着审批卡去开会，回来点批准却失败」换来的是「批准过的
东西不会在后台被无限重放执行」。如果某类部署确实需要更长的窗口，调 TTL 而不是放宽一次性
语义——后者没有第二个正确的默认值。

`v1`（只签 id 集合）与 `v2`（无时效/会话/`jti`）签出的回执一律失效：版本前缀已区分，
验签端只认 `v3`。

**这层的边界要先说清**：`permissions` 同样是客户端在请求体里声明的，服务端不保存「谁批准过什么」。
兜底有两层（见下节「权限上限」）：`PERMISSION_CEILING` 定部署上限，上限之内的
`execute` / `manage` / `dangerous` 还须持有近期 step-up grant。其余键在上限之内仍由客户端声明，
所以一个被攻陷的客户端声明上限内的普通权限就够了，不需要伪造审批。所以审批闸门防的是模型被诱导
（提示注入让它去调 `sandbox_reset`）、以及历史被篡改；不单独防本机客户端被攻陷。

`permissions` 是**尚未授予**的权限（已授予的会被过滤掉）：如果拦截来自未知风险等级而非权限，
这个列表为空，前端不会展示「本次会话允许」按钮——授了也解决不了这次拦截。

前端「本次会话允许」按 `permissions` 写回 localStorage，并把同一组键放进续跑请求。服务端无状态，不保存「谁批准过什么」；续跑请求里的权限列表就是这一轮的完整授权快照，而 `approval_token` 保证这份快照对应的调用确实是服务端发出来的。

缺失的审批决定仍然一律按拒绝处理。**关闭页面不等于同意。**

## 权限上限

`PERMISSION_CEILING`（逗号分隔，默认 `read,write,network,external`）是本部署允许授予的权限上限，客户端声明的权限与它求交，超出的部分等于没授予——对应的工具退回「逐次询问」。

**留空不是「全部允许」。** 空串或全空白会退到最小集合 `read + network`：默认上限保留沙箱读写与联网，但 `execute`（跑命令）、`manage`（重置执行环境）、`dangerous`（不可恢复操作不再逐次询问）默认不可由客户端声明。要放开它们必须由 operator 在配置里**逐项写出**七个键——这条策略的价值在于「必须是人的一次明确决定」，默认值（含「忘了配」这种默认）不能替人做这个决定。

这条配置补的是一个结构性缺口，不是锦上添花：服务端不保存「谁批准过什么」，而闸门在「工具声明的权限已全部授予」时直接放行。同一个源里的脚本（XSS）与用户在服务端眼里是同一个 cookie，所以看下面这两种情形：

- 上限曾经是「空 = 七个键全开」时，被攻陷的客户端只要发 `permissions: [read, write, execute, network, external, manage, dangerous]`，首轮就能让 `sandbox_exec` / `sandbox_reset`（`SAFE_WRITE` + `manage`）免审批执行，审批回执一次都用不上——一个被 XSS 的前端一步关掉了整个审批闸门。
- 默认上限不含 `execute` / `manage` / `dangerous` 后，同一份请求里这几个键被裁掉，`sandbox_exec` 与 `sandbox_reset` 必然弹审批卡。

**上限之内的高权限键还要 step-up 再认证。** `execute`、`manage`、`dangerous` 三个键只有在当前用户持有有效 step-up grant 时才会被保留：`POST /api/auth/step-up` 重新验证当前密码（成功 204），服务端在 Redis 写 `<redis_key_prefix>:stepup:<user_id>` = `1`，TTL 默认 300 秒（`AUTH_STEP_UP_TTL_SECONDS`）。聊天链路在每轮开始时先 async 查这份 grant，再把它作为布尔参数传进同步纯函数 `resolve_granted_permissions` 求交——已经在进行中的流不回溯，只在下一轮开始时重新判定。

- 有 grant 且上限含这三键 → 三键保留（如上限放开时那样预授权）。
- 无 grant（从未再认证、已过期、或 Redis 读不到）→ 三键按「未授予」剥掉，与超出上限是同一个既有语义：不报错，对应工具退回逐次审批。其余键（`read` / `write` / `network` / `external`）不经 step-up，只受上限约束。
- 有 grant 但上限不含某键 → 仍被上限剥掉。grant 不能突破 `PERMISSION_CEILING`；上限始终是更硬的那一层。
- Redis 不可用时失败关闭：端点写 grant 失败回 503「再认证暂不可用」，聊天求交读不到 grant 按无 grant 处理。

grant 只是「近期重新输过密码」的信号，不替代登录、不签发新 cookie、不刷新会话。它要堵的是「会话 cookie 还在、但人已经不在旁边」的那段时间里，客户端单方面把高权限键声明进来、上限内的人不再逐次确认。

同一条上限也约束「不带 deps」的路径：`AgentRunDeps()` 的默认授权与请求路径上「未传 `permissions`」共用 `default_granted()`，测试、evals 与未来的内部调用因此拿不到未经裁剪的默认集合。

## 失败关闭的几种情形

| 情形 | 行为 |
| --- | --- |
| 客户端不传 `permissions`（老客户端 / 脚本） | 使用默认 `read + network` |
| 客户端传 `[]` | 明确不预授权任何能力，连只读工具也先问 |
| 权限键拼错 | 422，并列出可选权限；静默忽略会让用户以为已授权 |
| 声明的权限超出 `PERMISSION_CEILING` | 超出部分按未授予处理（工具逐次询问），不报错 |
| 无 step-up grant 时声明 `execute` / `manage` / `dangerous` | 三键按未授予处理（工具逐次询问），不报错；其余键照常 |
| 有 step-up grant 但三键不在 `PERMISSION_CEILING` 里 | 仍按未授予处理——grant 不能突破部署上限 |
| Redis 读不到 grant | 失败关闭：按无 grant 剥掉三键，对话照常进行 |
| `PERMISSION_CEILING` 留空 / 全空白 | 退到最小集合 `read + network`，**不是**「全部允许」 |
| `PERMISSION_CEILING` 里写了不存在的权限 | 忽略并告警，不阻止启动 |
| 调用方不传 deps（`AgentRunDeps()`） | 用 `default_granted()`：默认授权同样被上限裁剪 |
| 工具没有权限声明但风险等级是写入 | 仍然逐次询问 |
| 工具没有风险等级 | 仍然拦，权限授予不能覆盖「未知」 |
| 审批决定缺失 | 按拒绝续跑，并明确告诉模型「是用户拒绝，不是工具坏了」 |

## 安全边界

- **权限不是身份。** 它只决定「工具能不能跳过审批」。沙箱租约、数据归属仍由服务端注入的 `user_id` 与 `session_id` 决定；模型编造不出作用域。
- **模型不能给自己授权。** 权限来自客户端请求体，模型只能发起工具调用，不能修改请求里的 `permissions`。
- **客户端也不能无限给自己授权。** `PERMISSION_CEILING` 是 operator 定的上界，客户端只能在上界之内收窄——这是本页唯一一条不依赖客户端诚实的规则。
- **权限不是安全边界本身。** 真正的边界是工具自己的输入校验与沙箱隔离。审批是给人一次机会看，不是给不安全性打补丁。
- **本机存储不等于服务端状态。** 权限存在 localStorage，按会话隔离；换设备需要重新选择。这是有意的：授权是「此刻这个人」的决定，不应静默跟随账号漫游。
- **审计仍在工具轨迹里。** 已授权而自动执行的调用照常出现在 `tool_call` / `tool_result` 事件与消息记录中，用户事后可以回看。

## 已知限制与后续方向

- 当前只有 allow（授予）与 ask（未授予）两态，没有 deny 规则。需要「无论怎么授权都禁止」时，应加一层 deny 清单，并保证 deny 优先于任何预设。
- 权限按会话存储，没有跨设备同步。若产品需要「同一账号在所有设备沿用授权」，应把权限放进服务端会话表，而不是同步 localStorage。
- 没有按命令内容细分的规则（例如「允许 `npm test`，不允许 `rm`」）。`sandbox_exec` 是整类授权；更细的粒度需要解析命令，误判面会显著上升。
- `dangerous` 允许被自定义勾选。若面向非隔离环境，应改为硬编码「始终逐次询问」，不提供开关。

## 相关源码

- `app/runtime/permissions.py` — 权限目录、预设、校验与 `AgentRunDeps`
- `app/runtime/approval.py` — 风险等级 + 权限的执行闸门
- `app/runtime/tool_registry.py` — 工具 `permissions` 元数据
- `app/tools/__init__.py` — 内置工具的权限声明
- `app/tools/mcp_client.py` — MCP 工具的 `external` 注解
- `app/services/approval_flow.py` — 审批事件与权限字段
- `app/services/agent_factory.py` — `deps_type=AgentRunDeps`
- `app/services/chat_service.py` — 每轮解析权限并传入 Agent
- `client-frontend/src/lib/permissions.ts` — 预设推导、会话级 localStorage
- `client-frontend/src/components/PermissionSelector.tsx` — 输入框权限选择器
- `client-frontend/src/components/assistant-ui/elements/approval-card.tsx` — 审批卡与「本次会话允许」

## 参考

- [Claude Code: Choose a permission mode](https://code.claude.com/docs/en/permission-modes)
- [Claude Code: Configure permissions](https://code.claude.com/docs/en/permissions)
- [Cursor: Run Modes](https://cursor.com/docs/agent/security/run-modes)
- [ChatGPT/Codex: Agent approvals & security](https://learn.chatgpt.com/docs/agent-approvals-security)
