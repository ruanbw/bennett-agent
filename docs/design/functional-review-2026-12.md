---
title: 功能模块复审（2026-12）
description: 按功能域审查全部模块的结论：已修复项、未修复项与回归结果。
---

# 功能模块复审（2026-12）

这次复审按功能域拆成 8 组（对话与生成、附件与上下文、模型与配置、工具与权限、沙箱与存储、认证限流与同步、管理端与运维、前端），每组由独立子代理只读审查，主线逐条复核后才改代码。结论落到文件、触发条件与提交号；没有复现路径的推测不计入。

## 已修复

| 级别 | 模块 | 问题 | 提交 |
| --- | --- | --- | --- |
| P0 | 沙箱 | SDK 默认把 stdout/stderr 全量累积进 `execution.logs`，渲染层事后才截断；一条 `yes` 可 OOM 整个 API 进程 | `f8fbb1c` |
| P1 | 限流 | Redis 后端下 chat / sync / change-password 共用 `user:{id}` 一个键，改密被对话流量打成 429 | `f9e5a5c` |
| P1 | 附件 | 请求总量按唯一 id 统计，重复引用可放大请求体；孤儿回收与首次发送竞态会删掉刚引用的附件；上传预检用错上限；`NoSuchKey` 被当成可重试故障 | `a517ee8` |
| P1 | 配置 | `PERMISSION_CEILING` 缓存永不失效（收紧不生效）；后台显示出厂默认而非 `.env` 生效值；`SANDBOX_IDLE_SECONDS` 可绕过跨字段校验；并发保存 500；密钥明文常驻 `_VALUES` | `d3d0fb3` |
| P1 | 可观测性 | 未捕获异常的 500 被记成 `status="none"`，5xx 错误率恒为 0 | `3b3c802` |
| P1 | 管理端 | 并发互降最后一个 superadmin 的写偏斜；安全组配置对最低一档 admin 开放 | `b3175c2` |
| P1 | 沙箱 | 回收租约用 `bytes` 与 `str` 比较，续期永远失败；旧产物在新建机器后失联；reset 被取消卡在 `destroying` | `e089bf1` |
| P1 | MCP | 真实多段结果是 `list`，图片被序列化成文本；提示词 MCP 段永不渲染；`interactive` 等级免审批；超时被冻结；metadata 可覆盖显式风险等级 | `fbeefff` |
| P1 | 前端 | 审批续跑失败会抹掉原回答与审批卡；「重新生成」可绕过硬闸门 | `7dc1903` |
| P2 | 前端 | 附件 id 与后端 UUID 契约不一致；导出 Markdown 未转义附件名；`too_many_rows` 被判成致命错误 | `cc8db40` |
| — | 工程 | 最近提交遗留的 5 个文件未通过 `ruff format --check` | `3f75f3c` |

## 未修复（需要产品或协议决策）

这些不是「没看见」，而是修复会改变外部契约或需要产品取舍。按优先级排列：

| 级别 | 模块 | 问题 | 建议 |
| --- | --- | --- | --- |
| P1 | 模型出站 | 配置 HTTP(S) 代理时，地址校验解析的是本地 DNS，实际连接由代理解析；严格模式可被稳定绕过 | 代理命中时严格模式拒绝，或 provider 客户端 `trust_env=False` 并显式配置直连 |
| P1 | 同步 | 墓碑被回收后，410 → `pull(since=0)` 的响应不含「哪些行已回收」，本地已同步的删除行会被重新 push 复活 | `PullResult` 增加 `purged_before`，客户端全量拉取后按水位对账，且不把水位以下的行标 pending |
| P1 | 附件 | 配额是单向棘轮：`used_at` 非空的行没有任何删除路径，用尽后每次上传都 409，文案却让用户「删除会话或文件」 | 增加按会话/用户的删除级联，或对已使用附件做按时间保留回收；短期至少修正文案 |
| P1 | 配置 | `rotate_provider_keys.py` 只重加密 `model_provider`，不覆盖 `app_setting` 里的 `config:TAVILY_API_KEY`；按文档轮换会丢凭据 | 扩展脚本到 `app_setting` 密文行，或禁止密钥类配置落库 |
| P2 | 可观测性 | 500 由最外层 `ServerErrorMiddleware` 生成，绕过 CORS 与安全头，跨域前端读不到 `error_id` | 把通用异常处理移进 CORS 之内的 ASGI 中间件 |
| P2 | 同步 | `pull` 的 `purged_before` 与行查询不在同一快照，回收恰好插入时游标会推进到无法再触发 410 | 同一 `REPEATABLE READ` 事务，或查完行再读一次水位取较大值 |
| P2 | 认证 | 账号锁定返回 429、未知邮箱永远 400，构成邮箱存在性枚举通道 | 锁定分支返回与未知邮箱一致的 400，限流信息只留日志/指标 |
| P2 | 上下文 | token 估算把全部 3 字节字符当宽字符，天城文/泰文等被高估 3~4 倍，可能误触发压缩或拒绝 | 在 3 字节档中扣除窄字符区间，并补随机区间测试 |
| P2 | MCP | `dict` 结构化结果仍原样返回，没有不可信定界（`list` 已修） | 包一层带标记的结构，或递归中和字符串值 |
| P2 | 沙箱 | 卡死的 `exec`（导出链路）没有客户端总预算，可永久阻塞回收循环 | `asyncio.wait_for` 包住导出/销毁，超时按失败继续 |
| P2 | 沙箱 | 导出成功但 `destroy` 报错时 `artifact_uri` 只存在局部变量，重试后产物键丢失 | 导出成功即持久化键，重试优先复用 |
| P2 | 前端 | 跨设备审批卡 `token` 为空仍渲染可提交按钮，点击必然失败（数据丢失已修，交互未修） | token 为空时只读展示「请在原设备处理」，禁止提交 |
| P2 | 前端 | 跨标签/同步重读的覆盖层只回填一半字段，审批卡与「重试」会闪断或被长期取代 | 复用 `toRuntimeMessage` 的完整字段映射 |
| P2 | 聊天 | 压缩实际未发生（`strategy="none"`）时仍记 `rejected`，污染压缩拒绝率 | 只在真正 `context_overflow` 的分支记 `rejected` |
| P2 | 聊天 | 起步建议解析把 `3.12` 当成列表编号，吃掉版本号 | 数字编号要求后面是空白且不紧跟数字 |
| P2 | 模型 | 同步路径不钳制 `max_output_tokens`；畸形 IPv6/端口让建提供商 500 或引导丢诊断 | 复用 `limits.py` 的钳制；`urlsplit`/`.port` 的 `ValueError` 转成 400 契约 |
| P2 | 管理端 | 安全组配置后端已收紧到 superadmin，但前端仍显示可编辑 | 按角色禁用输入并提示原因 |

## 回归

- 后端：`pytest -q --no-cov` 全量通过（收集 1823 项；本地跳过需要外部依赖的集成用例）。
- 前端：`vitest run` 99 个文件、1465 项全部通过；`tsc --noEmit` 通过。
- 静态检查：`ruff check` 与 `ruff format --check` 覆盖 `app tests main.py scripts evals quality`，全部通过。
- 每个修复都带了针对性回归用例；提交按功能域拆分，未混入无关改动。

## 相关源码

- `app/services/sandbox/opensandbox.py` — 输出采集上限
- `app/services/chat_service.py` — 附件引用计数与预算
- `app/runtime/permissions.py` — 权限上限实时读取
- `app/tools/mcp_client.py` — 多段结果与不可信定界
- `frontend/src/lib/chat-runs.ts` — 审批续跑的快照还原
- `frontend/src/lib/sync/mapping.ts` — 附件 id 契约
