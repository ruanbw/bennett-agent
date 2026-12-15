---
title: HTTP 端点目录
description: 66 个 HTTP 端点的路径、鉴权、限流与请求响应模型字段，附最小 curl 走查。
---

# HTTP 端点目录

这页是查阅用的清单：每个端点的路径、鉴权要求、限流桶、请求与响应模型，以及每个字段的类型与含义。
契约与取舍写在 [API 与 SSE 契约](../design/api.md)。

## 怎么用这份目录

- 按模块分节，每节一张表。`鉴权` 列写的是依赖注入里的当前用户判定：`无` = 公开端点，`Cookie` = `current_active_user`，
  `admin` = `current_admin`，`superadmin` = `current_superadmin`。
- `请求 → 响应` 列给模型名，字段说明在同名的模型小节里；`—` 表示该端点的请求或响应没有结构化 body。
- `限流` 列的配额是 `app/config/settings.py` 的默认值，部署时用对应环境变量改，`0` 表示不限流。
- 本页覆盖 66 个路由处理器：`app/api/*.py` 里的 65 个 `@router` 处理器，加上 fastapi-users 生成后保留的
  `POST /api/auth/logout`。`GET /api/chat/runs` 与 `GET /api/chat/runs/active` 是同义路径，合并在同一行，
  所以表内是 65 行方法/路径。
- 全部路径以 `app/api/*.py` 里各 router 的 `prefix` 为准拼接：`/api/auth`、`/api`（chat 与 capabilities）、
  `/api/attachments`、`/api/usage`、`/api/sandbox`、`/api/sync`、`/api/admin`（另含同前缀的
  `/api/admin/system-config` 与 `/api/admin/tool-audit`），以及不带前缀的运维端点。
- 非 production 环境可以打开 `/docs`、`/redoc`、`/openapi.json` 直接试（`ENABLE_API_DOCS` 控制，production 默认关闭）。

## 通用约定

### 认证

会话是服务端状态，不是 JWT：登录成功后由服务端写一个 HttpOnly cookie（`AUTH_COOKIE_NAME`，默认 `bennett_session`），值是 `access_token` 表里某一行的凭据，登出、改密、封禁、改角色都能立刻让它失效。

401 表示没有有效登录态（cookie 缺失、过期或用户已停用），403 表示登录了但权限不够。前端靠这个区分「重新登录」与「找管理员」。用 curl 调试时要 `-c` 存 cookie、`-b` 回传：

```bash
curl -c cookie.txt ...   # 登录，把 Set-Cookie 存下来
curl -b cookie.txt ...   # 后续请求带上它
```

### 错误响应

| 状态码 | 来源 | body |
| --- | --- | --- |
| 400 / 403 / 404 / 409 / 410 / 429 / 502 / 503 | `HTTPException` | `{"detail": "..."}`，部分带机器可读的 `code=...` 后缀 |
| 413 | `MaxBodySizeMiddleware` | `{"detail": "请求体过大，已拒绝"}` |
| 403（跨站） | `OriginGuardMiddleware` | `{"detail": "跨站请求被拒绝"}` |
| 422 | FastAPI 请求体校验 | pydantic 的逐字段错误列表 |
| 500 | 未捕获异常处理器 | `{"detail": "服务器内部错误，请重试（错误编号 <id>）", "error_id": "<id>"}` |

500 的 `error_id` 与响应头 `X-Request-ID` 同值。异常原文（可能含 SQL、路径、凭据）只进日志。
SSE 对话是例外：HTTP 已经返回 200，失败在流里以 `{"type":"error"}` 事件下发，见 [API 与 SSE 契约](../design/api.md)。

请求体硬上限是 `MAX_REQUEST_BODY_BYTES`（默认 32 MiB），超限在读取阶段就返回 413，body 不会被读进内存。

### 限流

| 桶 | 键 | 默认配额 | 端点 |
| --- | --- | --- | --- |
| 认证 | `<路径末段>:<来源 IP>`（login、register、reset-password、mfa/verify 各自分桶；IPv6 按 /64 归并） | 10 / 分钟 | `POST /api/auth/login`、`POST /api/auth/register`、`POST /api/auth/reset-password`、`POST /api/auth/mfa/verify` |
| 对话 | `chat:user:<id>` | 30 / 分钟 | `POST /api/chat`、`POST /api/chat/title`、`POST /api/chat/suggestions`、`POST /api/chat/runs`、`POST /api/chat/runs/{run_id}/cancel`、`POST /api/chat/runs/{run_id}/approvals` |
| 改密 + step-up + MFA 管理 | `change-password:user:<id>`（共用同一桶） | 5 / 分钟 | `POST /api/auth/change-password`、`POST /api/auth/step-up`、`POST /api/auth/mfa/setup`、`POST /api/auth/mfa/confirm`、`POST /api/auth/mfa/disable` |
| 同步 | `sync:user:<id>` | 120 / 分钟 | `POST /api/sync/push`、`GET /api/sync/pull` |
| 附件上传 | `attachment:user:<id>` | 30 / 分钟 | `POST /api/attachments` |

另有两条独立的计数，不与上面五个桶共用配额：

- 账号登录失败：`account:<user_id>`，`ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR`（默认 20，固定一小时窗口）。密码错误与
  `mfa/verify` 验证码错误共用同一个桶；只在**失败分支**计数。打满后该账号的后续尝试在验密前就被拒（正确密码/验证码
  同样被挡），响应不变
  （登录仍是 400 `LOGIN_BAD_CREDENTIALS`、第二步仍是统一 401），只在日志与指标里多一条 `account_locked`。
- 在途对话流：`{redis_key_prefix}:inflight:user:<user_id>`，单账号最多 3 条同时进行中的 SSE（`CHAT_MAX_INFLIGHT_STREAMS`），
  超限 429、`Retry-After: 5`；只挂在 `POST /api/chat` 的非后台路径（灰度开关关闭时的默认同步流）。后台 run 不占
  这个名额，改由「每用户一个在途 run」约束；其续看连接另按每个 run 的 `CHAT_BACKGROUND_RUN_MAX_FOLLOWERS`
  （默认 3）限，超限同样 429。

被限流时返回 429。速率桶的 429 带四个响应头（在途流与续看上限只保证 `Retry-After`）：

```text
Retry-After: 12
X-RateLimit-Limit: 30
X-RateLimit-Remaining: 0
X-RateLimit-Reset: 12
```

`X-RateLimit-*` 在 CORS 的 `expose_headers` 里显式放行，浏览器端才读得到。
计数默认存 Redis（跨实例共享配额），Redis 不可用时按 `RATE_LIMIT_ON_REDIS_ERROR` 处置。

### 分页与游标

- `GET /api/admin/users` 用 `limit` / `offset`，响应里的 `total` 是**筛选后**的总数。
- `GET /api/sync/pull` 用不透明游标：响应给 `cursor`，客户端原样回传；`has_more` 为真时同一行可能重复返回，
  客户端必须幂等。游标格式变化时旧游标会被识别成不认识（400 `invalid_cursor`），指向未来的游标是 410 `resync_required`。

## auth（`app/api/auth.py`，prefix `/api/auth`）

| 方法 | 路径 | 鉴权 | 限流 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- | --- |
| POST | `/api/auth/login` | 无 | IP 桶 | 表单 → 204（未启用 MFA）/ 200 `MfaRequiredResponse`（已启用 MFA） | 必须发 `application/x-www-form-urlencoded`，字段 `username`（填邮箱）与 `password`；发 JSON 直接 422，凭据错误 400；已启用两步验证时密码正确也不发 cookie，只回半程信号 |
| POST | `/api/auth/mfa/setup` | Cookie | 账号桶（与改密共用） | — → `MfaSetupResponse` | 生成新的待确认 TOTP secret（明文只回这一次，以未启用态落库）；重复调用覆盖旧待确认值；已启用时 409 `MFA_ALREADY_ENABLED` |
| POST | `/api/auth/mfa/confirm` | Cookie | 账号桶（与改密共用） | `MfaConfirmRequest` → 204 | 六位验证码对了才启用；错 400 `MFA_BAD_CODE`（可重试），未 setup 400 `MFA_NOT_SETUP`，已启用 409 |
| POST | `/api/auth/mfa/verify` | 无（凭半程令牌） | IP 桶 | `MfaVerifyRequest` → 204 | 登录第二步：半程令牌 + 验证码换会话 cookie（走与正常登录同一条发会话路径）；一切失败统一 401 `LOGIN_BAD_CREDENTIALS`；验证码失败计入该账号登录失败计数 |
| POST | `/api/auth/mfa/disable` | Cookie | 账号桶（与改密共用） | `MfaDisableRequest` → 204 | 当前密码 + 验证码双因子都对才关并清 secret；密码错 400 `MFA_BAD_CREDENTIALS`、码错 400 `MFA_BAD_CODE`、未启用 400 `MFA_NOT_ENABLED` |
| POST | `/api/auth/logout` | Cookie | 无 | — → 204 | 删掉 `access_token` 表里那一行，该会话立刻失效；不带 cookie 时 401 |
| POST | `/api/auth/register` | 无 | IP 桶 | `UserCreate` → 202 空 body | 邮箱已存在也返回 202（不做邮箱枚举）；密码不达标 400；`REGISTRATION_ENABLED=false` 时 403 |
| POST | `/api/auth/change-password` | Cookie | 账号桶 | `PasswordChangeRequest` → 204 | 必须验证当前密码；成功后该账号全部会话（含本次）立即失效 |
| POST | `/api/auth/reset-password` | 无（凭令牌） | IP 桶 | `PasswordResetRequest{token, password}` → 204 | 凭管理员线下转交的重置令牌设置新密码（无邮件、无按邮箱自助申请入口）；令牌无效/过期/已消费/封禁统一 400 `RESET_PASSWORD_BAD_TOKEN`，强度不合规 400 `RESET_PASSWORD_INVALID_PASSWORD: <reason>`；成功后全部会话失效；有效期 3600 秒、一次性 |
| POST | `/api/auth/step-up` | Cookie | 账号桶（与改密共用） | `StepUpRequest` → 204 | 重新验证当前密码，成功后在 Redis 写短时 grant（TTL 默认 300 秒）；密码错 401 `LOGIN_BAD_CREDENTIALS`，Redis 不可用 503；不签发新 cookie、不刷新会话 |
| GET | `/api/auth/me` | Cookie | 无 | — → `UserRead` | 前端启动时用它判断登录态；`role` 每次请求都从库里读 |

登录与登出的成功状态码都是 204（cookie transport 的约定），响应里没有 body，会话在 `Set-Cookie` 里。唯一例外是已启用两步验证账号的登录第一步：200 + 半程信号 JSON（下表模型），没有 `Set-Cookie`——拿到它不等于已登录，必须再走 `mfa/verify`。

### `UserCreate`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `email` | EmailStr | 是 | 登录名，同时是账号唯一键 |
| `password` | str | 是 | 12–128 个字符（`MIN_PASSWORD_LENGTH` / `MAX_PASSWORD_LENGTH`） |
| `is_active` | bool \| null | 否 | 默认 `true`。落库前被 `safe=True` 的 `create_update_dict()` 剔除，传了也不生效 |
| `is_superuser` | bool \| null | 否 | 默认 `false`，同上被剔除：注册接口无法自封管理员 |
| `is_verified` | bool \| null | 否 | 默认 `false`，同上被剔除 |

### `UserRead`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `id` | UUID | 用户主键 |
| `email` | str | 邮箱 |
| `is_active` | bool | `false` 即已封禁 |
| `is_superuser` | bool | 由 `role` 派生，`role >= admin` 时为真 |
| `is_verified` | bool | 没有邮箱验证流程；管理员建号时置真 |
| `role` | str | `user` / `admin` / `superadmin`，鉴权以它为准而不是 `is_superuser` |
| `totp_enabled` | bool | 是否已启用 TOTP 两步验证；只回布尔位，secret 绝不进任何响应 |

### `PasswordChangeRequest`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `current_password` | str（1..128） | 是 | 当前密码；错则 400 `CHANGE_PASSWORD_BAD_CREDENTIALS` |
| `new_password` | str（1..128） | 是 | 与当前密码相同则 400 `CHANGE_PASSWORD_SAME`；长度与强度走与注册同一条校验 |

### `MfaSetupResponse` / `MfaRequiredResponse`

| 模型 | 字段 | 类型 | 含义 |
| --- | --- | --- | --- |
| `MfaSetupResponse` | `secret` | str | 本次生成的待确认 TOTP secret（Base32）；明文只出现在这一次响应，前端展示后不得持久化 |
| `MfaSetupResponse` | `otpauth_uri` | str | `otpauth://totp/...` 导入 URI（发行方 `Bennett Agent`、账号名为邮箱）；前端只展示文本，无二维码 |
| `MfaRequiredResponse` | `mfa_required` | bool（恒 true） | 登录第一步回的半程信号：密码对了但还没登录 |
| `MfaRequiredResponse` | `mfa_token` | str | 短期半程令牌（HS256 JWT，`aud=bennett:mfa-login`，只带 `sub`；TTL 由 `AUTH_MFA_TOKEN_TTL_SECONDS` 决定，默认 300 秒），只用于 `mfa/verify` |

### `MfaConfirmRequest` / `MfaVerifyRequest` / `MfaDisableRequest`

| 模型 | 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- | --- |
| `MfaConfirmRequest` | `code` | str（1..16） | 是 | 六位验证码（可带空格/连字符，服务端归一化）；账号由会话 cookie 决定 |
| `MfaVerifyRequest` | `mfa_token` | str（1..2048） | 是 | 登录第一步回的半程令牌（`sub` 决定账号，与重置令牌 `aud` 隔离、混用即 401） |
| `MfaVerifyRequest` | `code` | str（1..16） | 是 | 六位验证码（±1 步窗口） |
| `MfaDisableRequest` | `password` | str（1..128） | 是 | 当前密码（双因子之一） |
| `MfaDisableRequest` | `code` | str（1..16） | 是 | 六位验证码（双因子之二）；两项都对才关 |

### `StepUpRequest`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `password` | str（1..128） | 是 | 当前账号密码（会话 cookie 对应的账号）；错则 401 `LOGIN_BAD_CREDENTIALS`（与登录失败同口径）。成功 204、空响应体，并在 Redis 写 grant（`<redis_key_prefix>:stepup:<user_id>` = `1`，TTL 默认 300 秒）；Redis 写不进则 503「再认证暂不可用」。grant 只决定聊天求交时 `execute` / `manage` / `dangerous` 是否保留，仍受 `PERMISSION_CEILING` 约束 |

## chat（`app/api/chat.py`，prefix `/api`）

| 方法 | 路径 | 鉴权 | 限流 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- | --- |
| GET | `/api/models` | Cookie | 无 | — → `ModelListResponse` | 库已接管时只列已启用且当前角色有权使用的模型（按各模型的 `min_role` 门槛过滤，读库、不走缓存），否则回落到网关的模型列表 |
| POST | `/api/chat/title` | Cookie | 账号桶 | `TitleGenerateRequest` → `TitleGenerateResponse` | 由首条提示词生成极简会话标题 |
| POST | `/api/chat/suggestions` | Cookie | 账号桶 | `StartSuggestionsRequest` → `StartSuggestionsResponse` | 按最近会话生成起步建议；没有历史或生成失败时返回空列表，前端用内置示例兜底 |
| POST | `/api/chat` | Cookie | 账号桶 | `ChatRequest` → SSE 流 | `text/event-stream`；模型不在白名单 400，一个模型都没启用 503；模型存在但当前角色无权使用时以 `error` 事件拒绝（「当前角色无权使用该模型」），主模型明确不支持图片且本轮带图时同样以 `error` 事件预检拒绝 |
| POST | `/api/chat/runs` | Cookie（灰度开启时） | 账号桶 | `ChatRequest` → 202 `RunSnapshotResponse` | 后台 run 发起端点（设计 §4.1）：与 `/api/chat` 同校验同前置检查、回 202 快照不流式，客户端拿 `run_id` 后开 events 端点跟随；已有在途 run 时 409（浏览器/客户端带 `Retry-After` 为在途 run 的预计剩余秒数）；审批续跑形状的 body 在这里回 422（走 approvals 端点）。灰度开关关闭时本组端点一律 404 |
| GET | `/api/chat/runs?state=active`（同义：`/api/chat/runs/active`） | Cookie（灰度开启时） | 无 | 可选 `conversation_id` → `RunSnapshotResponse[]` | 只回自己的在途 run（`queued`/`running`/`waiting_approval`/`paused`），刷新恢复的发现面；`state` 传别的值 422 |
| GET | `/api/chat/runs/{run_id}` | Cookie（灰度开启时，owner） | 无 | — → `RunSnapshotResponse` | 状态快照：按 `(id, user_id)` 双查，不属于与不存在统一 404 |
| GET | `/api/chat/runs/{run_id}/events?after_seq=N` | Cookie（灰度开启时，owner） | 跟随连接数上限 429 | `after_seq`（默认 0）→ SSE 流（帧带 `id: <seq>`） | 先回放 `seq > N` 的存量再轮询续看（250ms 一轮）；回放到段尾且 run 离开 `running` 即结束本条连接；游标过期（大于日志长度/日志已淘汰）回 410 + `code=run_events_expired`，客户端改读快照 + sync 消息；`cancelled` 后回放完日志即结束（取消不删日志） |
| POST | `/api/chat/runs/{run_id}/cancel` | Cookie（灰度开启时，owner） | 账号桶 | — → 202 `RunSnapshotResponse` | 请求取消（设计 §4.3）：202 立即回快照不等工具停完；`running` 时状态不变、`cancel_requested=true` 即已受理（执行器在分片检查点收尾成 `cancelled`，在跑的单条工具调用不被立即掐断），`waiting_approval`/`paused`/`queued` 直接落 `cancelled`，已终态幂等回当前状态不报错；归属双查统一 404，灰度关闭时 404；与 approvals 并发以 CAS 定序，取消后到的续跑回 409 |
| POST | `/api/chat/runs/{run_id}/approvals` | Cookie（灰度开启时，owner） | 账号桶 | `ChatRequest`（须带 approvals）→ 202 `RunSnapshotResponse` | 审批续跑（设计 §4.4）：条件迁移 `waiting_approval → running` 抢生产者，抢不到 409；段内回执验签仍走既有两段式，验签失败时 run 回 `waiting_approval`（快照 `error_code=approval_expired`）而不判终态 |

`POST /api/chat` 的响应头固定带 `Content-Type: text/event-stream`、`Cache-Control: no-store`、`X-Accel-Buffering: no`，并显式去掉 `Connection: keep-alive`（HTTP/2 禁止该标头，网关会重置流）。灰度开关 `CHAT_BACKGROUND_RUNS_ENABLED` 开启时，`POST /api/chat` 改走后台 run 路径：行为差异是客户端断开不再终止本轮（生成在服务端的 detached 任务里继续、事件落 Redis List 可续看），且响应头多一个 `X-Chat-Run-Id`（前端据此存 run 标识做刷新恢复）；已有在途 run 时新一轮回 409。开关关闭（默认）时本段逐字不变。
每帧是一个 JSON 对象，`type` 作判别键，事件清单见 [API 与 SSE 契约](../design/api.md)。

### `ChatRequest`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `model` | str \| null（≤300） | 否 | 路由键 `{provider.slug}/{model_id}`；不传取后台默认，传了必须在可用模型白名单里 |
| `reasoning_effort` | str \| null（≤32，`[A-Za-z0-9._-]`） | 否 | 思考等级；必须在该模型声明的等级内，`none` 始终放行 |
| `messages` | `ChatMessage[]`（1..100） | 是 | 历史与当前对话，首条必须 user、严格交替、末条 user（续跑审批时可为带 `tool_calls` 的 assistant） |
| `context_anchor` | `ContextAnchor` \| null | 否 | 上一轮的真实用量锚点；缺失时服务端自己估算，不报错 |
| `session_id` | str \| null（`sess_...`，≤64） | 否 | 客户端生成的会话标识，供沙箱按会话分配机器；不是身份 |
| `permissions` | str[]（≤32） | 否 | 本会话授予的权限键；`null`/缺失用服务端默认（`read` + `network`），`[]` 表示不预授权。未知键 422 |
| `approvals` | `{tool_call_id: bool}`（≤50 条） | 否 | 待审批工具调用的决定；id 必须在历史里出现过，缺失的一律按拒绝处理 |
| `approval_reasons` | `{tool_call_id: str}` | 否 | 拒绝理由；仅对 `approvals` 为拒绝（false）的条目生效，批准条目与未知 id 一律忽略，单条服务端截断至 500 字符（不报错）、trim 后为空的条目丢弃；不进 `approval_token` 签名、不落 `tool_audit` |
| `run_id` | str（`run_...`，≤64） | 否 | 续跑审批时绑定的后台 run 标识；仅灰度开关开启且带 approvals 时服务端据此找 `waiting_approval` 行，找不到回 404。未带时（老客户端）回退绑该用户唯一的在途行 |
| `client_message_id` | str（≤64） | 否 | 客户端助手消息 id：建 run 时落 `chat_run.client_message_id` 作落库对齐键，服务端只存不用做寻址、不校验真伪 |
| `sync_head` | int（≥0） | 否 | 客户端当前同步水位：与 pull 游标 `v1:<version>` 中的 version 同源（`sync_counter.version`，用户级水位，非会话级 `seq`）。不是凭据，只触发路径选择：灰度开关 `CHAT_SERVER_HISTORY_ENABLED` 开启且它与服务端 head 相等、会话归当前用户时，服务端按 `(conversation_id, seq)` 从 sync 副本重建历史（当前提示词为本地未同步尾部时只借本表 `messages` 末条，前缀以副本为准）；不等/缺失/开关关一律忽略本字段走 `messages` 回放。`messages` 本身仍照常做 pydantic 校验，校验不过照样 422 |

历史总长度上限 `MAX_HISTORY_CHARS` = 400000 字符（`content` 与 `thinking` 之和）。

### `ChatMessage`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `role` | `"user"` \| `"assistant"` | 是 | 不收 `system`：那等于让调用方注入系统提示词 |
| `content` | str（≤32000） | 是 | 正文；user 消息不能是空白，assistant 可为空串（只有思考过程的那一轮） |
| `thinking` | str \| null（≤64000） | 否 | 思考过程原文 |
| `tool_calls` | `ReplayedToolCall[]`（≤50） | 否 | 只允许挂在 assistant 上；user 带了等于伪造模型行为 |

`content` 也接受前端库的分片数组：纯文本分片会被拼成一个字符串，`image` / `file` 分片直接 422。

### `ReplayedToolCall`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `tool_call_id` | str（1..200） | 是 | 上游生成的调用 id |
| `tool_name` | str（1..128） | 是 | 工具名 |
| `args` | str（≤64000，默认 `"{}"`） | 否 | 调用入参，JSON 文本；保持字符串，解析失败时原样拒绝 |

不收 `outcome` 或工具结果文本：工具结果由服务端产生，回放等于允许伪造「删除已成功」。

### `ContextAnchor`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `message_index` | int（≥0） | 是 | 锚点在 `messages` 里的下标，必须指向 assistant 消息 |
| `context_tokens` | int（>0） | 是 | 那一轮上游回报的 prompt token 数 |

### `ModelListResponse`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `models` | `ModelItem[]` | 当前角色有权使用的已启用模型 |
| `default_model` | str | 默认模型的路由键：后台显式设过且对当前角色可见时用它，否则取第一条可见模型；没有可见模型时是空串 |

`ModelItem` 的字段：

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `id` | str | 路由键 `{slug}/{model_id}`，对话时填进 `ChatRequest.model` |
| `name` | str | 展示名 |
| `provider` | str | 提供商显示名 |
| `model_id` | str \| null | 上游真实模型 ID；网关路径可能为空 |
| `description` | str \| null | 模型说明；库里没填时由「提供商名 + 展示名」拼出 |
| `reasoning` | bool \| null | 三态：`null` 表示网关没给这个字段 |
| `supported_reasoning_levels` | str[] | 该模型接受的思考等级 |
| `context_window` | int \| null | 上下文窗口（token） |
| `max_output_tokens` | int \| null | 输出上限（token） |
| `is_default` | bool | 是否为默认模型 |

### `TitleGenerateRequest` / `TitleGenerateResponse`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `model` | str \| null（≤300） | 否 | 用哪个模型生成；不传取默认 |
| `prompt` | str（1..8000） | 是 | 首条用户提示词；纯空白会 422 |

响应只有一个字段 `title`（str）。

## attachments（`app/api/attachments.py`，prefix `/api/attachments`）

| 方法 | 路径 | 鉴权 | 限流 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- | --- |
| POST | `/api/attachments?filename=...` | Cookie | 附件桶 | 原始字节 → 201 `AttachmentRead` | 请求体就是文件本身（不是 multipart）；`filename` 是必填查询参数（1..300 字符），只用于展示与判定类型；成功回 201 与附件元数据 |
| GET | `/api/attachments/{attachment_id}` | Cookie | 无 | — → 文件字节 | 按 `(id, user_id)` 查；`Content-Disposition: inline`、`Cache-Control: private, max-age=3600`、`X-Content-Type-Options: nosniff`；不存在与不属于自己统一 404 |
| DELETE | `/api/attachments/{attachment_id}` | Cookie | 无 | — → 204 | 只删未被聊天引用过的附件（`used_at` 为空）：删除元数据行并尽力删除对象；对象删除失败只记 warning，仍回 204；已被引用回 409，不存在与不属于自己统一 404 |

请求头的 `Content-Type` 不参与判定：真正的类别由服务端按扩展名 + 魔数判定。图片只收 PNG/JPEG/GIF/WebP，
文本收白名单扩展名且必须是 UTF-8。单文件上限图片默认 10 MB（`ATTACHMENT_MAX_BYTES`）、文本默认 256 KB
（`ATTACHMENT_MAX_TEXT_BYTES`）；每用户默认 200 MB / 500 个（`ATTACHMENT_MAX_TOTAL_BYTES_PER_USER` /
`ATTACHMENT_MAX_FILES_PER_USER`）。声明了 `Content-Length` 且超过图片/文本上限中较大者时，服务端不读 body 直接拒绝。
上传按账号限流（`attachment:user:<id>`，设置项 `attachment_rate_limit_per_minute` / 环境变量
`ATTACHMENT_RATE_LIMIT_PER_MINUTE`，默认 30/分钟）；下载与删除不限流。
附件是用户私有的：三个端点都在 `current_active_user` 之下，所有查询都带 `user_id`，管理员也读不到别人的附件。

错误：400 文件不合法（类型不支持、扩展名与内容不符、文本不是 UTF-8、空文件），404 附件不存在或不属于当前用户
（下载时对象已从桶里丢失也是 404），409 用户附件配额超限（总字节或条数）或删除已被对话引用的附件，413 单文件超限，503 对象存储未配置或不可用。

### `AttachmentRead`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `id` | UUID | 附件主键；聊天消息里只按它引用 |
| `name` | str | 清洗后的原始文件名 |
| `content_type` | str | 服务端归一化后的 MIME（图片为实际类型，文本为 `text/plain`） |
| `size` | int | 字节数 |
| `kind` | str | `image` / `text` |

## capabilities（`app/api/capabilities.py`，prefix `/api`）

| 方法 | 路径 | 鉴权 | 限流 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- | --- |
| GET | `/api/capabilities` | Cookie | 无 | — → `CapabilitiesResponse` | 读 `build_tools()` 的实际装配结果与已缓存的 MCP 发现结果，端点本身不联网 |

要求登录：能力清单暴露服务端装了哪些工具，属于部署信息。

### `CapabilitiesResponse`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `web_search` | bool | 联网搜索工具（`tavily_search`）是否已装配 |
| `sandbox` | bool | 四个 `sandbox_*` 工具是否已装配 |
| `server_history` | bool | 服务端历史重建灰度开关 `CHAT_SERVER_HISTORY_ENABLED` 本身（默认 false）；一期前端只透传 `sync_head`、不据此改请求形状，留口给二期 |
| `tools` | str[] | 本轮装配给 Agent 的工具名，按注册顺序 |
| `mcp_servers` | `McpServerStatus[]` | 已配置且连通的 MCP server；连不上的不在这里 |
| `mcp_error` | str \| null | 配了但没连上的原因；全部连通或未配置时为 `null` |
| `permissions` | `PermissionOption[]` | 权限目录：`key` / `label` / `description` / `risk` |
| `permission_presets` | `PermissionPresetOption[]` | 预设档位：`key` / `label` / `description` / `permissions` |
| `default_permissions` | str[] | 客户端不传 `permissions` 时服务端使用的默认授权 |

`McpServerStatus` 两个字段：`name`（server 名，也是工具名前缀）、`tools`（该 server 的工具名，不含前缀）。

## usage（`app/api/usage.py`，prefix `/api/usage`）

账本口径：读持久账本 `usage_ledger`（每轮一行），不是进程内计数器。合计里的 `prompt_tokens` 是计费口径（每轮 `billed_prompt_tokens` 之和）；`cache_read_tokens` 是各轮该字段的累加；没有 `context_tokens` 合计——它是单轮上下文长度的快照，不可累加。只记 token，不做金额换算，也不做预算拦截。

| 方法 | 路径 | 鉴权 | 限流 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- | --- |
| GET | `/api/usage/me` | Cookie | 无 | query `month` → `MyUsageResponse` | 本人某月合计 + 按模型拆分；`month` 格式 `YYYY-MM`，非法 422，不传用当前月（UTC）；只含本人行 |

### `MyUsageResponse` / `AdminUsageSummaryResponse`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `month` | str | 统计窗口 `YYYY-MM`（UTC），回显实际用的窗口 |
| `prompt_tokens` | int | 计费口径 prompt token 之和 |
| `completion_tokens` | int | 输出 token 之和 |
| `cache_read_tokens` | int | 命中提示缓存的 token 之和 |
| `turns` | int | 窗口内轮次数（账本行数，一行一轮） |
| `by_model` | `ModelUsageBreakdown[]` | 按模型拆分（`model` 是 answered_by 路由键），字段同上四项 + `model` |
| `by_user` | `UserUsageBreakdown[]` | 仅管理端汇总：按用户拆分，字段同上四项 + `user_id` |

## sandbox（`app/api/sandbox.py`，prefix `/api/sandbox`）

| 方法 | 路径 | 鉴权 | 限流 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- | --- |
| POST | `/api/sandbox/heartbeat` | Cookie | 无 | `SandboxHeartbeatRequest` → 204 | 会话页面可见时每 30 秒一次；恒 204，机器存在性无法探测 |
| GET | `/api/sandbox/status` | Cookie | 无 | query → `SandboxStatusResponse` | 该用户最近一条租约（含已销毁的）；从来没有过环境 404 |
| GET | `/api/sandbox/artifacts` | Cookie | 无 | query → `SandboxArtifactsResponse` | 把 `artifact_uri` 翻成预签名直链；恒 200（沙箱关闭时 404） |
| GET | `/api/sandbox/commands` | Cookie | 无 | query（含 `limit`/`offset`）→ `SandboxCommandsResponse` | 只读：当前用户全部租约的命令历史（联表租约按用户过滤），`created_at DESC, id DESC` 分页，默认 `limit=50`、上限 200；沙箱关闭时 404 |
| POST | `/api/sandbox/export-now` | Cookie | 无 | query → `SandboxArtifactsResponse` | 立即导出：走与回收相同的导出路径并在成功后落键，失败降级返回当前已有产物清单（200）；无活动租约或沙箱关闭时 404 |
| GET | `/api/sandbox/files` | Cookie | 无 | query（含可选 `path`）→ `SandboxFilesResponse` | 只读：活机器在工作目录（或 `path` 子目录）下的文件列表，`truncated` 表示不完整；无活动租约 200 空列表，路径逃逸 400，沙箱关闭时 404 |
| GET | `/api/sandbox/files/download` | Cookie | 无 | query（含必填 `path`）→ 文件附件 | 只读下载单个活文件（上限 10 MB）：超限 413，不存在/无租约 404，其余失败 502，路径逃逸 400 |

没有直接 exec 的端点：执行只经由 Agent 的工具调用。状态/产物/命令/文件/导出与下载都要求 `?session_id=sess_...`（≤64 字符，模式与心跳一致），但它只校验形状、不参与查询：机器按用户分，谎报别人的 id 也只能查到自己的租约。
`SANDBOX_ENABLED=false` 时状态、产物、命令、文件、立即导出与下载端点返回 404 `未启用执行环境`；文件列表在已启用但无活动租约时是例外，返回 200 空列表。

### `SandboxHeartbeatRequest`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `session_id` | str（`sess_...`，≤64） | 是 | 当前打开的会话标识 |

### `SandboxStatusResponse`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `state` | str | `provisioning` / `ready` / `paused` / `destroying` / `destroyed` / `failed` / `destroy_failed` |
| `expires_at` | datetime \| null | 硬 TTL 到点时间 |
| `artifact_uri` | str \| null | 回收后产物在对象存储里的键；没有产物或还没导出时为 `null` |

### `SandboxArtifactsResponse`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `session_id` | str | 请求里带的会话标识，仅回显 |
| `lease_id` | str \| null | 最近一条租约的 id；从未创建过为 `null` |
| `state` | str \| null | 租约状态；从未创建过为 `null` |
| `artifacts` | `SandboxArtifact[]` | 已导出的产物；没有产物时为空数组 |

`SandboxArtifact` 四个字段：`name`（文件名，目前是 `workspace.tar.gz` 与 `manifest.txt`）、`size_bytes`（对象大小）、`download_url`（预签名直链，有时效，别缓存别转发）、`expires_at`（链接失效时间）。
对象存储未配置时降级成空数组，而不是 503。

### `SandboxCommandsResponse`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `session_id` | str | 请求里带的会话标识，仅回显 |
| `commands` | `SandboxCommandEntry[]` | 时间倒序的一页命令；从未执行过时为空数组 |
| `total` | int | 该用户命令总数（分页提示） |

`SandboxCommandEntry` 字段：`seq`（租约内序号）、`command`（命令原文）、`exit_code` / `duration_ms` / `output_bytes`（可空，拿不到时为 `null`）、`output_head`（截断后的输出头，可空）、`truncated`（是否截断）、`created_at`。查询参数 `limit` 默认 50、上限 200，`offset` 默认 0。

### `SandboxFilesResponse`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `session_id` | str | 请求里带的会话标识，仅回显 |
| `items` | `SandboxFileItem[]` | 活机器上的文件；无活动租约、目录为空或枚举失败降级时为空数组 |
| `truncated` | bool | 列表是否被条数上限（500 条）或 exec 采集上限截断过；为真时不是完整目录 |

`SandboxFileItem` 三个字段：`path`（相对工作目录的路径）、`size_bytes`（字节大小）、`modified_at`（修改时间，可空）。查询参数 `path` 是可选的相对子路径（默认根目录），不能包含 `..` 段或以 `/` 开头，逃逸返回 400；下载端点的 `path` 必填且同口径，单文件上限 10 MB，响应带 `Content-Disposition: attachment`。

## sync（`app/api/sync.py`，prefix `/api/sync`）

| 方法 | 路径 | 鉴权 | 限流 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- | --- |
| POST | `/api/sync/push` | Cookie | 同步桶 | `PushRequest` → `PushResult` | 逐行接受或拒绝，整批不因某行坏掉而失败；超行数上限 400 `too_many_rows` |
| GET | `/api/sync/pull` | Cookie | 同步桶 | query → `PullResult` | 不透明游标增量拉取；无变化时长轮询 |

### `PushRequest`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `conversations` | `ConversationIn[]` | 否 | 会话行，默认空数组 |
| `messages` | `MessageIn[]` | 否 | 消息行，默认空数组 |

两个模型都是 `extra="forbid"`：多传字段会 422。单次合计行数上限 `SYNC_PUSH_MAX_ROWS`（默认 200）。

`ConversationIn` 的字段：

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `id` | str（`[A-Za-z0-9_-]{1,64}`） | 是 | 客户端生成的会话 id |
| `title` | str（≤2000，默认 `""`） | 否 | 标题 |
| `model` | str \| null（≤255） | 否 | 该会话使用的模型路由键 |
| `reasoning_effort` | str \| null（≤32） | 否 | 该会话的思考等级 |
| `is_pinned` | bool（默认 `false`） | 否 | 是否置顶 |
| `deleted` | bool（默认 `false`） | 否 | 墓碑：删除只推这一位，服务端据此级联删消息 |
| `client_rev` | int（0..2^31-1，默认 0） | 否 | 客户端修订号，每次修改 +1；服务端拒绝更旧的重放 |
| `created_at` | int（毫秒时间戳） | 是 | 只用于展示排序，不作同步判据 |
| `updated_at` | int（毫秒时间戳） | 是 | 同上 |

`MessageIn` 的字段：

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `id` | str（`[A-Za-z0-9_-]{1,64}`） | 是 | 客户端生成的消息 id |
| `conversation_id` | str（同上） | 是 | 所属会话 id |
| `role` | `"user"` \| `"assistant"` | 是 | 消息角色 |
| `payload` | object（默认 `{}`） | 否 | 整包透传：正文、思考链、工具调用与结果；服务端只校验大小与角色 |
| `client_rev` | int（0..2^31-1，默认 0） | 否 | 客户端修订号 |
| `created_at` | int（毫秒时间戳） | 是 | 客户端时间戳 |

### `PushResult`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `version` | int | 本次 push 之后该用户的同步版本；纯重放不变 |
| `accepted` | `PushAccepted` | 接受的行数，含 `conversations` 与 `messages` 两个计数 |
| `rejected` | `RejectedRow[]` | 逐行拒绝的原因 |

`RejectedRow` 三个字段：`kind`（`conversation` / `message`）、`id`、`reason`。`reason` 取值：

| 值 | 含义 |
| --- | --- |
| `not_owned` | 该 id 属于另一个用户 |
| `stale` | 服务端已有更新的 `client_rev`，直接丢弃 |
| `too_large` | payload 序列化后超过 `SYNC_PAYLOAD_MAX_BYTES`（默认 256 KiB） |
| `conversation_missing` | 会话既不在本批，也不在自己名下 |
| `conversation_deleted` | 会话已删除（墓碑存在），不能再写入 |
| `quota_exceeded` | 触到单用户会话数或单会话消息数上限 |

### `PullResult`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `cursor` | str | 下次请求原样回传 |
| `has_more` | bool（默认 `false`） | 还有下一页；此时同一行可能重复返回 |
| `conversations` | `ConversationOut[]` | 会话行 |
| `messages` | `MessageOut[]` | 消息行 |

`ConversationOut` 比入参多一个服务端字段：

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `id` / `title` / `model` / `reasoning_effort` / `is_pinned` / `deleted` / `client_rev` / `created_at` / `updated_at` | 同 `ConversationIn` | 原样回显 |
| `version` | int | 服务端同步版本号，游标比较的对象 |

`MessageOut` 同理，另有两个服务端字段：

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `id` / `conversation_id` / `role` / `payload` / `client_rev` / `created_at` | 同 `MessageIn` | 原样回显 |
| `seq` | int | 服务端赋的会话内顺序；客户端有它就按它排 |
| `version` | int | 服务端同步版本号 |

### `GET /api/sync/pull` 的查询参数

| 参数 | 类型 | 默认 | 含义 |
| --- | --- | --- | --- |
| `cursor` | str \| null | 无 | 上次响应里的 `cursor`；首次同步不传 |
| `limit` | int \| null（≥1） | 无 | 每个数据流最多返回多少行，服务端还会按 `SYNC_PULL_MAX_ROWS` 截断 |
| `timeout` | float \| null（0..120） | 无 | 长轮询挂起上限（秒）；`0` 表示立即返回，不传用 `SYNC_LONG_POLL_SECONDS` |

首次同步（不带游标）与分页未拉完时都不挂起，直接返回。

`410` 有两种来源，客户端的动作相同（丢游标、全量重拉）：游标超出服务端当前版本（回滚/换库），或游标早于已被回收的墓碑版本（`sync_counter.purged_before`，见 `SYNC_TOMBSTONE_RETENTION_DAYS`）。不带游标（`since=0`）时永远不报 410。

## admin（`app/api/admin.py`，prefix `/api/admin`）

整个 router 挂在 `current_admin` 上：未登录 401，`role < admin` 403。只有建号、改角色与 `security` 组系统配置的写操作要求 `superadmin`。

### 提供商

| 方法 | 路径 | 鉴权 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/api/admin/providers` | admin | — → `ProviderRead[]` | API Key 只回掩码 |
| GET | `/api/admin/provider-presets` | admin | — → `ProviderPresetRead[]` | 内置厂商预设目录，纯静态，不查库 |
| POST | `/api/admin/providers` | admin | `ProviderCreate` → 201 `ProviderRead` | 地址不合法或拉不到模型列表都返回 400 |
| PATCH | `/api/admin/providers/{provider_id}` | admin | `ProviderUpdate` → `ProviderRead` | 换 `base_url` 必须重填 `api_key`，否则 400 |
| DELETE | `/api/admin/providers/{provider_id}` | admin | — → 204 | 不存在 404，连带删除其模型 |
| POST | `/api/admin/providers/{provider_id}/test` | admin | — → `ProviderTestResult` | 测试失败是预期结果：200 + `ok=false`，原因在 `error` |
| POST | `/api/admin/providers/{provider_id}/sync` | admin | query `enable_new`（默认 `false`）→ `ProviderSyncResult` | 上游故障 502，提供商不存在 404。**新模型默认不启用** |

### 模型

| 方法 | 路径 | 鉴权 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/api/admin/providers/{provider_id}/models` | admin | — → `ModelRead[]` | 某提供商下的全部模型（含停用的） |
| POST | `/api/admin/providers/{provider_id}/models` | admin | `ModelCreate` → 201 `ModelRead` | 同提供商下重复 409；停用的模型设为默认 400；字段越界是 422 |
| PATCH | `/api/admin/providers/{provider_id}/models` | admin | `{"enabled": bool}` → `{"updated": int}` | 批量启用/停用整个目录；停用会一并清掉默认标记 |
| PATCH | `/api/admin/models/{model_uuid}` | admin | `ModelUpdate` → `ModelRead` | 只传要改的字段；所属提供商不存在 409 |
| DELETE | `/api/admin/models/{model_uuid}` | admin | — → 204 | 不存在 404 |

### 用户

| 方法 | 路径 | 鉴权 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/api/admin/users` | admin | query → `UserPage` | 搜索 / 筛选 / 分页，见下方参数表 |
| POST | `/api/admin/users` | superadmin | `AdminUserCreate` → 201 `UserAdminRead` | 只能建低于自身等级的 `user`/`admin`（`superadmin` 不可经 HTTP 授予）；邮箱冲突 409；密码不合规 400 |
| DELETE | `/api/admin/users/{user_id}` | admin | — → 204 | 等级守卫与封禁对称（超管删同级、但非最后一个超管为例外，有原子守卫）；级联删全部关联数据、先回收沙箱、尽力删附件对象（沙箱产物留待桶生命周期）；不存在 404 |
| POST | `/api/admin/users/{user_id}/reset-link` | admin | — → `PasswordResetLinkRead` | 签发一次性重置令牌（框架 JWT，默认 3600 秒）；已封禁账号 400，请先解封；管理员线下转交，用户在用户端重置密码页（`/reset-password?token=...`）凭令牌消费（见 `POST /api/auth/reset-password`） |
| POST | `/api/admin/users/{user_id}/ban` | admin | — → `UserAdminRead` | 封自己、同级或超管都 400；连带删会话行并回收该用户沙箱机器 |
| POST | `/api/admin/users/{user_id}/unban` | admin | — → `UserAdminRead` | 等级校验与封禁完全对称 |
| PATCH | `/api/admin/users/{user_id}/role` | superadmin | `RoleUpdate` → `UserAdminRead` | 不能改自己、不能改已封禁账号、不能降级最后一个超管；成功后该用户全部会话失效 |

封禁等于 `is_active=False` 加删除该用户全部 `access_token` 行，所以是「立刻踢下线」，不是「下次登录才失效」。

`GET /api/admin/users` 的查询参数：

| 参数 | 类型 | 默认 | 含义 |
| --- | --- | --- | --- |
| `query` | str \| null（≤200） | 无 | 按邮箱模糊搜索，`%` 与 `_` 按字面匹配 |
| `status` | `all` \| `active` \| `banned` | `all` | 按账号状态筛选 |
| `limit` | int（1..200） | 50 | 每页条数 |
| `offset` | int（≥0） | 0 | 偏移 |

### 用量

| 方法 | 路径 | 鉴权 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/api/admin/usage/summary` | admin | query `month` → `AdminUsageSummaryResponse` | 全站某月合计 + 按模型 / 按用户拆分；`month` 与用户端 `/api/usage/me` 同口径（不传为当前月 UTC，非法 422） |
| GET | `/api/admin/tool-audit` | admin | query → `ToolAuditPage` | 工具执行与审批审计分页列表（最新在前）；过滤参数 `user_id` / `tool_name` / `approval_source`（`preauthorized`\|`approved`\|`denied`\|`deferred`，非法 422）/ `created_from`（含）/ `created_to`（不含）；每行只有参数哈希与键名，无参数值 |

### MCP 测试

| 方法 | 路径 | 鉴权 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- |
| POST | `/api/admin/mcp/test` | admin | `McpTestRequest` → `McpTestResult` | 单个 streamable HTTP MCP server 连通性探测（3 秒超时，纯探测不落库、不触发重发现）；目标被出站守卫拒 400；连接失败/超时 200 + `ok=false`；`stdio:` 型在 schema 层拒绝（422） |
| POST | `/api/admin/mcp/rediscover` | admin | 无请求体 → `McpRediscoverResult` | 按当前 `MCP_SERVERS` 重新发现全部 server 并原子替换注册表（单进程内即时生效、30 秒总超时）；全部成功 `ok=true`；部分失败 `installed=true` + 逐 server 类别短语；配置解析失败/超时保留旧注册表（`installed=false`）；已有一次在发现时 `in_progress=true` 不排队 |

`McpTestRequest` 只有一个字段 `url`（str，≤500）：streamable HTTP 地址，必须以 `http://` 或 `https://` 开头，多传字段 422。`McpTestResult` 四个字段：`ok`（bool）、`tool_count`（int，上游工具总数，失败 0）、`tools`（str[]，前 100 个工具名）、`error`（str \| null，失败时的类别短语，不含上游原文或 URL 凭据）。

`McpRediscoverResult`：`ok`（bool，全部 server 成功才 true）、`servers`（逐 server 的 `{name, ok, tool_count, error}`，`error` 同样只是类别短语）、`tool_count`（int，新一代工具总数）、`errors`（str[]，失败 server 的类别短语拼装）、`in_progress`（bool，已有一次在发现）、`installed`（bool，新一代已换上；解析失败/超时/进行中为 false 且旧注册表保留）。
### 管理动作审计

| 方法 | 路径 | 鉴权 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/api/admin/audit` | admin | query → `AdminAuditPage` | 分页查询 `admin_audit` 表（最新在前）：provider/model 写、封禁/解封/改角色、建号/删号/重置链接签发、系统配置 PUT 成功时各落一行；`changed_fields` 只含字段名、不含值 |

`GET /api/admin/audit` 的查询参数（`total` 是筛选后总数）：

| 参数 | 类型 | 默认 | 含义 |
| --- | --- | --- | --- |
| `action` | str \| null（≤64） | 无 | 按动作精确筛选，如 `user.ban`、`provider.create`、`system_config.set` |
| `target_type` | str \| null（≤64） | 无 | 按目标类型筛选，如 `user`、`provider`、`model`、`system_config` |
| `actor_user_id` | UUID \| null | 无 | 按操作者筛选；环境变量引导/脚本等无操作者的行此列为 NULL |
| `start` | datetime \| null | 无 | 时间窗起点（含） |
| `end` | datetime \| null | 无 | 时间窗终点（不含，半开区间 `[start, end)`） |
| `limit` | int（1..200） | 50 | 每页条数 |
| `offset` | int（≥0） | 0 | 偏移 |

响应 `AdminAuditPage` 的 `items` 每行含 `actor_user_id`、`actor_email`（落库时快照，操作者被删后仍在）、`action`、`target_type`、`target_id`、`changed_fields`（字段名数组）、`ip`（端点拿到的真实客户端地址，取不到为 `null`）与 `created_at`。守卫为 router 级 `current_admin`，与本组其他 GET 同级。

### 系统配置

| 方法 | 路径 | 鉴权 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/api/admin/system-config` | admin | — → `SystemConfigCatalog` | 返回固定分组（`model` / `limits` / `sandbox` / `integrations` / `security` / `observability`）与每项的当前值、默认值、来源和说明；读前做一次 15 秒 TTL 的机会式刷新，刷新失败仍回旧值 |
| PUT | `/api/admin/system-config/{key}` | admin；`security` 组要求 superadmin | `SystemConfigUpdate` → `SystemConfigItem` | 写入数据库覆盖值，此后库是权威；key 大小写不敏感，未注册的 key 404；值不合法 422（`detail` 点名是哪一项、为什么）；`security` 组非超管 403「安全与权限配置仅超级管理员可修改」；成功落一条 `system_config.set` 审计，只记 key 名 |
| DELETE | `/api/admin/system-config/{key}` | admin；`security` 组要求 superadmin | — → 204 | 删掉覆盖值，回到部署配置（`.env` 或代码默认）给的值；未注册的 key 404，`security` 组非超管 403 |

`security` 组包含 `PERMISSION_CEILING` 与 `SESSION_LIFETIME_SECONDS`，所以把写权限收到 `superadmin`：普通 admin
不该能单方面改客户端权限上界或登录态时长。读目录仍只要求 `admin`。

### `SystemConfigUpdate`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `value` | str（≤8000） | 是 | 新值的文本形态：布尔写 `true`/`false`，枚举写取值，清单写原文，密钥写明文；服务端按该配置项的类型校验，失败 422 |

### `SystemConfigItem`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `key` | str | 环境变量名，也是 URL 里的 key（如 `CHAT_RATE_LIMIT_PER_MINUTE`） |
| `field` | str | 对应的 `Settings` 属性名（如 `chat_rate_limit_per_minute`） |
| `label` | str | 后台展示名 |
| `help` | str | 帮助文案，直接取 `Settings` 字段的 `description` |
| `kind` | str | `int` / `float` / `bool` / `enum` / `str` / `secret` / `csv` |
| `choices` | str[] | `enum` 类型的允许取值；其它类型为空数组 |
| `value` | str \| bool \| int \| float \| null | 生效值本身（不是文本）；密钥项恒为 `null`，只给 `value_hint` |
| `is_overridden` | bool | 是否有数据库覆盖值；`false` 表示用的是部署配置/代码默认 |
| `source` | `"database"` \| `"default"` | 当前值来源：数据库覆盖值，或未覆盖的部署配置 |
| `default_text` | str | 默认值的文本形态，供输入框展示 |
| `is_secret` | bool | 是否密钥类配置 |
| `value_hint` | str \| null | 密钥的掩码提示；非密钥为 `null` |
| `minimum` / `maximum` | float \| null | 数值类配置的展示边界；不适用时为 `null`（最终校验仍以 `Settings` 的 `Field` 为准） |
| `risk` | str | `normal` / `caution`；`caution` 是改动影响较大的项 |
| `restart_required` | bool | 是否要重启才生效（装配期读取的项为 `true`） |
| `updated_at` | datetime \| null | 覆盖值的写入时间；未覆盖为 `null` |
| `updated_by` | str \| null | 进程内记录的最后修改人邮箱；`app_setting` 表没有操作人列，重启后为 `null`，真实审计看 `admin_audit` |

### `SystemConfigGroup` / `SystemConfigCatalog`

| 模型 | 字段 | 类型 | 含义 |
| --- | --- | --- | --- |
| `SystemConfigGroup` | `key` | str | 分组键，见上面的固定分组列表 |
| `SystemConfigGroup` | `label` | str | 分组展示名 |
| `SystemConfigGroup` | `description` | str | 这一组改了会影响什么 |
| `SystemConfigGroup` | `items` | `SystemConfigItem[]` | 组内配置项 |
| `SystemConfigCatalog` | `groups` | `SystemConfigGroup[]` | 全部固定分组，顺序即后台展示顺序 |

### `ProviderCreate`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `name` | str（1..80） | 是 | 提供商显示名，不能为空白 |
| `base_url` | str \| null（≤500） | 否 | 必须以 `http://` 或 `https://` 开头；选了 `preset_key` 时可省 |
| `preset_key` | str \| null（≤40） | 否 | 内置预设的 key，用来填默认地址与认证方式 |
| `api_key` | str \| null（≤1000） | 否 | 上游密钥，只进不出 |
| `enabled` | bool（默认 `true`） | 否 | 是否启用 |

`base_url` 与 `preset_key` 至少要有一个，否则 422。

### `ProviderUpdate`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `name` | str \| null（1..80） | 不传或显式 `null` 都表示不修改 |
| `base_url` | str \| null（1..500） | 同上；改地址时 `api_key` 必须一起给 |
| `api_key` | str \| null（≤1000） | 不传 = 不修改，空串 = 清空，非空 = 更新 |
| `enabled` | bool \| null | 不传或 `null` 表示不修改 |

### `ProviderRead`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `id` | UUID | 提供商主键 |
| `name` | str | 显示名 |
| `slug` | str | 路由键前缀，模型的 `key` 由它拼出 |
| `base_url` | str | 接口地址 |
| `api_key_hint` | str \| null | 掩码后的密钥（如 `sk-…abcd`）；≤8 字符时只剩 `••••` |
| `enabled` | bool | 是否启用 |
| `model_count` | int | 该提供商下的模型数 |
| `created_at` | datetime | 创建时间 |
| `auth_style` | str | 密钥放进哪个头，见 `model_service.presets.AUTH_STYLES` |
| `preset_key` | str \| null | 创建时用的内置预设；自定义添加为 `null` |

### `ProviderPresetRead`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `key` | str | 预设标识，新增提供商时填进 `preset_key` |
| `name` | str | 厂商名 |
| `base_url` | str | 该厂商的接口地址 |
| `auth_style` | str | 认证方式 |
| `api_key_url` | str | 到哪申请密钥 |
| `needs_api_key` | bool | 是否必须有密钥（本机网关不需要） |
| `note` | str | 该厂商能同步到哪些元数据 |
| `group` | str | `overseas` / `cn` / `local` |

### `ModelCreate`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `model_id` | str（1..200） | 是 | 上游模型 ID，不能为空白 |
| `display_name` | str \| null（≤200） | 否 | 展示名；空串由服务层回退成 `model_id` |
| `description` | str \| null（≤1000） | 否 | 说明 |
| `reasoning` | bool \| null | 否 | 是否支持思考 |
| `supported_reasoning_levels` | str[]（默认空） | 否 | 该模型接受的思考等级 |
| `context_window` | int \| null（4096..10000000） | 否 | 上下文窗口；下界是给固定开销留余量 |
| `max_output_tokens` | int \| null（1024..10000000） | 否 | 输出上限 |
| `enabled` | bool（默认 `true`） | 否 | 是否启用 |
| `is_default` | bool（默认 `false`） | 否 | 是否设为默认 |
| `min_role` | `"user"` \| `"admin"` \| `"superadmin"`（默认 `"user"`） | 否 | 谁能用这个模型（角色等级下限）；非法值 422 |
| `supports_vision` | bool \| null（默认 `null`） | 否 | 是否支持图片：`null` = 未知（不拦截带图请求），`false` = 明确不支持（带图预检拒绝） |

### `ModelUpdate`

字段与 `ModelCreate` 相同但全部可选，且没有 `model_id`（上游 ID 不可改）。`display_name`、`min_role` 显式传 `null` 视为不修改；`supports_vision` 显式传 `null` 表示清回「未知」。

### `ModelRead`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `id` | UUID | 模型行主键 |
| `provider_id` | UUID | 所属提供商 |
| `key` | str | 对外路由键 `{slug}/{model_id}`，对话时填进 `ChatRequest.model` |
| `model_id` | str | 上游模型 ID |
| `display_name` | str | 展示名 |
| `description` | str \| null | 说明 |
| `reasoning` | bool \| null | 是否支持思考 |
| `supported_reasoning_levels` | str[] | 思考等级 |
| `context_window` | int \| null | 上下文窗口 |
| `max_output_tokens` | int \| null | 输出上限 |
| `enabled` | bool | 是否启用 |
| `is_default` | bool | 是否默认 |
| `min_role` | str | 谁能用这个模型（角色等级下限）：`"user"` \| `"admin"` \| `"superadmin"` |
| `supports_vision` | bool \| null | 是否支持图片；`null` = 未知 |
| `raw` | object \| null | 最近一次同步的上游原始条目；手动添加或从未同步为 `null` |

### `ProviderTestResult` / `ProviderSyncResult`

| 模型 | 字段 | 含义 |
| --- | --- | --- |
| `ProviderTestResult` | `ok`（bool） | 能否拉到模型列表 |
| `ProviderTestResult` | `model_count`（int） | 拉到的模型数，失败时为 0 |
| `ProviderTestResult` | `error`（str \| null） | 失败原因 |
| `ProviderSyncResult` | `fetched`（int） | 上游返回的模型数 |
| `ProviderSyncResult` | `created`（int） | 新建的模型数 |
| `ProviderSyncResult` | `updated`（int） | 更新的模型数 |

### `UserAdminRead` / `UserPage`

`UserAdminRead` 与 `UserRead` 字段相同（`id`、`email`、`is_active`、`is_superuser`、`is_verified`、`role`）。

`UserPage`：`items`（`UserAdminRead[]`）、`total`（筛选后的总数）、`limit`、`offset`。

### `RoleUpdate`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `role` | `"user"` \| `"admin"` | 是 | 目标角色。`superadmin` 不在允许值里：最高一档只能经 `scripts/seed_admin.py` 授予 |

### `AdminUserCreate`

| 字段 | 类型 | 必填 | 含义 |
| --- | --- | --- | --- |
| `email` | EmailStr | 是 | 登录邮箱；已被注册回 409 |
| `password` | str（1..128） | 是 | 初始密码；强度走与注册同一校验（至少 12 位，不合规 400 带原因） |
| `role` | `"user"` \| `"admin"`（默认 `"user"`） | 否 | 新账号角色；必须低于操作者等级，`superadmin` 不可经 HTTP 授予 |

### `PasswordResetLinkRead`

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `reset_token` | str | 一次性重置令牌（框架 JWT）；只出现在这一次响应，管理员手动转交用户，审计与日志不记录其值 |
| `expires_in` | int | 有效期秒数（框架默认 3600） |

## ops（`app/api/ops.py`，无前缀）

| 方法 | 路径 | 鉴权 | 请求 → 响应 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/health` | 无 | — → `{"status": "ok", "version": "..."}` | 存活探针，不碰数据库与上游 |
| GET | `/health/ready` | 无 | — → 逐项状态 | 就绪探针；必需依赖失败 503，其余降级为 `degraded`（仍 200） |
| GET | `/api/metrics` | 无（默认关闭） | — → Prometheus 文本 | `METRICS_ENABLED=false` 时返回 404 |

三个端点都是 `include_in_schema=False`，不出现在 OpenAPI 里。`/health/ready` 逐项探测`database` / `redis` / `storage` / `provider_keys`，只有 `READINESS_REQUIRED_DEPENDENCIES`（默认 `database`）里的依赖失败才返回 503。`/api/metrics` 用 404 而不是 403 表示关闭：少一个免登录端点就少一分侦察面。

## 最小 curl 走查

以下命令假设后端跑在 `http://127.0.0.1:8000`，账号已存在。

### 1. 登录并保存 cookie

```bash
curl -i -c cookie.txt -X POST http://127.0.0.1:8000/api/auth/login \
  -d 'username=user@example.com' \
  -d 'password=<你的密码>'
```

期望 `204 No Content` 与一行 `Set-Cookie: bennett_session=...; HttpOnly; ...`。凭据错误是 400，不是 401；发 `-H 'Content-Type: application/json'` 会 422。

### 2. 确认登录态

```bash
curl -s -b cookie.txt http://127.0.0.1:8000/api/auth/me
```

返回形如 `{"id":"...","email":"user@example.com","is_active":true,"is_superuser":false,"is_verified":false,"role":"user"}`。

### 3. 发一轮对话（SSE）

```bash
curl -N -b cookie.txt -X POST http://127.0.0.1:8000/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"messages":[{"role":"user","content":"用一句话说明什么是 SSE"}]}'
```

`-N` 关掉 curl 自己的缓冲，否则看不到逐字输出。响应是一串帧，形如：

```text
data: {"type":"thinking","delta":"..."}

data: {"type":"content","delta":"SSE"}

data: {"type":"done"}
```

模型清单来自 `GET /api/models`，把其中的 `id` 填进 `model` 字段即可指定模型；不填用后台默认。

### 4. 推一条会话到同步

```bash
curl -s -b cookie.txt -X POST http://127.0.0.1:8000/api/sync/push \
  -H 'Content-Type: application/json' \
  -d '{"conversations":[{"id":"sess_demo","title":"第一轮","created_at":1767225600000,"updated_at":1767225600000}]}'
```

返回形如 `{"version":1,"accepted":{"conversations":1,"messages":0},"rejected":[]}`。`id` 必须匹配`[A-Za-z0-9_-]{1,64}`；`created_at` 与 `updated_at` 是必填的毫秒时间戳。

### 5. 按游标拉回增量

```bash
curl -s -b cookie.txt 'http://127.0.0.1:8000/api/sync/pull?cursor=v1:0'
```

首次同步可以不传 `cursor`。响应里的 `cursor` 原样回传下一次；`has_more` 为真时继续拉。

## 相关源码

- `app/api/auth.py` — 认证端点、注册开关、改密限流
- `app/api/attachments.py` — 聊天附件上传、下载与删除
- `app/api/chat.py` — 模型列表、SSE 对话、模型与思考等级校验
- `app/api/capabilities.py` — 能力探针
- `app/api/usage.py` — 本人用量（`/api/usage/me`）；全站汇总在 `app/api/admin.py`
- `app/api/sandbox.py` — 心跳、状态、产物、命令历史、立即导出、活文件列表与下载
- `app/api/sync.py` — push / pull 与游标错误映射
- `app/api/admin.py` — 提供商、模型、用户、角色、系统配置
- `app/api/ops.py` — 健康检查与指标
- `app/api/rate_limit.py` — 限流器与 429 响应头
- `app/schemas/` — 上面全部请求/响应模型
- `app/services/auth.py` — `current_active_user` / `current_admin` / `current_superadmin`
- `app/server.py` — router 装配、OpenAPI 与公开端点集合
- `app/config/settings.py` — 限流配额、同步上限、cookie 名的默认值
- `app/config/system_config.py` — 系统配置注册表、分组与取值校验
