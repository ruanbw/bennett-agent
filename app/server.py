"""FastAPI 服务装配（纯 API）：只提供 `/api/*`，不挂载前端构建产物。

前端由 Vite 独立运行（`cd client-frontend && npm run dev`），经 `VITE_API_BASE_URL` 直连本服务。
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from starlette.requests import ClientDisconnect

from app.api.admin import router as admin_router
from app.api.attachments import router as attachments_router
from app.api.auth import router as auth_router
from app.api.capabilities import router as capabilities_router
from app.api.chat import router as api_router
from app.api.chat_runs import router as chat_runs_router
from app.api.ops import router as ops_router
from app.api.sandbox import router as sandbox_router
from app.api.sync import router as sync_router
from app.api.tool_audit import router as tool_audit_router
from app.api.usage import router as usage_router
from app.config import settings
from app.config.settings import is_production_like
from app.db import (
    async_session_maker,
    audit_provider_key_decryption,
    cleanup_expired_access_tokens,
    cleanup_sync_tombstones,
    cleanup_unused_attachments,
    engine,
    run_attachment_sweeper,
    run_tombstone_sweeper,
    verify_schema_at_head,
)
from app.middleware import MaxBodySizeMiddleware, OriginGuardMiddleware, SecurityHeadersMiddleware, _BodyTooLarge
from app.observability import HttpMetricsMiddleware, RequestContextMiddleware
from app.prompts import prompt_manager
from app.services.agent_factory import aclose_agent_clients
from app.services.chat_run_service import run_delayed_orphan_sweep, run_worker_heartbeat, write_worker_heartbeat
from app.services.http_client import close_http_client
from app.services.model_service import seed_default_provider
from app.services.redis_client import close_redis
from app.services.sandbox.reaper import run_reaper
from app.services.sync_notifier import close_notifier
from app.services.system_config_service import load_and_apply, overridden_count, run_config_refresher
from app.version import APP_VERSION

logger = logging.getLogger(__name__)


async def _cleanup_expired_sessions_on_startup() -> None:
    """启动时清理过期会话行（best-effort，为何要显式清理见 `app.db.cleanup_expired_access_tokens`）。

    清理失败只记警告：数据库被锁之类的瞬时故障不该把服务拦在启动之外。
    """
    try:
        removed = await cleanup_expired_access_tokens(settings.session_lifetime_seconds)
    except Exception:  # noqa: BLE001 - 维护动作的任何故障都必须与启动隔离
        logger.warning("启动清理过期会话失败（不影响启动）", exc_info=True)
        return

    if removed:
        logger.info("启动清理过期会话: 删除=%d", removed)


async def _sweep_unused_attachments_on_startup() -> None:
    """启动时回收一次孤儿附件（best-effort）。与其它维护动作同一条原则：失败不影响启动。"""
    try:
        removed = await cleanup_unused_attachments(settings.attachment_orphan_retention_hours)
    except Exception:  # noqa: BLE001 - 维护动作的任何故障都必须与启动隔离
        logger.warning("启动回收孤儿附件失败（不影响启动）", exc_info=True)
        return

    if removed:
        logger.info("启动回收孤儿附件: 删除=%d", removed)


async def _sweep_sync_tombstones_on_startup() -> None:
    """启动时回收一次过期墓碑（best-effort，为什么要回收见 `app.db.cleanup_sync_tombstones`）。

    与过期会话清理同样的取舍：失败只记警告，数据库被锁之类的瞬时故障不该把服务拦在启动之外
    ——常驻循环会在下一轮补上。
    """
    try:
        purged = await cleanup_sync_tombstones(settings.sync_tombstone_retention_days)
    except Exception:  # noqa: BLE001 - 维护动作的任何故障都必须与启动隔离
        logger.warning("启动回收同步墓碑失败（不影响启动）", exc_info=True)
        return

    if purged:
        logger.info("启动回收同步墓碑: 删除=%d", purged)


async def _sweep_orphaned_chat_runs_on_startup() -> None:
    """启动清扫残留的非终态后台 run（设计 §5.5 的启动一次落法，见
    `chat_run_service.sweep_orphaned_runs_on_startup` 的单进程假设声明）。

    与上面几位启动清理同口径：失败只记警告不阻断启动——清扫是维护动作，数据库瞬时故障
    不该把服务拦在启动之外（残留行还在，下次启动或机会式过期路径仍能处理）。
    """
    try:
        from app.services.chat_run_service import sweep_orphaned_runs_on_startup

        swept = await sweep_orphaned_runs_on_startup()
    except Exception:  # noqa: BLE001 - 维护动作的任何故障都必须与启动隔离
        logger.warning("启动清扫残留后台 run 失败（不影响启动）", exc_info=True)
        return

    if swept:
        logger.info("启动清扫残留后台 run: %d 个判 failed", swept)


def _warn_if_auth_rate_limit_is_global() -> None:
    """反代部署 + 未配 `trusted_proxy_headers` 时告警：认证限流会退化成全站单桶。

    代码侧判断不出部署形态，只能靠启动日志说明；登录/注册没有账号身份，无法像对话端点那样按账号计数。
    """
    if settings.auth_rate_limit_per_minute <= 0:
        return

    headers_configured = bool(settings.trusted_proxy_headers.strip())
    ips_configured = bool(settings.trusted_proxy_ips.strip())

    if headers_configured and not ips_configured:
        # 只配标头不配代理网段等于「谁来都信」：限流器会 fail closed 不采信标头，但部署者得知道它不生效。
        logger.warning(
            "TRUSTED_PROXY_HEADERS 已配置但 TRUSTED_PROXY_IPS 为空：代理标头不会被采信，"
            "认证限流将按直连地址计数；如确实在反向代理之后，请补上 TRUSTED_PROXY_IPS。"
        )

    if headers_configured and ips_configured:
        return

    logger.warning(
        "认证限流按 client.host 计数：若本服务部署在反向代理之后，所有请求会被算作同一个来源"
        "（全站共享 %d 次/分钟）。请在代理上设置 X-Forwarded-For 并同时配置"
        " TRUSTED_PROXY_HEADERS 与 TRUSTED_PROXY_IPS，或直连后端。",
        settings.auth_rate_limit_per_minute,
    )


def validate_prompts() -> None:
    """启动自检：编译全部模板，并确认主系统提示词能渲染出内容。

    模板坏是纯文件问题，启动即失败好过等第一条用户消息才在预算预检里炸成「请求处理失败」。
    抛 `PromptTemplateError`，由 lifespan 记 error 并中止启动。
    """
    from app.services.agent_factory import render_system_prompt

    names = prompt_manager.validate_templates()
    # 语法通过不代表能渲染：缺变量（StrictUndefined）与「渲染成空串」都只有真渲染才暴露
    rendered = render_system_prompt()
    logger.debug("提示词自检通过：%d 个模板，系统提示词 %d 字符", len(names), len(rendered))


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    try:
        validate_prompts()
    except Exception as exc:  # noqa: BLE001 - 统一转成启动失败，日志里点明原因
        logger.error("提示词自检失败，服务不会启动: %s", exc)
        raise

    # 建表必须在处理任何请求之前完成（认证依赖会查 user / access_token）；幂等，见 app/db.py:verify_schema_at_head。
    await verify_schema_at_head()

    # 系统配置的权威来源是库（`app_setting` 里的 `config:` 行），env 只是「库里没有覆盖值」时的初始默认。
    # 必须在下面所有读配置的动作之前落进 `settings` 单例：MCP 发现、沙箱工具装配、限流配额与预算
    # 全都读那个单例，晚一步就等于没配。加载失败只告警——配置坏了不该让站点起不来。
    try:
        async with async_session_maker() as config_session:
            await load_and_apply(config_session)
        logger.info("系统配置已就绪：%d 项覆盖值生效", overridden_count())
    except Exception:  # noqa: BLE001 - 见上：加载失败沿用环境变量默认
        logger.warning("加载系统配置失败，本次启动沿用环境变量默认（不影响启动）", exc_info=True)

    # 库里没有任何提供商时用环境变量引导出一条默认网关（只写库不联网），管理后台没配也有人能用。
    try:
        if await seed_default_provider():
            logger.info("模型提供商已从环境变量完成引导，可在管理后台继续维护")
    except Exception:  # noqa: BLE001 - 引导失败不应阻止服务启动
        logger.warning("模型提供商引导失败（不影响启动）", exc_info=True)

    await _cleanup_expired_sessions_on_startup()
    await _sweep_sync_tombstones_on_startup()
    await _sweep_unused_attachments_on_startup()
    # 残留后台 run 清扫放在其它启动清理之后、开始接客之前：清扫按 worker 存活键判死，此刻
    # 本进程还没起过任何 segment 任务，不存误杀自己的窗口（见清扫函数）；放后面也是因为
    # 它读的回执窗设置可能已被上面的系统配置加载覆盖。
    await _sweep_orphaned_chat_runs_on_startup()
    _warn_if_auth_rate_limit_is_global()
    await _warn_if_provider_keys_are_undecryptable()
    await _ensure_object_storage()
    await _discover_mcp_tools()

    # 后台 run 的 worker 存活键：别的实例的启动清扫靠它区分「这个 worker 还在跑」与「进程已死」。
    # 先同步写第一拍再起循环：保证本进程开始接客前键已经在 Redis 里，不被别的实例的启动清扫
    # 误判。心跳在接客后一直续着（uvicorn --workers N 下每个进程各有一份，键名含 host:pid）；
    # 与下面几个常驻任务同一套停机顺序：先置 stop，再等它退出。
    await write_worker_heartbeat()
    stop_chat_run_heartbeat = asyncio.Event()
    chat_run_heartbeat_task = asyncio.create_task(
        run_worker_heartbeat(stop_chat_run_heartbeat), name="chat-run-worker-heartbeat"
    )
    # 启动清扫只扫一次会漏：旧进程的心跳键在重启后最长还能活一个 TTL，那一次按存活键
    # 会把它当活 worker 跳过、之后再没人看。等 TTL 过后再扫一次（延迟补扫），旧键过期后
    # 同 host 同 PID 重启留下的 running 行才会被判死（worker id 带 nonce，不会撞旧 id）。
    stop_chat_run_orphan_sweep = asyncio.Event()
    chat_run_orphan_sweep_task = asyncio.create_task(
        run_delayed_orphan_sweep(stop_chat_run_orphan_sweep), name="chat-run-delayed-orphan-sweep"
    )

    # 回收循环必须挂在 lifespan 里，而不是只挂在 `main.py`：以 `uvicorn app.server:app`
    # 直启时（文档里存在这条路径）没有任何进程回收，租约停在 ready 且 provider_ref 指向
    # 已被 provider 超时杀掉的机器，之后每次 exec 都是「执行环境不存在」，而且**永远不会
    # 重建**，节点池配额只增不减。两个启动点同时跑也安全：`run_reaper` 靠 Redis 租约互斥。
    stop_reaper = asyncio.Event()
    reaper_task = asyncio.create_task(run_reaper(stop_reaper), name="sandbox-reaper")

    # 墓碑回收同样是「时间驱动的后台动作」：不挂在请求路径上，也没有别的地方会替它跑。
    # 与沙箱回收共用一套停机顺序（先置 stop 再等这一轮跑完），理由见下面 finally 里的注释。
    stop_tombstones = asyncio.Event()
    tombstone_task = asyncio.create_task(
        run_tombstone_sweeper(
            stop_tombstones,
            retention_days=settings.sync_tombstone_retention_days,
            interval_seconds=settings.sync_tombstone_sweep_interval_seconds,
        ),
        name="sync-tombstone-sweeper",
    )

    # 孤儿附件（上传成功但从未发送）没有界面可删，只能靠时间驱动回收。
    stop_attachments = asyncio.Event()
    attachment_task = asyncio.create_task(
        run_attachment_sweeper(
            stop_attachments,
            retention_hours=settings.attachment_orphan_retention_hours,
        ),
        name="attachment-sweeper",
    )

    # 配置的权威来源在库里，而「别的实例改了什么」只有主动去读才知道：后台刷新让没人访问的实例
    # 也能收敛（请求路径上的机会式刷新做不到这一点）。多实例部署的收敛上限 = 间隔 + 缓存 TTL。
    stop_config = asyncio.Event()
    config_task = asyncio.create_task(run_config_refresher(stop_config), name="system-config-refresher")

    try:
        yield
    finally:
        # 先停回收：停机的顺序是「不再接活 → 收尾」，而正在销毁的机器由 `main.py` 那条
        # 任务在 serve() 返回后继续跑完（见那里的注释）。
        stop_reaper.set()
        # 墓碑回收只是几条 SQL，不涉及外部 provider：等不到就直接取消，不给停机加延迟。
        stop_tombstones.set()
        stop_attachments.set()
        # 配置刷新最多是一次单表读，同样等不到就取消：停机期间不值得为它多等一秒。
        stop_config.set()
        # 心跳只是一次 SET；置 stop 后它会在下一拍立刻退出，不等满一个间隔。键本身不删，
        # 留一个 TTL 的缓冲给还在这台实例上收尾的 run（见 run_worker_heartbeat）。
        stop_chat_run_heartbeat.set()
        try:
            await asyncio.wait_for(chat_run_heartbeat_task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            chat_run_heartbeat_task.cancel()
        stop_chat_run_orphan_sweep.set()
        try:
            await asyncio.wait_for(chat_run_orphan_sweep_task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            chat_run_orphan_sweep_task.cancel()
        try:
            await asyncio.wait_for(config_task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            config_task.cancel()
        try:
            await asyncio.wait_for(tombstone_task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            tombstone_task.cancel()
        try:
            # 一轮回收最多删 200 个对象；停机只等 5 秒，等不到就取消（下一轮重来）。
            await asyncio.wait_for(attachment_task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            attachment_task.cancel()
        try:
            # 等当前这一轮回收跑完（通常 <5s）：正在销毁的机器不能被半路取消，否则租约停在
            # `destroying`，要等 15 分钟才能被重抢。上限 15s 是为了和 `docker-compose.yml` 的
            # `stop_grace_period: 25s`（5s 优雅关闭 + 15s 收尾）对齐。
            await asyncio.wait_for(reaper_task, timeout=15)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            reaper_task.cancel()

        # yield 点收到异常（上层取消）也要走到关闭，否则 httpx 客户端与连接池都会漏。
        try:
            await close_http_client()
        except Exception:  # noqa: BLE001 - 单个资源关闭失败不能遮蔽另一个资源
            logger.warning("关闭共享 HTTP 客户端失败", exc_info=True)
        try:
            # 装配期每个缓存槽各建过一个 `httpx.AsyncClient`（见 `agent_factory`）。它们不归
            # 共享客户端管，`reset_agent_cache()` 又是同步函数关不了协程资源，所以停机时必须
            # 在这里逐个 aclose：否则连接池随缓存槽位数放大，`--reload` / worker 回收后
            # 旧连接一直挂在宿主上。
            await aclose_agent_clients()
        except Exception:  # noqa: BLE001 - 同上，互不遮蔽
            logger.warning("关闭装配期的 HTTP 客户端失败", exc_info=True)
        try:
            # 同步唤醒的转发任务要先停，再关 Redis 连接池：顺序反了任务会在已关连接上报错刷日志。
            await close_notifier()
        except Exception:  # noqa: BLE001 - 同上
            logger.warning("关闭同步唤醒订阅失败", exc_info=True)
        try:
            await close_redis()
        except Exception:  # noqa: BLE001 - 同上，几个清理动作互不遮蔽
            logger.warning("关闭 Redis 连接失败", exc_info=True)
        try:
            await _close_mcp_clients()
        except Exception:  # noqa: BLE001 - 同上
            logger.warning("关闭 MCP 客户端失败", exc_info=True)
        try:
            await engine.dispose()
        except Exception:  # noqa: BLE001
            logger.warning("释放数据库连接失败", exc_info=True)


async def _warn_if_provider_keys_are_undecryptable() -> None:
    """启动时逐条试解提供商的 API Key，解不开的逐个点名。

    换了 `AUTH_SECRET` 后请求不带 Authorization → 上游 401 → 用户看到「密钥未设置」，没人会想到是密钥换了。
    启动日志是唯一能直接说出后者的地方；`/health/ready` 里也带同样的信息。
    """
    try:
        broken = await audit_provider_key_decryption()
    except Exception:  # noqa: BLE001 - 自检失败不该阻止启动
        logger.warning("API Key 解密自检失败（不影响启动）", exc_info=True)
        return
    if broken:
        logger.error(
            "有 %d 个提供商的 API Key 解密失败（AUTH_SECRET 可能已更换）：%s。"
            "这些提供商在对话时不会发送 Authorization，请到管理后台重新填写密钥。",
            len(broken),
            ", ".join(broken),
        )


async def _ensure_object_storage() -> None:
    """启动时确保沙箱产物用的桶存在（幂等，失败不阻止启动）。

    只有沙箱产物用它（见 `app/services/sandbox/artifacts.py`），导出是尽力而为，未开沙箱时整段跳过。
    `S3_CREATE_BUCKET=false` 时不建桶，但仍做一次可达性检查，让「端点填错」在启动日志里暴露。
    `ensure_bucket` 无条件调用：它内部按 `S3_CREATE_BUCKET` 决定是否建桶（关时立刻返回），
    而 `SANDBOX_ARTIFACT_RETENTION_DAYS>0` 的产物过期规则也经同一入口在启动期下发——
    只在建桶开关开启时才调它，会让用外部托管桶的部署永远下发不了规则。
    保留天数 = 0 时那条路径在任何存储请求前返回，行为与从前一致。
    """
    from app.services.storage import StorageNotConfigured, get_object_store

    if not settings.sandbox_enabled:
        return
    store = get_object_store()
    try:
        await store.ensure_bucket()
        ok, reason = await store.health()
        if not ok:
            logger.warning("对象存储不可用（沙箱产物导出会失败）: reason=%s", reason)
    except StorageNotConfigured as exc:
        logger.warning("对象存储未配置，沙箱产物将不会被导出: %s", exc)
    except Exception:  # noqa: BLE001 - 见 docstring：不影响启动
        logger.warning("对象存储初始化失败（不影响启动）", exc_info=True)


async def _close_mcp_clients() -> None:
    """关掉 MCP 客户端，让 stdio server 的子进程跟着退出。

    `keep_alive` 默认为 True，子进程跨 run 常驻；SDK 只在 transport `disconnect()` 时结束进程树，
    而没有任何代码在关闭流程里进出过 toolset。不做这一步，worker 回收 / `--reload` 后 `npx`（及其
    node 子进程）会成孤儿一直趴在宿主上，同一 server 反复重启还会叠加。
    """
    from app.tools.mcp_client import get_mcp_registry

    for binding in get_mcp_registry().bindings():
        try:
            await binding.raw.client.close()
        except Exception:  # noqa: BLE001 - 单个 server 关不掉不能遮蔽其它 server
            logger.warning("关闭 MCP server %s 的连接失败", binding.config.name, exc_info=True)


async def _discover_mcp_tools() -> None:
    """启动时发现 MCP 工具，让提示词与能力探针拿到真实清单。

    `render_system_prompt` 是同步的、只读缓存好的工具快照；发现要建连，放第一轮会撞上 SSE 总预算。
    失败不阻止启动（MCP 是增强能力），但要记下哪个 server 连不上（`discovery_error` 也进 `/api/capabilities`）。
    """
    from app.tools.mcp_client import get_mcp_registry

    registry = get_mcp_registry()
    if not registry.configs:
        return

    try:
        tools = await registry.discover()
    except Exception:  # noqa: BLE001 - 发现失败不该让服务起不来
        logger.warning("MCP 工具发现失败（不影响启动，内置工具照常可用）", exc_info=True)
        return

    error = registry.discovery_error
    if error:
        logger.warning("部分 MCP server 不可用：%s（对应工具不会出现在本轮装配里）", error)
    if tools:
        logger.info(
            "MCP 工具已就绪：%s",
            "、".join(f"{info.server}__{info.name}" for info in tools),
        )


def _api_docs_enabled() -> bool:
    """是否暴露 /docs、/redoc 与 /openapi.json。

    `None` 表示按环境决定：生产级环境（production/staging）下这些页面把端点结构白送给未认证访客，
    其余环境保留。staging 与 production 用同一套判定——它能被公网访问，漏关等于少了一道侦察面。
    """
    if settings.enable_api_docs is None:
        return not is_production_like(settings.app_env)
    return settings.enable_api_docs


#: OpenAPI 分组说明：/docs 左侧只有英文 tag 名（auth/chat…），新人分不清哪组是登录、哪组是管理。
#: `tests/test_server.py` 锁住「没有端点落在未声明的 tag 下」，新增路由不会忘了分组。
_API_TAGS = [
    {
        "name": "auth",
        "description": "注册、登录、登出、当前用户。会话是 HttpOnly cookie，登录接口用表单编码。",
    },
    {
        "name": "chat",
        "description": "模型列表、SSE 对话与标题生成。`POST /api/chat` 返回 `text/event-stream`。",
    },
    {
        "name": "attachments",
        "description": (
            "聊天附件：上传原件到对象存储、按 id 读取。附件是用户私有的，下载按 "
            "`(id, user_id)` 鉴权；聊天请求里只引用 id。"
        ),
    },
    {
        "name": "capabilities",
        "description": "运行时能力探针：报告实际装配的工具（如是否可联网搜索）。",
    },
    {
        "name": "sandbox",
        "description": (
            "隔离执行环境「我的电脑」（每个用户一台、跨会话共用）：心跳续命与状态查询。"
            "执行类操作只经由 Agent 的工具调用，不对外暴露直接执行接口。"
        ),
    },
    {
        "name": "sync",
        "description": "本机数据增量同步：push 逐行接受或拒绝，pull 用不透明游标做长轮询。",
    },
    {
        "name": "usage",
        "description": "用量账本：登录用户查本人某月 token 合计与按模型拆分（全站汇总在 admin 下）。",
    },
    {
        "name": "admin",
        "description": "提供商 / 模型 / 用户管理。需要 admin 及以上；角色调整仅 superadmin。",
    },
]


#: 不需要登录、因而不该在文档里标「需要 cookie 会话」的端点。
#: reset-password / mfa/verify 只凭请求体里的令牌 / 半程令牌，不依赖当前用户 cookie。
#: 刻意显式：新增公开端点必须改这里，`tests/test_server.py` 会逼你做这个决定。
_PUBLIC_PATHS = frozenset({"/api/auth/register", "/api/auth/login", "/api/auth/reset-password", "/api/auth/mfa/verify"})

#: OpenAPI 里的 HTTP 方法（`paths` 下还有 `parameters` 这类非方法键，必须过滤掉）。
_HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})


def _install_cookie_security_scheme(app: FastAPI) -> None:
    """在 OpenAPI 里把会话声明成 cookie，让 /docs 标出哪些端点需要认证。

    公开端点（注册/登录）不加 `security`：否则客户端生成器会在登录前就要凭据，形成死循环。
    """

    def custom_openapi() -> dict:
        if app.openapi_schema is not None:
            return app.openapi_schema

        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
            tags=_API_TAGS,
        )
        schemes = schema.setdefault("components", {}).setdefault("securitySchemes", {})
        # 复用 fastapi-users 已声明的 `APIKeyCookie`：再加一个等价方案会让客户端生成器要用户二选一。
        scheme_name = "APIKeyCookie"
        scheme = schemes.setdefault(
            scheme_name,
            {
                "type": "apiKey",
                "in": "cookie",
                "name": settings.auth_cookie_name,
            },
        )
        scheme["description"] = (
            "登录成功后由服务端写入的 HttpOnly 会话 cookie（不透明 token，非 JWT）。"
            "浏览器会自动携带；用 curl 调试时需要 `-c/-b` 保存与回传。"
        )

        for path, methods in schema.get("paths", {}).items():
            if path in _PUBLIC_PATHS:
                continue
            for method, operation in methods.items():
                if method.lower() not in _HTTP_METHODS:
                    continue
                operation["security"] = [{scheme_name: []}]

        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]


def _install_unhandled_error_handler(app: FastAPI) -> None:
    """未捕获异常统一返回 500 + 关联 ID：uvicorn 的纯文本 500 让前端只能显示「请求失败」。

    流式对话自己下发 `error` 事件（SSE 已发 200），不经这里。异常原文可能含 SQL、路径与凭据，只回 ID。
    """
    from fastapi import Request
    from fastapi.responses import JSONResponse

    from app.observability import REQUEST_ID_HEADER

    @app.exception_handler(Exception)
    async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:  # noqa: ARG001
        # 从 scope 取而不是 `current_request_id()`：本处理器被 FastAPI 装进最外层 `ServerErrorMiddleware`，
        # 跑到这里时 `RequestContextMiddleware` 的 finally 已把 ContextVar 复位，原来取到的是 None，
        # 500 于是永远带 `error_id="-"`——用户报障给的这个编号在日志里一条也搜不到。
        # `request.state` 读的就是同一个 `scope["state"]`，而 scope 对象在整条链路里是同一个。
        error_id = getattr(request.state, "request_id", None) or "-"
        logger.exception("未处理异常 (error_id=%s, path=%s)", error_id, request.url.path)
        return JSONResponse(
            status_code=500,
            content={
                "detail": f"服务器内部错误，请重试（错误编号 {error_id}）",
                "error_id": error_id,
            },
            # 之前的 500 没有这个头：「ID 同时出现在响应头 / 日志 / 错误体」的承诺只在这一条路径上不成立。
            headers={REQUEST_ID_HEADER: error_id},
        )


class UnhandledErrorMiddleware:
    """在 CORS / 安全头内侧兜住未捕获异常，返回与 `_install_unhandled_error_handler` 同形状的 500。

    为什么不能只靠 FastAPI 的 `@app.exception_handler(Exception)`：它被装进最外层的
    `ServerErrorMiddleware`，500 由那里直接 `send`，绕过 CORS 与安全头。跨域部署时浏览器
    只看到一个 `Failed to fetch`，读不到 `error_id`，也分不清 500 与断网。

    位置必须在 CORS 内侧（注册顺序比 CORS 早）：响应仍会经过 CORS 与安全头中间件。
    """

    def __init__(self, app: Any) -> None:  # noqa: ANN401 - ASGI app
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:  # noqa: ANN401
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except (_BodyTooLarge, ClientDisconnect):
            # 这两个不是未处理异常：前者是 MaxBodySizeMiddleware 的请求体上限控制流
            # （由它负责回 413 并计数），后者是客户端主动断开。必须原样放给外层中间件，
            # 不能被下面的 500 兜底抢走。
            raise
        except Exception:
            if started:
                # SSE / 流式响应已经发出 200：只能交给最外层记录并断开，不能再写第二个响应。
                raise
            from fastapi.responses import JSONResponse

            error_id = (scope.get("state") or {}).get("request_id") or "-"
            logger.exception("未处理异常 (error_id=%s, path=%s)", error_id, scope.get("path", ""))
            response = JSONResponse(
                status_code=500,
                content={
                    "detail": f"服务器内部错误，请重试（错误编号 {error_id}）",
                    "error_id": error_id,
                },
            )
            await response(scope, receive, send)


def create_app() -> FastAPI:
    docs_enabled = _api_docs_enabled()
    app = FastAPI(
        title=f"{settings.assistant_name} Agent API",
        description=(
            "基于 FastAPI + PydanticAI + LiteLLM 的对话助手服务。\n\n"
            "除注册与登录外，所有 `/api/*` 都要求 HttpOnly cookie 会话；"
            "接口文档默认只在非生产环境（development/test）暴露，可用 `ENABLE_API_DOCS=true` 显式打开。"
        ),
        # 版本号只有这一个来源（已安装包的元数据），不与 pyproject 各说各话
        version=APP_VERSION,
        openapi_tags=_API_TAGS,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )

    _install_cookie_security_scheme(app)
    _install_unhandled_error_handler(app)
    # 注册在 CORS/安全头之前 = 位于它们内侧：500 也会带 CORS 与安全头。
    app.add_middleware(UnhandledErrorMiddleware)

    cors_origins = settings.get_cors_origins()
    if settings.cors_allow_credentials and "*" in cors_origins:
        # 浏览器一律拒绝「通配来源 + 携带凭据」，静默降级比启动报错难查得多，所以要求具体域名。
        raise ValueError(
            'CORS 配置无效：cors_allow_credentials=True 时 cors_allowed_origins 不能包含 "*"，'
            "浏览器会拒绝该组合；请改成具体来源（如 https://app.example.com）。"
        )

    # 请求体上限 / 跨站守卫必须在 CORS 之前注册（后注册的更外层），这样 413/403 也带 CORS 头。
    # 不传 max_bytes：上限是可在线调整的配置项，由中间件每次请求现读 `settings`（见该类 docstring）。
    app.add_middleware(MaxBodySizeMiddleware)
    app.add_middleware(
        OriginGuardMiddleware,
        allowed_origins=cors_origins,
        # `*` 在 cors_origins 里只影响 CORS 响应头；要真的放开写请求必须显式开这个开关。
        allow_any_origin=settings.csrf_allow_any_origin,
    )

    # 指标放在 CORS 之内：后注册的更外层，所以它必须在 CORS 之前注册，才能给业务响应计时
    # 又不把被 CORS 短路的 OPTIONS 预检算进请求率（那会让错误率分母虚高、还混进 `<unmatched>`）。
    app.add_middleware(HttpMetricsMiddleware)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=settings.cors_allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
        # 不写这一行浏览器只放行 6 个简单响应头，前端读不到限流信息，没法告诉用户还要等几秒。
        # X-Chat-Run-Id：跨域部署时前端要读得到头才能把 run_id 存进会话状态做续看。
        expose_headers=[
            "Retry-After",
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "X-RateLimit-Reset",
            "X-Chat-Run-Id",
        ],
    )

    # 请求 ID 要在最外层之一：连外层中间件产生的 413/403 也带 X-Request-ID。
    app.add_middleware(RequestContextMiddleware)

    # 最后注册 = 最外层：连 CORS/限流产生的错误响应也带上安全头。
    # HSTS 跟随 auth_cookie_secure：cookie 标了 Secure 才说明部署确实走 HTTPS。
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.auth_cookie_secure)

    app.include_router(auth_router)
    app.include_router(attachments_router)
    app.include_router(api_router)
    # 后台 run 端点（灰度开关关时内部一律 404，装配本身不改变老路径）。
    app.include_router(chat_runs_router)
    app.include_router(capabilities_router)
    app.include_router(sandbox_router)
    app.include_router(admin_router)
    app.include_router(sync_router)
    app.include_router(tool_audit_router)
    app.include_router(usage_router)
    # Ops 路由不该出现在业务 API 文档里，但仍要 tag 供分组测试检查。
    app.include_router(ops_router)

    return app


app = create_app()
