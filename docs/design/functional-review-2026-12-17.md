---
title: 功能模块复审（2026-12-17 第三轮）
description: 2026-12-17 按功能域回读全部模块的复审记录：本轮确认的问题、修复提交与回归结果。
---

# 功能模块复审（2026-12-17 第三轮）

基线是 `c8e2b7b`，在独立 worktree 的分离 HEAD 上逐模块回读源码复核：对话/后台 run、上下文与压缩、审批与权限、
工具/MCP、模型与容灾、配置与密钥、认证/限流/同步、附件与存储、沙箱、管理端与用户端前端、质量平台与脚本。
逐条结论先对照上一轮已修清单（[功能模块复审（2026-12-15）](./functional-review-2026-12-15.md)），
确认后按问题拆成独立提交，**一个修复一个提交**，最终快进合回 `master`。

## 本轮已修复

| 级别 | 模块 | 问题 | 提交 |
| --- | --- | --- | --- |
| P2 | 管理配置 | 目录接口只按分组给只读态：`AUTH_RATE_LIMIT_PER_MINUTE` / `ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR` 在 limits 组，普通 admin 仍可编辑，填完保存才被后端 403；现在由 `requires_superadmin` 统一派生 `superadmin_only` 字段，前后端共用一份判据 | `764fb37` |
| P1 | 模型 | 数据库模式下 `FALLBACK_MODEL_NAME` 以裸 `model_id` 比较，按文档写成路由键（`slug/model_id`）时永远匹配不到备用模型却只打一条告警；改为匹配路由键（兼容裸 id），并把主模型自己的路由键当作同名禁用 | `663681d` |
| P2 | 管理配置 | 字段约束为 `gt=/lt=`（`CONTEXT_SAFETY_RATIO`、`SANDBOX_CPU`）时目录只给出 `minimum=0` 展示值，后台校验放行 0、提示写成「不小于 0」，提交后才 422；目录补 `minimum_exclusive` / `maximum_exclusive`，前端按开闭区间校验与提示 | `4df7242` |
| — | 工程 | 管理端 `config-value.ts` / `config-value.test.ts` 未过 Prettier | `3150090` |

## 未修 / 留待后续

- 第一轮列出的「配置 HTTP(S) 代理时严格模式解析的是本地 DNS、实际由代理解析」仍需产品/协议决策。
- 第一轮列出的附件配额单向棘轮（`used_at` 非空后无删除路径）仍需配额回收策略决策。
- 第一轮列出的 MCP `dict` 结构化结果不可信定界仍需先定契约。
- 已知限制（第二轮已记录）：备用模型的 `supports_vision` 不参与带图预检，切换后仍可能由上游 400 拒绝。

## 回归

- 后端：`pytest -q --no-cov -p no:cacheprovider` 全绿（退出码 0）。
- 管理端：14 个文件 / 220 项 vitest 通过；`tsc -b --noEmit`、eslint、prettier 通过。
- 用户端：106 个文件 / 1690 项 vitest 通过；`tsc --noEmit`、oxlint 通过。
- 每个修复都带针对性回归用例（后端 `tests/test_admin_users.py`、`tests/test_system_config.py`、`tests/test_model_acl_vision.py`；管理端 `catalog.test.ts`、`config-value.test.ts`）。
