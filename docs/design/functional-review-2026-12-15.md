---
title: 功能模块复审（2026-12 第二轮）
description: 2026-12-15 按功能域复审全部模块：模块清单、本轮修复的问题与提交、回归结果。
---

# 功能模块复审（2026-12 第二轮）

这是 2026-12-15 的第二次全仓复审。基线是 `d43e1fe`，先按功能域拆成 12 组只读子代理并行审查
（对话主线、后台运行与服务端历史、上下文/附件/用量、模型与配置、工具与权限、沙箱与存储、
认证/限流/同步、管理端/运维/数据层、用户端逻辑层、用户端 UI、管理端前端、质量平台与脚本），
再对每条结论回读代码复核；确认后按问题拆成独立分支，用子代理并行修复，**一个修复一个提交**。
本轮共 52 个修复提交（另 1 个格式整理提交），全部合并回 `master` 并推送。

上一轮结论见 [功能模块复审（2026-12）](./functional-review-2026-12.md)；
性能与架构方面的时点结论见 [架构复审（2026-12）](./architecture-review-2026-12.md)。

## 功能模块清单

| # | 功能模块 | 能力 | 主要代码 |
| --- | --- | --- | --- |
| 1 | 账号与认证 | 注册、登录、登出、Cookie 会话、改密、重置密码、TOTP 两步验证、step-up 再认证、RBAC | `app/api/auth.py`、`app/services/auth.py`、`mfa.py`、`step_up.py`、`app/roles.py` |
| 2 | 对话与流式事件 | `/api/chat` SSE、客户端历史回放、事件翻译与序列化 | `app/api/chat.py`、`app/services/chat_service.py`、`event_translation.py`、`chat_history.py`、`app/schemas/events.py` |
| 3 | 审批与权限 | 权限求交、审批闸门、续跑回执签名、澄清提问 | `app/runtime/permissions.py`、`approval.py`、`app/services/approval_flow.py`、`approval_token.py` |
| 4 | 后台运行 | 脱离 HTTP 的 run 状态机、事件续看、取消、审批续跑 | `app/api/chat_runs.py`、`app/services/chat_run_service.py` |
| 5 | 上下文预算与压缩 | token 估算、锚点校准、两级压缩、上下文事件 | `app/services/token_budget.py`、`context_compaction.py` |
| 6 | 附件 | 上传校验、对象存储、历史引用、配额、删除 | `app/api/attachments.py`、`app/services/attachments/*` |
| 7 | 模型接入与容灾 | 提供商/模型目录、角色 ACL、视觉能力、上游同步、备用模型、出站守卫 | `app/services/model_service/*`、`fallback_*.py`、`upstream_errors.py`、`network_guard.py` |
| 8 | 配置与密钥 | Settings 校验、运行期系统配置、密钥加密与轮换、代理环境 | `app/config/*`、`app/services/system_config_service.py` |
| 9 | 工具系统 | 工具注册表、内置工具、MCP 发现与调用、Agent 装配、能力探针 | `app/runtime/tool_registry.py`、`app/tools/*`、`app/services/agent_factory.py` |
| 10 | 沙箱执行 | 租约状态机、创建/续期/回收、心跳、文件浏览、命令历史 | `app/services/sandbox/*`、`app/api/sandbox.py` |
| 11 | 对象存储与产物 | S3/RustFS 适配、产物导出与过期、下载鉴权 | `app/services/storage/*`、`app/services/sandbox/artifacts.py` |
| 12 | 跨设备同步 | 服务端版本号、push/pull 游标、长轮询唤醒、墓碑回收、客户端同步引擎 | `app/services/sync_service.py`、`sync_notifier.py`、`app/api/sync.py`、`client-frontend/src/lib/sync/*` |
| 13 | 用量与配额 | 用量账本、月度 token 预算、对话/认证/上传限流、在途流名额 | `app/services/usage*.py`、`app/services/rate_limit/*`、`app/api/rate_limit.py` |
| 14 | 审计 | 管理动作审计、工具执行审计、查询接口 | `app/services/admin_audit.py`、`tool_audit.py`、`app/api/tool_audit.py` |
| 15 | 管理后台 API | 用户/角色、提供商与模型、系统配置、审计、MCP 探测 | `app/api/admin.py`、`app/schemas/admin.py` |
| 16 | 可观测性与运维 | 请求 ID、指标、健康/就绪、中间件、访问日志 | `app/observability.py`、`metrics.py`、`app/middleware.py`、`app/server.py`、`app/api/ops.py` |
| 17 | 数据层与迁移 | ORM 模型、schema 守卫、版本化迁移、启动清理 | `app/db/*`、`sql/init.sql`、`sql/migrations/*` |
| 18 | 用户端前端 | 对话/审批/澄清界面、本地 IndexedDB、同步与状态管理 | `client-frontend/src/**` |
| 19 | 管理端前端 | 登录与会话门、账号、提供商与模型、审计、系统配置页面 | `admin-frontend/src/**` |
| 20 | 质量平台与脚本 | 评测、扫描、调优、报告门禁、运维脚本 | `quality/**`、`evals/**`、`scripts/**` |

## 本轮已修复

| 级别 | 模块 | 问题 | 提交 |
| --- | --- | --- | --- |
| P1 | 数据库 | `provider_model.min_role` / `supports_vision` 没有对应迁移，存量库启动被 schema 守卫拒绝 | `2731cd9` |
| P2 | 数据库 | 迁移 SQL 按 `;` 裸切会切坏 README 约定的 `DO $$ ... $$` 块 | `045e67e` |
| P1 | 对话 | 服务端历史重建只补请求体末条，本地未同步尾部多于一条时静默丢消息 | `b965910` |
| P2 | 对话 | 重建历史未按 `MAX_HISTORY_CHARS` 回落，长会话直接报错而不是回退客户端回放 | `7daf0d1` |
| P2 | 对话 | 重建历史先 shape 后取 30 行窗口，与客户端顺序不一致时可多带旧行 | `4c99bb0` |
| P2 | MCP | 发现结果未过滤运行时会被丢弃的非法工具名，提示词/能力探针列出不可调的工具有 | `c9acc4b` |
| P2 | 模型 | Agent 缓存键未包含 MCP 注册表代次，同名的 server 换 URL 后可命中旧 Agent | `5052d65` |
| P2 | MCP | `call_tool` 的不可用分支返回普通字符串，被 pydantic-ai 记为 success 而非失败 | `3f07db5` |
| P1 | 后台运行 | 容器重启沿用 hostname:PID，启动清扫把自己的孤儿 run 当活任务跳过；加 nonce + TTL 后延迟补扫 | `019bbe2` |
| P2 | 后台运行 | 事件密集期只查 Redis 取消提示键，DB 的 `cancel_requested_at` 永不生效 | `66c7a2a` |
| P2 | 后台运行 | 重启后 30s 内第一次取消只记意图、无人消费，run 永远 running | `318ee0b` |
| P2 | 后台运行 | 非终态 run 事件日志已空时返回 200 空流而不是文档承诺的 410 | `0314c34` |
| P1 | 认证 | 账号维度的登录失败上限只在验证失败后记数且返回同一 400，超限后仍可继续猜 | `502faba` |
| P2 | 认证 | 会话缓存命中不检查 `max_age`，缩短会话有效期后仍能用旧缓存登录 | `d2104f0` |
| P2 | 认证 | 并发注册同一邮箱撞唯一索引 → 500，破坏「永远 202」的反枚举契约 | `535a815` |
| P2 | 认证 | 邮箱查询忽略大小写而唯一索引区分大小写，可产生登录必 500 的重复账号 | `d5a871a` |
| P1 | 管理配置 | 安全组才要求 superadmin，但两个认证限流项在 limits 组，普通 admin 可把限流改成 0 | `8e56ba2` |
| P2 | 管理配置 | `DELETE /api/admin/system-config/{key}` 不写 admin_audit | `cdc065f` |
| P2 | API 文档 | `reset-password` 与 `mfa/verify` 是公开端点，却不在 `_PUBLIC_PATHS` 里，OpenAPI 标了 Cookie | `9ffe566` |
| P1 | 中间件 | `UnhandledErrorMiddleware` 吞掉请求体超限的 `_BodyTooLarge`，413 变 500 | `627baab` |
| P1 | 沙箱 | destroy 认领与 provisioning→ready 竞态时沿用旧快照（provider_ref 为空），漏掉 provider.destroy | `e195d10` |
| P2 | 沙箱 | reset/finish_reset 的 `artifact_uri=None` 覆盖已保存的产物键，已导出的产物失联 | `6e9ff93` |
| P2 | 沙箱 | 并发导出共用固定的沙箱内归档路径，可互相截断并上传损坏的归档 | `39c43cc` |
| P2 | 审批 | 审批卡展示 step-up 才能授予的权限，「本次会话允许」点了也解决不了，陷入审批循环 | `b1f27d3` |
| P1 | 模型 | 密钥轮换脚本漏掉 `user.totp_secret`，按提示删除旧密钥后 TOTP 用户全部无法登录 | `0e8a6a3` |
| P2 | 模型 | PATCH 模型时显式 `enabled: null` / `is_default: null` 被当成 False 写入 | `f897f94` |
| P2 | 模型 | `extra_headers` 回读后也不在前端表单里，Anthropic 等预设有自定义头的提供商改 Base URL 必然 400 | `44b5e78` |
| P2 | 模型 | 改 `MODEL_DESCRIPTION_FIELD` 不失效 gateway 模型列表 300s 缓存 | `cda5048` |
| P1 | 管理端前端 | 退出登录没带 `method: 'POST'`，打的是 GET → 405，会话没注销 | `b42ebc4` |
| P2 | 管理端前端 | `main.tsx` 的 `setDefaultOptions` 覆盖整个 defaults，清掉 queries 的 staleTime 与 retry | `cb46a5f` |
| P2 | 管理端前端 | 编辑模型时 `Boolean(null)` 把「未知」的 reasoning 写死成 false | `8a05edd` |
| P2 | 模型 | `is_default` 没有数据库约束，两个并发「设为默认」可能留下两个默认模型（advisory lock 串行化） | `e96e930` |
| P1 | 质量平台 | prompt-lab 的 TOOL_SPECS 漏 `todo_write` 与 4 个生产参数，评测用的提示词与生产不一致 | `f3c5992` |
| P1 | 质量平台 | 调优 `_usable` 不读 `judge_malformed`，坏判分候选仍能通过 | `4108090` |
| P2 | 质量平台 | `quality scan --concurrency` 被接受但没传给执行器 | `9beec26` |
| P2 | 质量平台 | `quality scan --run-id` 只决定目录，报告内 `run_id` 又是另一个值 | `97fa26a` |
| P2 | 质量平台 | live 目标丢弃 clarification 事件，澄清类用例在 live 下必假红 | `86ef05d` |
| P2 | 运维脚本 | `setup_secrets.sh` 用 bash 4 的 `mapfile`，macOS 自带 bash 3.2 直接 127 退出 | `ad04777` |
| P2 | 运维脚本 | `check_frontend_deps.py` 缺 lock 时返回 1，不是定义好的 `EXIT_UNCHECKABLE=2` | `026c625` |
| P2 | 用户端前端 | 300ms 防抖中的草稿对空会话判定不可见，快速切换会话会删掉会话与草稿 | `e6fd707` |
| P2 | 用户端前端 | 启用/停用 TOTP 后不刷新 auth 状态，关闭再开设置页显示旧的启用状态 | `bc560fe` |
| P2 | 用户端前端 | 「本次会话允许」的授权没同步给权限选择器，下一次点击会用旧选择覆盖授权 | `d05f7c0` |
| P2 | 用户端前端 | 键盘关闭审批卡后焦点掉到 body，焦点没有回到输入框 | `ccaa580` |
| P1 | 同步 | 410 恢复过程中成功全量拉取后重置了循环计数，410 风暴永不停 | `1409cd5` |
| P1 | 对话 | `X-Chat-Run-Id` 到达前点停止只停看流，后台 run 继续跑 | `983fa87` |
| P2 | 对话 | 停止后等待取消请求期间新 run 已起，`abortRun(sessionId)` 会把新 run 也中止 | `a80564a` |
| P2 | 同步 | 游标循环守卫放弃后抛出的 `SyncCursorLoopError` 被判可重试，循环自动重试不死 | `6467b00` |
| P2 | 对话 | 终态快照且无新事件时续跑的 run 仍被标 incomplete | `5a9276f` |
| P2 | 对话 | 后台审批续跑不带 `run_id`，服务端只能走用户级兜底扫描 | `320dc5d` |
| P1 | 上下文 | 压缩后的 `usage.context_tokens` 被下一轮当锚点，50% 下限钳制后跳过压缩，向 128k 窗口发 200k 历史 | `6ab65cc` |
| P1 | 附件 | 删除已被引用的附件会让引用它的所有会话永久报错（现在 409 拒绝删除） | `2728892` |
| P2 | 对话 | 重试 attempt 的已计费用量不进账本/用量事件，月预算漏记 | `114e46d` |
| — | 工程 | 集成后的 3 个文件未过 `ruff format --check` | `51181bc` |

## 未修 / 留待下一轮

- 上一轮列出的「配置 HTTP(S) 代理时严格模式解析的是本地 DNS、实际由代理解析」仍未解决，
  属于需要产品决策的出站边界问题（见上一轮复审）。
- `structured` dict 类 MCP 结果的不可信定界（上一轮 P2）仍未处理，同样需要先定契约。
- 管理端配置表单的 `minimum=0` 提示与后端 `gt=0` 约束不一致（本轮审查的次要观察，未计入修复）。

## 回归

- 后端：`pytest -q --no-cov -p no:cacheprovider` 全绿（收集 2375 项，退出码 0）。
- 用户端：106 个文件 / 1690 项 vitest 通过；管理端：14 个文件 / 216 项通过。
- 两端 `tsc --noEmit` / `tsc -b` 通过；`ruff check`、`ruff format --check`、`oxlint`、`eslint` 通过。
- 每个修复都带针对性回归用例；修复在独立 worktree 分支完成，按提交逐个 cherry-pick 回会话分支后统一回归。

## 相关源码

- [功能模块清单](#功能模块清单) 的「主要代码」列
- 上一轮：[功能模块复审（2026-12）](./functional-review-2026-12.md)
- 下一轮：[功能模块复审（2026-12-17 第三轮）](./functional-review-2026-12-17.md)
