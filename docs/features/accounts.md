---
title: 账号、认证与 RBAC
description: fastapi-users 的 HttpOnly Cookie 会话、三档 RBAC 边界、限流与封禁、超管播种脚本。
---

# 账号、认证与 RBAC

认证用 [fastapi-users](https://fastapi-users.info/) 的 Cookie 后端：会话状态存在 `accesstoken` 表（`sql/init.sql`）而不是 JWT，所以登出、改密、封禁、改角色都是立即生效——不需要等 token 自然过期。密码用 Argon2 哈希（`user.hashed_password`），会话 token 在库里只存 SHA-256 的 base64url 摘要（43 字符，正好填满 `token VARCHAR(43)`），库被读也无法直接回放。

## 路由

| 方法与路径 | 作用 | 关键细节 |
| --- | --- | --- |
| `POST /api/auth/register` | 注册 | **JSON 体**（邮箱 + 密码，至少 12 位、至多 128 位）；无论邮箱是否已存在都返回 202，避免变成邮箱枚举器；`REGISTRATION_ENABLED=false` 时 403；密码不合规 400 `REGISTER_INVALID_PASSWORD` |
| `POST /api/auth/login` | 登录 | **必须表单编码**（`username` 填邮箱 + `password`），发 JSON 直接 422；成功 204 并下发会话 cookie。账号已启用两步验证时密码正确也只回 200 `{"mfa_required": true, "mfa_token": "..."}`（不发 cookie），再走第二步完成登录 |
| `POST /api/auth/logout` | 登出 | 删除服务端会话行（不是「只让客户端忘掉」），幂等 |
| `GET /api/auth/me` | 当前登录用户 | 未登录 401；`role` 每次请求都从库里读出，升降级后刷新即生效 |
| `POST /api/auth/change-password` | 改密 | 必须验证当前密码；成功后该账号全部会话（含本次）立即失效；当前密码错返回 400 `CHANGE_PASSWORD_BAD_CREDENTIALS`，新旧相同 400 `CHANGE_PASSWORD_SAME` |
| `POST /api/auth/reset-password` | 凭令牌重置密码 | 管理员签发的重置令牌 + 新密码（JSON）；无按邮箱自助申请入口（无邮件通道）；令牌无效/过期/已消费/账号封禁统一 400 `RESET_PASSWORD_BAD_TOKEN`，强度不合规 400 `RESET_PASSWORD_INVALID_PASSWORD: <reason>`；成功后全部会话失效，已启用的两步验证一并关闭（见下方「管理员重置」） |
| `POST /api/auth/mfa/setup` | 生成两步验证 secret（待确认） | Cookie；与改密共用账号桶 5/分钟；回 `{secret, otpauth_uri}` 明文物料，secret 以未启用态落库；重复调用覆盖旧待确认值；已启用时 409 `MFA_ALREADY_ENABLED` |
| `POST /api/auth/mfa/confirm` | 验证码确认启用 | Cookie；与改密共用账号桶；码对才启用并回 204，码错 400 `MFA_BAD_CODE`（可重试），未 setup 400 `MFA_NOT_SETUP`，已启用 409 |
| `POST /api/auth/mfa/verify` | 登录第二步 | 无（凭半程令牌）；认证 IP 桶；`{mfa_token, code}` → 通过走同一条发会话路径回 204+cookie；一切失败统一 401 `LOGIN_BAD_CREDENTIALS` |
| `POST /api/auth/mfa/disable` | 关闭两步验证 | Cookie；与改密共用账号桶；当前密码 + 六位验证码双因子都对才关并清 secret（204），密码错 400 `MFA_BAD_CREDENTIALS`、码错 400 `MFA_BAD_CODE`；未启用 400 `MFA_NOT_ENABLED` |

注册返回 202 而不是 201 是刻意的：框架自带的注册路由在邮箱已存在时返回 400，等于给了邮箱枚举接口。新建成功与已存在都返回同样的 202 + 空 body，前端随后用同一组凭据登录。改密的错误码统一用 400 而不是 401：401 会被前端的全局处理当成「会话过期」直接登出，而填错当前密码不该有这种后果。

邮箱唯一性由 `ix_user_email` 唯一索引兜底：`UserManager.create` 的查重与 INSERT 不是原子步骤，并发注册同一邮箱时输家触发 `IntegrityError`，按 `UserAlreadyExists` 的既有分支处理（公开注册仍是同一个 202，管理员建号是 409），不会变成 500。

邮箱按小写归一后落库（`UserManager.create`）：`get_by_email` 用 `lower()` 比对，而 `ix_user_email` 是原文唯一索引；不归一的话 `Foo@example.com` 与 `foo@example.com` 就是两个不同键，并发注册能建出两份，之后登录按 lower 查会撞 `MultipleResultsFound`。管理员建号与注册走同一个方法，因此同样归一。

没有按邮箱自助申请的忘记密码与邮箱验证路由：项目未配 SMTP，挂上却不发信比没有更糟。管理员可以在后台为普通用户签发一次性重置令牌（见下方「重置链接签发」），再把拼好的重置链接线下转交用户，用户在用户端重置页凭令牌消费（见下方「重置密码消费」）。超管密码丢失的恢复通道是 `scripts/seed_admin.py --force-reset`。

## 会话与 Cookie

| 配置 | 默认值 | 说明 |
| --- | --- | --- |
| `AUTH_COOKIE_NAME` | `bennett_session` | 会话 cookie 名 |
| `AUTH_COOKIE_SECURE` | `false` | 本地 http 调试必须保持 false，否则浏览器不回传 cookie（表现为「登录成功但下一个请求又未登录」）；生产必须 true |
| `AUTH_COOKIE_SAMESITE` | 自动 | CORS 带凭据时取 `none`，否则 `lax`；跨站部署写死 `lax` 会让 cookie 根本不被回传 |
| `SESSION_LIFETIME_SECONDS` | 30 天（下限 60） | 0 会让 fastapi-users 认为「不设过期」，与服务端语义矛盾，配置层直接拒绝 |

`HttpOnly` 写死为 true（`CookieTransport(cookie_httponly=True)`），没有配置项；cookie 的 `Max-Age` 直接取 `SESSION_LIFETIME_SECONDS`。启动期还有三道校验，因为它们的失败症状都是「登录 204，下一个请求 401」：`SameSite=None` 必须同时开 `AUTH_COOKIE_SECURE`；cookie 名必须是合法的 RFC 6265 token；`AUTH_COOKIE_NAME` 用 `__Host-` / `__Secure-` 前缀时要求 Secure（浏览器会静默丢弃这类 cookie）。

会话 token 入库前先摘要，读取时 Redis 做 cache-aside 热缓存：库是权威，撤销先删库再删缓存，缓存残留由短 TTL（`REDIS_SESSION_CACHE_TTL_SECONDS`，默认 60 秒，且不超过会话剩余寿命）兜住，所以撤销的传播延迟有界。缓存命中同样按 `max_age`（`SESSION_LIFETIME_SECONDS`）过滤，调短会话寿命后旧会话不能靠缓存 TTL 续命。缓存键是摘要而不是原文，Redis 被读也拿不到可回放的令牌。

读取只按摘要查一次，不保留「查不到摘要把原文再查一次」的回退：库里的摘要本身是 43 字符 base64url，形状与 cookie 原文一致，留着回退等于读过库的人把摘要当 cookie 发来就能接管会话。因此升级后**升级前写入的明文会话行失效，那批用户需要重新登录一次**——这是有意取舍，一次性重新登录优于「读库即接管在线会话」。

## 三档角色

`app/roles.py` 是 RBAC 的唯一事实来源，`Role` 是 IntEnum，值的顺序就是权限顺序。

| 角色 | `role` 值 | 能力 | 边界 |
| --- | --- | --- | --- |
| 普通用户 | `user` | 只能对话 | 不能进管理后台 |
| 管理员 | `admin` | 管提供商与模型、封禁/解封/删除普通用户、签发重置链接、搜索用户列表 | **不能改任何人的角色、不能建号**；不能封禁/解封/删除同级与更高级账号 |
| 超级管理员 | `superadmin` | 管理员的全部能力，加上改别人的角色、管理员建号 | 不能改自己的角色；不能降级或删除最后一个 superadmin |

鉴权只读 `user.role`，不读 `is_superuser`——后者只是 `role >= admin` 的派生镜像，由 `apply_role()` 单点写入。两个判据并存必然漂移。

非法角色值降级为 `user` 而不是抛错：`role` 是开放存储，手工改库写错一个 `'admn'` 若让鉴权依赖抛 500，结果是「这个账号连同站点一起不可用」，比「他退回普通用户」严重得多。

管理接口的守卫链是 `current_admin`（`role >= admin`）与 `current_superadmin`。未登录 401、权限不够 403，两者语义不同：前端靠这个区分「重新登录」与「找管理员」。

::: warning
没有任何接口能给自己提权：改角色接口拒绝 `user_id == 自己的 id`。
:::

## 限流

| 桶 / 端点 | 键 | 配置项 | 默认 |
| --- | --- | --- | --- |
| 注册、登录、重置密码消费、MFA 第二步（`mfa/verify`） | `<路径末段>:<来源 IP>`（按路径末段分桶，各自计数） | `AUTH_RATE_LIMIT_PER_MINUTE` | 10 / 分钟 |
| 对话（`/api/chat`、`/api/chat/title`、`/api/chat/suggestions`、后台 run 发起/取消/审批共用一个桶） | `chat:user:<id>` | `CHAT_RATE_LIMIT_PER_MINUTE` | 30 / 分钟 |
| 跨设备同步（push + pull 共用一个桶） | `sync:user:<id>` | `SYNC_RATE_LIMIT_PER_MINUTE` | 120 / 分钟 |
| 改密码、step-up、MFA 管理（setup/confirm/disable，共用一桶） | `change-password:user:<id>` | `CHANGE_PASSWORD_RATE_LIMIT_PER_MINUTE` | 5 / 分钟 |
| 附件上传（`POST /api/attachments`，下载与删除不限流） | `attachment:user:<id>` | `ATTACHMENT_RATE_LIMIT_PER_MINUTE` | 30 / 分钟 |

五项都是 `ge=0`，配成 0 表示关掉该桶（不是「一律拒绝」）；窗口固定 60 秒。登出不在限流范围内——它既不是暴力破解目标，被限流还会让人连登出都做不了。

另有两个独立计数：账号登录失败按 `account:<user_id>`、`ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR` 默认 20 次/小时（固定 3600 秒窗口；密码错误与 `mfa/verify` 验证码错误共用，只在失败分支累加；打满后该账号的后续尝试在验密前就被拒，正确密码同样被挡，响应不变、不返回 429）；`POST /api/chat` 的非后台同步流单账号同时最多 3 条（`CHAT_MAX_INFLIGHT_STREAMS`，超限 429 + `Retry-After: 5`；后台 run 不占该名额，改由每用户一个在途 run 约束），后台 run 的续看连接另按每个 run 的 `CHAT_BACKGROUND_RUN_MAX_FOLLOWERS` 限。

认证按 IP，对话、同步与附件上传按账号，是因为攻击面不同：暴力破解与批量注册的目标是常量账号，所以按来源 IP；对话消耗上游额度，同步只消耗本机数据库，两者分开才不会被互相拖累。附件上传也按账号计数，否则一次脚本循环就能把桶刷满。认证端点还按路径末段分桶（`login`、`register`、`reset-password`、`mfa/verify` 各自一个），共用一桶时有人在同一 NAT 出口猛试密码会把正常注册一起打掉。

IP 取值只采信受信代理标头：直连对端必须落在 `TRUSTED_PROXY_IPS` 里才读 `X-Forwarded-For`，且从右往左跳过受信代理。IPv6 按 `/64` 归并，否则一个订阅的地址轮换就能绕过限流。限流响应带 `Retry-After`，Redis 不可用时按 `RATE_LIMIT_ON_REDIS_ERROR` 的三种模式降级。

## 封禁与解封

封禁 = `is_active = false` + 删除该用户的全部 `accesstoken` 行，并回收其沙箱租约。不能只改 `is_active`：留着旧会话的话，被改过的客户端仍能继续用已有租约烧算力。租约回收失败只告警——封禁本身已生效，剩下的机器最迟被空闲回收带走。

封禁与解封的等级校验完全对称：目标 `role` 不低于自己就拒绝（按 `role` 判，不按 `is_superuser`）。不对称就等于任意 admin 都能放回被超管封掉的 admin。封禁另外拒绝封自己；解封不需要这一条——被封着的人本来就登录不上。

## 改角色

`PATCH /api/admin/users/{id}/role` 只允许 superadmin 调用，且有四条额外约束：

- 不能改自己的角色。
- 不能改已封禁账号（先解封）。
- 不能降级最后一个 superadmin。用一条带子查询的 `UPDATE` 守卫完成计数与写入——先 count 再写会让并发的 A、B 互降都通过。
- 提交与当前角色相同的值视为幂等：直接返回 200，不写库也不踢会话。

角色变更成功后删除该用户的全部会话：旧 token 还能用等于「权限变更要等下次登录才生效」。

请求体只接受 `user` / `admin` 两个值（`Literal`，非法值在入口就 422）。`superadmin` 刻意不在其中：最高一档只能经运维通道授予，不能通过 HTTP 互相提权。

## 管理员建号

`POST /api/admin/users` 只允许 superadmin 调用，与改角色同级——定级依据是「建号时选定角色」与「改角色」同属授信动作（一次性完成注册 + 授角色），停在 `current_admin` 会让任意管理员批量开号。请求含 `email`、`password`、`role`（默认 `user`，只接受 `user`/`admin`）：

- 新角色等级必须严格低于操作者。最高一档不设「超管建超管」的 HTTP 例外（与改角色同一红线）；要新增超管仍走 `scripts/seed_admin.py`。
- 落库复用 `UserManager.create(safe=True)`，密码哈希与注册走同一套 `PasswordHelper`（Argon2）；角色经 `apply_role()` 单点写入，管理员账号一并置已验证，普通用户与自助注册同语义（未验证）。
- 邮箱已被注册回 **409**（与模型创建重复同口径；注册的 202 是为防匿名邮箱枚举，管理员端本就能看全量列表）；密码不合规回 400 并带长度校验的具体原因。
- 成功落 `user.create` 审计，只记字段名（`email`/`password`/`role`），不记密码值。

## 删除用户

`DELETE /api/admin/users/{id}` 守卫与封禁对称：不能删自己，不能删同级或更高级；唯一例外是超管删另一个超管，但库里必须不止一个超管——用与降级守卫同一把事务级 advisory lock 和同一条带计数子查询的原子 `DELETE`（`remaining > 1`），共用锁是因为守的是同一个「至少留一个超管」不变量。删除是物理删行、本批不加软删除列，靠建库的外键级联：`accesstoken`、`sync_counter`、`conversation`、`message`（经会话复合外键）、`attachment`、`usage_ledger`、`tool_audit`、`sandbox_lease`（连带 `sandbox_command`）全部 `ON DELETE CASCADE`；`admin_audit.actor_user_id` 是 `SET NULL`，被删者的历史审计行保留 `actor_email` 快照。

执行顺序：先 `destroy_leases_for_user` 回收沙箱机器（失败只告警，坏机器最迟被空闲回收）→ 删行前捕获附件对象键（行删后键即失联）→ 删 user 行并提交 → 逐条尽力删附件对象（失败只记日志，留孤儿对象待桶清理，与孤儿附件回收同一取舍）→ 撤该用户会话（级联其实已删光，这次是显式兜底）→ 落 `user.delete` 审计。沙箱产物对象（`{prefix}/{user_id}/{lease_id}/…`）**不随行删除**：对象存储接口没有列举/前缀删除，逐键删除又删不干净（归档与清单是两个键），端点记一条 warning 后留待存储桶生命周期规则清理，不在本端点发明前缀删除。目标不存在回 404。

## 重置链接签发

`POST /api/admin/users/{id}/reset-link` 守卫与**封禁**同级（不对称拒绝自己、同级与更高级）：签发重置是日常的账号恢复协助，不改变对方权限等级、不授予任何能力，与封禁同属「管人」而非「授人以权」；超管行沿既有口径不可经 HTTP 操作，其密码恢复仍走 `scripts/seed_admin.py --force-reset`。已封禁账号**拒绝签发**（回 400，请先解封）——封禁账号改了密码也登录不了，签发只多一个可传播的凭据；框架 `forgot_password` 对停用账号抛 `UserInactive`，语义与此处一致，端点再兜底一次。

令牌由框架方法签发，不自研签名格式：`BaseUserManager.forgot_password(user)` 用 `AUTH_SECRET` 生成 JWT（指纹绑定当前密码哈希），在 `on_after_forgot_password` 钩子里把令牌交给端点；端点在请求级 manager 实例上临时接住该钩子，有效期取框架的 `reset_password_token_lifetime_seconds`（默认 3600 秒），响应体回 `{reset_token, expires_in}`。审计只记 `user.password_reset_link` 动作，令牌值绝不进审计行或日志。

## 重置密码消费

完整闭环是「管理员签发 → 线下安全转交 → 用户凭令牌消费」，没有邮件通道，也不提供按邮箱自助申请令牌的入口（无发出通道时那条路只会给枚举面）：

1. 管理员在管理后台调用 `POST /api/admin/users/{id}/reset-link` 拿到 `{reset_token, expires_in}` 后，把链接拼成 `<站点>/reset-password?token=<reset_token>`，通过安全渠道（当面、内网IM等）交给用户。签发端回的仍只是裸令牌，拼链接是管理员/前端一侧的人工动作，后端响应形状不变。
2. 用户打开链接落到用户端重置页（`/reset-password`，无登录态要求，与登录三态分流无关）：页面从查询串读 `token`，填新密码 + 确认密码提交。没有 `token` 参数时页面只显示「链接不完整，请向管理员索取完整链接」并不渲染表单。令牌只存在于页面内存状态中，不进任何持久化。
3. 前端调 `POST /api/auth/reset-password`（JSON `{token, password}`），后端走框架 `BaseUserManager.reset_password` 消费：验 JWT 签名与过期、按 `sub` 取用户、核对绑定签发时密码哈希的指纹、拒绝停用账号，再经 `_update` 按与注册相同的 `validate_password` 校验新密码强度并落库。

几个刻意的口径：

- **有效期与一次性**：框架默认 3600 秒；JWT 里带签发时密码哈希的指纹，密码成功变更后指纹不再匹配，同一令牌天然只能用一次。
- **统一错误**：令牌无效、已过期、已消费、指向的用户不存在、账号被封禁，一律回同一个 400 `RESET_PASSWORD_BAD_TOKEN`，响应上不可区分，不泄露账号存在性与封禁状态。新密码强度不合规回 400 `RESET_PASSWORD_INVALID_PASSWORD: <reason>` 并带具体原因（与注册同口径），且令牌未被消费，改好强度可原地重试。
- **封禁一致性**：签发端拒绝给封禁账号签发，消费端同样拒绝——框架对停用账号抛 `UserInactive`，端点把它并入统一 400。封禁语义是「账号不可用」，持有旧令牌也不能借重置绕过封禁登录；解封后应重新签发。重置本身不改变角色与封禁状态。
- **旧会话全失效**：框架的 `reset_password` 走内部 `_update` 而非 `update`，不会触发 `on_after_update` 的删会话钩子（改密走的是后者），所以消费端成功后显式调用 `delete_user_access_tokens`——密码可能已泄露，旧会话必须全死，与改密一致。
- **限流**：复用认证 IP 桶（`AUTH_RATE_LIMIT_PER_MINUTE`，默认 10/分钟），按路径末段 `reset-password` 自成分桶。JWT 空间足够大，但爆破防御层不能缺。
- **审计**：这是自助面不是管理面，不写 `admin_audit`；成功/拒绝各记一行普通日志，只含用户 id 或异常类型，不含令牌与密码。

## 两步验证（TOTP，可选）

用户自助启用、默认关闭的 TOTP 两步验证（RFC 6238，算法由 pyotp 实现，不自研）。未启用用户（含存量账号）的登录行为与原来逐字一致：仍是 204 直接下发 cookie。

**数据语义（两列三态）**：`user` 表加 `totp_secret`（`EncryptedText` 加密列，与提供商 API Key 同一原语，密文 `enc:v2:` 前缀、绝不明文落库）与 `totp_enabled`（默认 false）两列，合起来表达三种状态：

| `totp_secret` | `totp_enabled` | 状态 |
| --- | --- | --- |
| NULL | false | 未启用（或已关闭清干净） |
| 有值 | false | 待确认：已生成 secret，还没通过 confirm，不设防 |
| 有值 | true | 已启用：登录必须走第二步 |

只用一列表达不了「待确认」中间态（非空既可能是待确认也可能是已启用），故两列缺一不可。secret 解不开时（密钥轮换事故）`EncryptedText` 按既有口径返回 None，登录语义定版为 **fail-closed**：启用位还在就照样要求第二步，只是任何验证码都过不了、统一 401，绝不因为读不出 secret 就跳过第二步放行（那等于密钥事故顺带关掉所有人的两步验证）。恢复走下方「管理员重置」。

**启用流程**（设置页「账号与安全 → 两步验证」，均要求已登录）：

1. `POST /api/auth/mfa/setup` 生成新 secret，明文只在本次响应里出现（`{secret, otpauth_uri}`），并以**待确认态**落库。重复 setup 覆盖上一个待确认 secret，旧值随之作废。已启用账号调用 setup 回 409 `MFA_ALREADY_ENABLED`——不许在不验验证码的情况下把已启用 secret 降格成待确认态，要改绑须先 disable。
2. `POST /api/auth/mfa/confirm {code}` 验一次六位码（±1 步窗口，覆盖时钟漂移），对了才置启用位（204）；错回 400 `MFA_BAD_CODE` 且不启用、可原地重试；没 setup 回 400 `MFA_NOT_SETUP`。

前端现状：设置页只展示 otpauth URI 文本与 secret 手动录入码——本前端没有二维码库，本批不为扫码硬加依赖，二维码扫码为后续项。

**登录第二步（核心接线）**：登录端，不再使用框架生成的登录路由（它在验完密码后无条件发会话、没有插入点），改为同文件自定义端点，与框架逐项同形，只在发会话前多一个判断：

- 密码通过且**未启用** MFA → 走原路：`complete_login`（`auth_backend.login` 写会话行 + cookie transport 下发 + `on_after_login` 清理），204。
- 密码通过且**已启用** MFA → 不发 cookie、不调登录后清理，返回 200 定版形状 `{"mfa_required": true, "mfa_token": "<JWT>"}`（`MfaRequiredResponse`）。半程令牌用与重置令牌同源的基建签发：`AUTH_SECRET` 签名的 HS256 JWT（fastapi-users 的 `generate_jwt`），载荷只有 `sub`（用户 id）与用途 `aud=bennett:mfa-login`，有效期由 `AUTH_MFA_TOKEN_TTL_SECONDS` 决定（默认 300 秒）。
- `POST /api/auth/mfa/verify {mfa_token, code}`：验令牌签名/过期/`aud`，再验六位码（±1 步），任一步失败统一回 401 `LOGIN_BAD_CREDENTIALS`（码错、令牌失效/过期、拿重置令牌来混用、账号已封禁或被关闭第二步，不可区分）；通过后走与正常登录**同一条** `complete_login` 发会话路径下发 cookie——全仓只有这一处发会话逻辑，没有第二套 session。

令牌的 `aud` 与重置令牌的 `fastapi-users:reset` 严格分离：两个方向的混用（拿重置令牌走第二步、拿 MFA 令牌去重置密码）都由 `aud` 校验直接拒，有用例锁住。半程令牌没有登录态、没有 Redis 授予记录，与已登录态的 step-up grant（Cookie + Redis 短时信号）完全不同、不要混用。令牌是无状态 JWT、窗口内可重复提交同一验证码（重放也需要同时持有同一条验证码，残余面见安全设计页）。

**限流与失败计数联动（定版）**：

- `verify` 是未登录端点，挂认证 IP 桶（`enforce_auth_rate_limit`，按路径末段 `verify` 自成分桶，与重置密码消费同先例），默认 10/分钟。
- 验证码失败计入**同一个** per-account 登录失败计数桶（`account:{user_id}`，每小时上限 `ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR` 默认 20，指标多一个 `reason=mfa_wrong_code` 标签）——密码猜测和验证码猜测加起来才封顶，验证码只有一百万种可能，只靠 IP 桶挡不住换出口爆破。第一步成功不清零、第二步成功也不清零（计数器本就没有为这两个端点写「成功即清」，理由与既有密码桶相同）；打满后该账号的后续尝试在验码前就被拒（不再调用验证码校验，正确验证码同样被挡），锁定信号只进日志与指标，第二步响应恒为统一 401、不因打满而变样。
- setup/confirm/disable 与改密/step-up 共用账号桶 `change-password:user:{id}`（5/分钟）：disable 要验当前密码，分开计数等于把当前密码的猜测配额翻倍。

**关闭**：`POST /api/auth/mfa/disable {password, code}` 必须同时验对当前密码（Argon2 路径与改密同一条）和验证码，任一错都不关（400 带各自机器码）。关 MFA 是高敏动作：只持有会话 cookie 的人（或一台被解锁的设备）不该能单独把它关掉。成功清 secret + 关启用位（204），不删会话。

**管理员重置（被锁在门外的恢复办法）**：本批不做备份码/恢复码（那一整套存储与防爆破不半截实现）。丢验证器的用户走管理员背书的密码重置通道，且两个通道实现上都同步关 MFA：

- 普通用户：管理员在后台签发重置链接（`POST /api/admin/users/{id}/reset-link`，签发本身不改任何状态），用户凭令牌消费 `POST /api/auth/reset-password` 改新密码；**消费成功时一并清掉该账号的 `totp_secret` 并把 `totp_enabled` 归零**（旧会话同样全失效）。重置是改密码级动作，多清一个 TOTP 不扩大失陷面；用户重新登录后可在设置页重新启用。
- 超管本人（无法经 HTTP 重置）：在部署机上跑 `scripts/seed_admin.py --email <超管邮箱> --force-reset`，脚本强制重置密码时同步关闭两步验证，并在输出里明说「两步验证已一并关闭」（脚本输出即运维留痕）。

## 播种初始超级管理员

```bash
uv run python scripts/seed_admin.py --email admin@example.com
uv run python scripts/seed_admin.py --email admin@example.com --promote
uv run python scripts/seed_admin.py --email admin@example.com --force-reset
```

邮箱取自 `--email`，缺省时读 `SEED_ADMIN_EMAIL`。密码来源优先级：命令行 `--password` > 环境变量 `SEED_ADMIN_PASSWORD` > 交互输入（非 TTY 环境下没有可用密码就直接失败，不会卡在提示上）。

| 场景 | 默认行为 | 加了什么参数 |
| --- | --- | --- |
| 账号不存在 | 创建为 superadmin | — |
| 已是 superadmin | 不做任何修改 | `--force-reset` 重置密码 |
| 已存在但角色较低 | **报错退出（exit code 2），不升权** | `--promote` 提升为 superadmin |

最后一条是刻意的：安静地把一个已存在的普通账号提升到最高权限，等于给「猜到某个已注册邮箱」留了一条后门。要升就说清楚。

密码重置会连带失效该账号的全部旧会话——密码重置的典型场景就是「密码可能泄露了」，旧 token 还能用等于只防住了新登录。密码交给 `UserManager` 处理，与线上登录用同一套 Argon2 配置与长度校验。若该账号启用了两步验证，强制重置一并关闭两步验证并在输出中注明（见上方「两步验证」一节的管理员重置口径）。

## AUTH_SECRET 的双重用途

`AUTH_SECRET` 同时承担两个职责：

1. fastapi-users 的重置密码令牌与邮箱验证令牌签名密钥，以及 MFA 登录半程令牌（`aud=bennett:mfa-login`）的签名密钥。
2. 派生 Fernet 密钥，加密数据库里的提供商 API Key 与用户的 TOTP secret（两者的加密都跟随 `PROVIDER_KEY_SECRET`，不设时回退本密钥）。

它**不参与会话**：轮换它不会让已登录用户掉线；已加密的 API Key 解不开需要在管理后台重新填写（旧明文行不受影响），TOTP secret 解不开时第二步 fail-closed（任何验证码都过不了、统一 401），受影响用户走本页「两步验证」一节的管理员重置恢复（重置会一并清掉解不开的 secret），不需要保留上一把密钥续命。半程令牌在轮换瞬间失效也无碍——用户重新走第一步即可（密码还没登录态可丢）。

生产环境的启动守卫会拒绝弱密钥：不能是默认占位值、不能含 `change-me` / `replace-with` / `your-` / `example` / `placeholder` / `insecure` 之类的词、且长度至少 32 字符。生产还会强制 `AUTH_COOKIE_SECURE=true`，否则会话 token 会在明文 HTTP 上被链路上任意一跳截获。

```bash
python -c 'import secrets; print(secrets.token_urlsafe(48))'
```

## 会话过期清理

`DatabaseStrategy.read_token` 只按 `created_at` 过滤、从不删行，没有清理动作表会随登录次数无限增长。清理在登录成功后触发（`on_after_login`）：删除 `created_at` 早于 `SESSION_LIFETIME_SECONDS` 的会话行，并同步清掉 Redis 里的缓存项。清理失败只记警告——过期行堆积不该升级成「登录不可用」。

## 相关源码

- `app/roles.py` — 角色取值、等级顺序、字符串解析
- `app/services/auth.py` — Cookie 后端、会话策略、鉴权依赖、单一发会话路径 `complete_login`
- `app/services/mfa.py` — TOTP secret 生成/校验（pyotp）与半程令牌签发/验签（`aud` 隔离）
- `app/api/auth.py` — 注册 / 登录 / 登出 / me / 改密 / 重置密码消费路由
- `app/api/rate_limit.py` — 滑动窗口限流与可信代理解析
- `app/db/models/user.py` — User / AccessToken 与 token 摘要
- `app/db/maintenance.py` — 过期会话清理、按用户踢下线
- `scripts/seed_admin.py` — 幂等播种超级管理员
