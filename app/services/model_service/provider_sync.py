"""提供商/模型的写用例与上游同步：自己开会话，出站校验、错误翻译与引导都在这一层。

仓储（`provider_repo`）只管行级读写，所以「建/改提供商要不要拦地址、撞唯一约束报什么错」这类
判定必须留在用例里——它们决定管理员看到的是 400 还是 500。
"""

import asyncio
import ipaddress
import logging
import random
import uuid
from urllib.parse import urlsplit

from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.db import ModelProvider, ProviderModel, async_session_maker
from app.roles import ALL_ROLES, ROLE_USER
from app.services.admin_audit import record_admin_audit
from app.services.http_client import get_http_client
from app.services.model_service import provider_repo, upstream
from app.services.model_service.errors import (
    ApiKeyRequiredError,
    DuplicateModelError,
    InvalidModelStateError,
    ProviderFetchError,
    ProviderNotFoundError,
)
from app.services.model_service.gateway import build_models_url
from app.services.model_service.limits import (
    MAX_CONTEXT_WINDOW,
    MAX_OUTPUT_TOKENS,
    MIN_CONTEXT_WINDOW,
    MIN_OUTPUT_TOKENS,
)
from app.services.model_service.outbound_guard import (
    _is_metadata_range,
    _warn_plaintext_key_over_public_http,
    reject_private_target,
)
from app.services.model_service.presets import AUTH_STYLES, get_preset
from app.services.model_service.provider_repo import invalidate_model_snapshot_cache
from app.services.model_service.upstream import (
    UpstreamModel,
    UpstreamResponseTooLargeError,
    bounded_description,
    get_bounded_json,
    next_page_cursor,
    next_page_offset,
    parse_upstream_models,
    raw_exceeds_limit,
    raw_serialized_size,
)
from app.services.model_target import build_auth_headers as _build_auth_headers

logger = logging.getLogger(__name__)

#: 管理后台的「测试连接 / 同步」是显式动作，可以等久一点，但不能无限挂住。
PROVIDER_SYNC_TIMEOUT_SECONDS = 15.0

#: 整个同步（含翻页与重试）的总时长上限。单看单页超时是不够的：15s × 上限 20 页 = 300s，
#: 而反代通常 60s 就断，管理员看不到结果就会重试 → 两个并发同步。
PROVIDER_SYNC_TOTAL_TIMEOUT_SECONDS = 45.0

#: 额外重试次数（只重试一次）：模型列表接口无副作用、可安全重试；但上游持续 5xx 时要尽快
#: 把故障暴露给管理员，而不是在 deadline 前反复重打。
SYNC_RETRY_ATTEMPTS = 1

#: 重试退避上界（秒）：`random.uniform` 抖动，避免上游恢复的那一瞬间所有管理请求同时冲上去。
SYNC_RETRY_BACKOFF_SECONDS = 0.5

#: 同步翻页上限：触顶说明上游 `has_more` 恒为 true，宁可截断留日志也不无限打下去。
SYNC_MAX_PAGES = 20

DEFAULT_PROVIDER_NAME = "默认网关"

#: 「未提供」哨兵；不能拿 None 表示不改，管理员需要能把 API key 清空。
_UnsetType = type("_UNSET_SENTINEL", (), {})  # 哨兵类型：参数声明里用于排除 None 语义
_UNSET = _UnsetType()

#: 引导地址必须带 http(s) scheme：写成 `localhost:4000` 时 httpx 在首次请求前抛
#: `UnsupportedProtocol`，而用户看到的只是「模型不可用」。
_BOOTSTRAP_ALLOWED_SCHEMES = frozenset({"http", "https"})


def _default_display_name(model_id: str) -> str:
    """上游没给展示名时取 id 最后一段（`openai/gpt-4o` -> `gpt-4o`）。"""
    return model_id.rsplit("/", 1)[-1] or model_id


def _validate_min_role(value: object) -> str:
    """校验 `min_role` 必须落在 `app.roles` 三档内并返回归一后的字符串。

    管理端 schema 已先挡一道（422），这里是服务层兜底：直接调服务层（脚本、评测装配）
    传错一个字母时抛 `InvalidModelStateError`（路由层映射 400），而不是交给 `Role.parse`
    静默降级为 `user`——管理员想设 `admin` 却拼错成 `admni`，静默变全员可用比报错危险得多。
    """
    cleaned = str(value).strip().lower() if value is not None else ""
    if cleaned not in ALL_ROLES:
        raise InvalidModelStateError(f"min_role 必须是 {list(ALL_ROLES)} 之一（收到 {value!r}）")
    return cleaned


def _usable_context_window(value: int | None, *, model_id: str) -> int | None:
    """上游报的窗口只在 `[MIN_CONTEXT_WINDOW, MAX_CONTEXT_WINDOW]` 内才采信，其余一律当「未知」。

    区间与手填校验（`app/schemas/admin.py` 的 `context_window` Field）必须是同一套，否则同一条
    规则会有两个答案：管理员填 1024 被 422 拒掉，同步却能把上游的 1024 写进库，模型照样 100% 不可用。

    两个方向都有真实故障，且都不该落到管理员头上：
    - 太小（上游常报 1024/2048 这类本地小模型的窗口）：`build_budget` 扣掉系统提示词与工具 schema
      的固定开销后 `limit_tokens` 算成 0，该模型每一轮对话都判超限；
    - 太大（某些网关把窗口按字节数报出来）：列是 PG `INTEGER`，asyncpg 抛 `DataError`——它不是
      `IntegrityError`，同步接口直接 500，管理员只看到「同步失败」，删掉整条记录才知道是哪一个。

    当「未知」（None）而不是拒收整条模型：窗口只是元数据，缺了它会退回 `token_budget` 的
    「上游没报就一律放行 / 用备用窗口」路径，比让一个模型从清单里消失温和得多。
    """
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        return None
    if MIN_CONTEXT_WINDOW <= value <= MAX_CONTEXT_WINDOW:
        return value
    logger.info(
        "忽略上游报的不可用 context_window（模型=%s 值=%s，应落在 %d..%d）",
        model_id,
        value,
        MIN_CONTEXT_WINDOW,
        MAX_CONTEXT_WINDOW,
    )
    return None


def _usable_max_output_tokens(value: int | None, *, model_id: str) -> int | None:
    """上游报的输出上限只在 `[MIN_OUTPUT_TOKENS, MAX_OUTPUT_TOKENS]` 内采信，其余当「未知」。

    与手填校验同一套边界：0/负值会让模型被当成不能输出，`2**31` 级的值会溢出 PG INTEGER，
    同步接口直接 500。缺省不影响对话（预算回退到「上游没报」的路径）。
    """
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        return None
    if MIN_OUTPUT_TOKENS <= value <= MAX_OUTPUT_TOKENS:
        return value
    logger.info(
        "忽略上游报的不可用 max_output_tokens（模型=%s 值=%s，应落在 %d..%d）",
        model_id,
        value,
        MIN_OUTPUT_TOKENS,
        MAX_OUTPUT_TOKENS,
    )
    return None


#: 上游条目里代表「展示名」的字段，逐字对齐 `upstream._DISPLAY_NAME_KEYS` + `_DISPLAY_FALLBACK_KEYS`。
#: 只有这些字段真的出现在原始条目里，才说明上游对展示名表过态（`name` 与 id 同源的形状由
#: `upstream._extract_display_name` 过滤成 None，这里再叠加「字段是否存在」的判断）。
UPSTREAM_DISPLAY_NAME_FIELDS: tuple[str, ...] = ("display_name", "displayName", "name")


def _upstream_field_present(raw: dict, fields: tuple[str, ...]) -> bool:
    """上游原始条目里是否真有这些字段之一，且值是非空字符串。

    用「字段存在」而不是「解析结果非空」判断：`upstream._extract_description` 在缺字段时会
    编一条 `{owned_by} {display_name}` 兜底文案，拿它当「上游给了描述」会把管理员手填的描述覆盖掉。
    """
    for field in fields:
        value = raw.get(field)
        if isinstance(value, str) and value.strip():
            return True
    return False


def _merge_upstream_entry(row: ProviderModel, item: UpstreamModel, *, description_field: str) -> None:
    """把一条上游条目合并进已有行：只覆盖上游**确实表态**的字段。

    为什么不能无条件覆盖：多数厂商的 `/v1/models` 只返回 `id`/`owned_by`，而展示名、描述、
    思考能力与等级是管理员在后台手填的。每次同步都无条件写一遍，等于把手工配置抹成默认值——
    其中等级被清空最危险：`supported_reasoning_levels` 为空时 `validate_reasoning_effort`
    因为「无法校验」而放行任意等级，用户选了模型不支持的等级就会 400。
    窗口/输出上限本来就只在非 None 时覆盖，同一个理由。
    """
    # 写库前最后一道上限：正常同步的条目已在解析层（`upstream.parse_upstream_models`）被钉住，
    # 这里防的是绕过解析层进来的条目（手工构造、别的调用方）把巨型字段灌进已有行。
    # `raw` 超限整条不合并，与解析层「整条跳过」、超长 `model_id` 跳过的先例一致。
    if raw_exceeds_limit(item.raw):
        logger.warning(
            "跳过 raw 超过字节上限的上游条目合并 (provider_id=%s 模型=%s raw_bytes=%s 上限=%d)",
            getattr(row, "provider_id", None),
            item.model_id,
            raw_serialized_size(item.raw),
            upstream.MAX_MODEL_RAW_BYTES,
        )
        return
    # 展示名：既要有展示名字段，也要真的解析出与 id 不同的名字——Ollama / Gemini 原生的
    # `name` 就是 id 本身（`upstream._extract_display_name` 会把它过滤成 None），
    # 那种形状只说明「上游报了个 id」，不该顶掉管理员手填的名字。
    if _upstream_field_present(item.raw, UPSTREAM_DISPLAY_NAME_FIELDS) and item.display_name is not None:
        row.display_name = item.display_name[:200]
    if _upstream_field_present(item.raw, (description_field, "description")):
        row.description = bounded_description(
            item.description,
            model_id=row.model_id,
            source=f"provider_id={getattr(row, 'provider_id', None)}",
        )
    if item.reasoning is not None:
        row.reasoning = item.reasoning
    if item.supported_reasoning_levels:
        row.supported_reasoning_levels = list(item.supported_reasoning_levels)
    if item.context_window is not None:
        # 钳到可用区间：上游报 1/1024 或 100 亿时按「未知」处理（不改库），见 `_usable_context_window`。
        usable = _usable_context_window(item.context_window, model_id=row.model_id)
        if usable is not None:
            row.context_window = usable
    if item.max_output_tokens is not None:
        usable_output = _usable_max_output_tokens(item.max_output_tokens, model_id=row.model_id)
        if usable_output is not None:
            row.max_output_tokens = usable_output
    # `raw` 只做展示（后台回答「上游到底报了什么」），永远以上游本次返回为准。
    row.raw = dict(item.raw) if item.raw else None


def _retry_backoff_seconds() -> float:
    return random.uniform(0, SYNC_RETRY_BACKOFF_SECONDS)


def _touched_fields(passed: dict[str, object]) -> list[str]:
    """update 用：`_UNSET` 之外的键都算「这次动过」。`None` 也要算——`api_key=None` 表示清空。"""
    return [name for name, value in passed.items() if value is not _UNSET]


def _set_fields(passed: dict[str, object]) -> list[str]:
    """create 用：真正带值写进新行的字段（空值不算，否则日志会说「设了 key」而其实没设）。"""
    return [name for name, value in passed.items() if value is not _UNSET and value not in (None, "", [], {})]


async def _log_provider_write(
    action: str,
    *,
    target: str,
    target_id: uuid.UUID,
    actor: uuid.UUID | None,
    changed: list[str],
) -> None:
    """写操作审计：一次成功的管理端写入打一行 who/what/when。

    只记**字段名**，绝不记值：`changed=api_key` 说明凭据被动过，但日志本身不能出现凭据
    （日志会进文件与采集管道，比数据库更容易被顺手翻看）。`actor=-` 表示不是管理后台发起的
    （环境变量引导、脚本、内部调用）——这类调用也要留痕，否则「凭据被换过」无法界定时间窗。

    文本日志之外同一调用点双写结构化审计行（`admin_audit`，best-effort，见
    `app/services/admin_audit.py`）：本函数是全部 provider/model 写路径的共同审计点，
    在这里落库只用改这一处。无 `actor` 时两列（id/邮箱快照）落 NULL；本路径只带得到
    actor 的 UUID（无邮箱、无客户端 IP），故 `actor_email`/`ip` 为 NULL，不伪造。
    `action` 在表里拼成 `<target>.<action>`（如 `provider.create`、`model.update`、
    `provider.sync`、`provider_models.update`），`changed` 即字段名数组原样落库。

    同一调用点还兼着启用行快照的失效：全部写路径（建/改/删提供商、建/改/删模型、批量启停、
    同步、环境变量引导）都在 `commit` 成功后才调到这里，所以在这里失效一次即可全覆盖，
    不必散落到每个 API handler。失效放在审计落库之前：审计的 `CancelledError` 会上抛，
    但库里的行已经改进去了，缓存必须先丢。注意这只失效**本进程**的缓存；其他进程最迟在
    快照 TTL（默认 5 秒）到期后看到新集合，见 `provider_repo` 的缓存注释。
    """
    invalidate_model_snapshot_cache()
    logger.info(
        "provider_write action=%s target=%s id=%s actor=%s changed=%s",
        action,
        target,
        target_id,
        "-" if actor is None else actor,
        ",".join(changed) if changed else "-",
    )
    await record_admin_audit(
        actor,
        None,
        f"{target}.{action}",
        target,
        target_id,
        changed,
    )


def build_auth_headers(provider: ModelProvider) -> dict[str, str]:
    """组装出站请求头：固定头在前，API Key 按库里的 `auth_style` 放进对应位置。

    纯逻辑在 `model_target.build_auth_headers`（对话链路 `agent_factory` 用同一份），这里只负责
    把 ORM 行拆成参数：两边各写一遍就会出现「同步能过、对话 401」。
    """
    return _build_auth_headers(provider.api_key, provider.auth_style, provider.extra_headers or {})


async def list_providers() -> list[ModelProvider]:
    async with async_session_maker() as session:
        return await provider_repo.list_providers(session)


async def get_provider(provider_id: uuid.UUID) -> ModelProvider | None:
    async with async_session_maker() as session:
        return await provider_repo.load_provider(session, provider_id)


async def create_provider(
    *,
    name: str,
    base_url: str | None = None,
    api_key: str | None = None,
    enabled: bool = True,
    preset_key: str | None = None,
    auth_style: str | None = None,
    extra_headers: dict[str, str] | None = None,
    actor: uuid.UUID | None = None,
) -> ModelProvider:
    """新建提供商；`preset_key` 指向内置预设时地址与鉴权细节可省略，预设值只在创建时抄进库。

    地址当场校验（填错内网/元数据地址要马上看到 400）；并发建同名提供商会撞 slug 唯一约束，
    裸 `IntegrityError` 是 500，这里翻译成可读的重试提示。
    """
    preset = get_preset(preset_key) if preset_key else None
    if preset_key and preset is None:
        raise ProviderFetchError(f"未知的提供商预设：{preset_key}")

    resolved_base_url = (base_url or "").strip().rstrip("/") or (preset.base_url if preset else "")
    if not resolved_base_url:
        raise ProviderFetchError("必须填写 Base URL，或选择一个厂商预设")

    resolved_auth = auth_style or (preset.auth_style if preset else "bearer")
    if resolved_auth not in AUTH_STYLES:
        raise ProviderFetchError(f"未知的认证方式：{resolved_auth}")
    resolved_headers = (
        {str(k): str(v) for k, v in extra_headers.items() if v is not None}
        if extra_headers is not None
        else dict(preset.extra_headers if preset else {})
    )

    await reject_private_target(resolved_base_url)
    async with async_session_maker() as session:
        try:
            # slug 的唯一约束在 insert 的 flush 或 commit 处才抛，两处都要在这个 try 里。
            provider = await provider_repo.insert_provider(
                session,
                name=name.strip(),
                slug=await provider_repo.unique_provider_slug(session, name),
                base_url=resolved_base_url,
                api_key=(api_key or None),
                auth_style=resolved_auth,
                extra_headers=resolved_headers,
                preset_key=preset.key if preset else None,
                enabled=enabled,
            )
            # 首次创建即视为「后台已接管」：之后删光提供商也不回退环境变量。
            await provider_repo.mark_registry_initialized(session)
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            logger.warning("创建提供商撞唯一约束（可能是并发创建同名提供商）: name=%s", name)
            raise ProviderFetchError("提供商名称与另一个正在创建的提供商冲突，请重试") from exc

        loaded = await provider_repo.load_provider(session, provider.id)
        if loaded is None:
            # 理论上不可能（刚提交完）；用 assert 会被 `python -O` 删掉，错误点被推到调用方。
            raise ProviderFetchError("创建提供商后无法重新读取，请重试")

    await _log_provider_write(
        "create",
        target="provider",
        target_id=loaded.id,
        actor=actor,
        changed=_set_fields(
            {
                "name": name,
                "base_url": resolved_base_url,
                "auth_style": resolved_auth,
                "api_key": api_key,
                "extra_headers": resolved_headers,
            }
        ),
    )

    await _warn_plaintext_key_over_public_http(
        loaded.base_url,
        provider_name=loaded.name,
        has_api_key=bool(loaded.api_key),
    )
    return loaded


async def update_provider(
    provider_id: uuid.UUID,
    *,
    name: object = _UNSET,
    base_url: object = _UNSET,
    api_key: object = _UNSET,
    auth_style: object = _UNSET,
    extra_headers: dict[str, str] | None | _UnsetType = _UNSET,
    enabled: object = _UNSET,
    actor: uuid.UUID | None = None,
) -> ModelProvider | None:
    """更新提供商；`api_key` 传 `None` 表示清空，不传则保持不变。

    换地址等于换凭据：新地址的主人能在下次「测试连接」收到库里那份明文 key，所以有 key 时改地址必须重填。
    自定义请求头同样可能载荷凭据（`auth_style="none"` 时 `extra_headers` 里的 `Authorization` 会原样发出），
    所以已有非空 `extra_headers` 时改地址也必须在同一次更新里显式表态：重新提供，或显式传 `{}` 清空。
    两类凭据逐项表态：只处理一类、把另一类原样带到新地址，同样拒绝。
    只改名字/启用状态可以不填（前端每次保存都原样回传 base_url），所以比的是地址是否变化；本无任何凭据时不拦。
    """
    async with async_session_maker() as session:
        provider = await provider_repo.load_provider(session, provider_id)
        if provider is None:
            return None

        # 守卫看的是「改之前已有的凭据」：下面的 `extra_headers` 先写入再判，就会把本次请求刚
        # 显式提交的空值/新值误读成「本来没有凭据」，所以在任何写入前先快照既有凭据的存在性。
        had_api_key = bool(provider.api_key)
        had_extra_headers = bool(provider.extra_headers)

        if name is not _UNSET:
            provider.name = str(name).strip()
        if auth_style is not _UNSET:
            resolved_auth = str(auth_style)
            if resolved_auth not in AUTH_STYLES:
                raise ProviderFetchError(f"未知的认证方式：{resolved_auth}")
            provider.auth_style = resolved_auth
        if extra_headers is not _UNSET:
            # 空 dict = 清空：固定头属于凭据配置，填错了要能撤掉。`None` 在路由层已被当作「不修改」丢掉。
            assert extra_headers is None or isinstance(extra_headers, dict)
            provider.extra_headers = {str(k): str(v) for k, v in (extra_headers or {}).items()}
        if base_url is not _UNSET:
            # 只校验变化过的新地址：不动地址的保存不该因旧行违规而失败（那样由 `_build_target` 出站时拦）。
            next_base_url = str(base_url).strip().rstrip("/")
            if next_base_url != provider.base_url:
                if had_api_key and api_key is _UNSET:
                    raise ApiKeyRequiredError("更换 Base URL 时必须重新填写 API Key")
                if had_extra_headers and extra_headers is _UNSET:
                    raise ApiKeyRequiredError("更换 Base URL 时必须重新提供自定义请求头（不保留请显式传 {} 清空）")
                await reject_private_target(next_base_url)
                provider.base_url = next_base_url
        if api_key is not _UNSET:
            # `str(None)` 会写出字符串 "None" 并被当成真实 key 发给上游。
            provider.api_key = (str(api_key).strip() or None) if api_key else None
        if enabled is not _UNSET:
            provider.enabled = bool(enabled)

        # 任何后台写操作都算「后台已接管」：只靠 create/seed 写标记的话，标记上线前
        # 就配置过的旧库在删光提供商后重启会被环境变量重新引导出一条「默认网关」。
        await provider_repo.mark_registry_initialized(session)
        await session.commit()
        await _log_provider_write(
            "update",
            target="provider",
            target_id=provider_id,
            actor=actor,
            changed=_touched_fields(
                {
                    "name": name,
                    "base_url": base_url,
                    "api_key": api_key,
                    "auth_style": auth_style,
                    "extra_headers": extra_headers,
                    "enabled": enabled,
                }
            ),
        )
        loaded = await provider_repo.load_provider(session, provider_id)

    if loaded is not None and base_url is not _UNSET:
        await _warn_plaintext_key_over_public_http(
            loaded.base_url,
            provider_name=loaded.name,
            has_api_key=bool(loaded.api_key),
        )
    return loaded


async def delete_provider(provider_id: uuid.UUID, *, actor: uuid.UUID | None = None) -> bool:
    """删除提供商及其全部模型。

    同样写 registry 标记：删光是管理员的明确意图，不代表回到出厂状态；否则旧库删完重启会被
    `seed_default_provider` 用 `LITELLM_API_BASE` 重建一条。只想停用请用 `enabled=False`。
    """
    async with async_session_maker() as session:
        if not await provider_repo.delete_provider(session, provider_id):
            return False
        await provider_repo.mark_registry_initialized(session)
        await session.commit()
    await _log_provider_write("delete", target="provider", target_id=provider_id, actor=actor, changed=[])
    return True


async def list_provider_models(provider_id: uuid.UUID) -> list[ProviderModel]:
    async with async_session_maker() as session:
        return await provider_repo.list_provider_models(session, provider_id)


async def create_provider_model(
    provider_id: uuid.UUID,
    *,
    model_id: str,
    display_name: str | None = None,
    description: str | None = None,
    reasoning: bool | None = None,
    supported_reasoning_levels: list[str] | None = None,
    context_window: int | None = None,
    max_output_tokens: int | None = None,
    enabled: bool = True,
    is_default: bool = False,
    min_role: str = ROLE_USER,
    supports_vision: bool | None = None,
    actor: uuid.UUID | None = None,
) -> ProviderModel:
    """手动添加一个模型（同步上游之外的补充途径）。

    并发添加同一 `model_id` 会撞 `uq_provider_model`，翻译成 `DuplicateModelError`（路由层已映射 409）。
    `min_role` 默认全员可用、`supports_vision` 默认未知不拦截，与存量行语义一致（见 `_validate_min_role`）。
    """
    cleaned = model_id.strip()
    async with async_session_maker() as session:
        if not await provider_repo.provider_exists(session, provider_id):
            raise ProviderNotFoundError(str(provider_id))
        duplicate = await provider_repo.find_duplicate_model_id(session, provider_id, cleaned)
        if duplicate is not None:
            raise DuplicateModelError(cleaned)
        validated_min_role = _validate_min_role(min_role)
        if is_default and not enabled:
            raise InvalidModelStateError("停用的模型不能设为默认模型")
        if is_default:
            await provider_repo.clear_default_model(session)

        model = await provider_repo.insert_model(
            session,
            provider_id=provider_id,
            model_id=cleaned,
            display_name=(display_name or "").strip() or _default_display_name(cleaned),
            description=description,
            reasoning=reasoning,
            supported_reasoning_levels=supported_reasoning_levels,
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            enabled=enabled,
            is_default=is_default,
            min_role=validated_min_role,
            supports_vision=None if supports_vision is None else bool(supports_vision),
        )
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            logger.warning("添加模型撞唯一约束（可能是并发添加同一模型）: provider=%s model=%s", provider_id, cleaned)
            raise DuplicateModelError(cleaned) from exc
        await _log_provider_write(
            "create",
            target="model",
            target_id=model.id,
            actor=actor,
            changed=_set_fields(
                {
                    "model_id": cleaned,
                    "display_name": display_name,
                    "description": description,
                    "reasoning": reasoning,
                    "supported_reasoning_levels": supported_reasoning_levels,
                    "context_window": context_window,
                    "max_output_tokens": max_output_tokens,
                    "enabled": enabled,
                    "is_default": is_default,
                    # 默认全员可用不算「设了门槛」，只在收紧时才记进审计字段名。
                    "min_role": validated_min_role if validated_min_role != ROLE_USER else None,
                    "supports_vision": supports_vision,
                }
            ),
        )
        return model


async def update_provider_model(
    model_uuid: uuid.UUID,
    *,
    display_name: object = _UNSET,
    description: object = _UNSET,
    reasoning: object = _UNSET,
    supported_reasoning_levels: object = _UNSET,
    context_window: object = _UNSET,
    max_output_tokens: object = _UNSET,
    enabled: object = _UNSET,
    is_default: object = _UNSET,
    min_role: object = _UNSET,
    supports_vision: object = _UNSET,
    actor: uuid.UUID | None = None,
) -> ProviderModel | None:
    """更新模型字段；切换默认时全局只保留一个默认模型。

    `min_role`、`enabled`、`is_default` 不接受 `None`（列为 NOT NULL，路由层已把显式 null 当
    「不修改」丢掉）；
    `supports_vision` 传 `None` 表示清回「未知」，与 `reasoning=None` 清回未声明同义。
    """
    async with async_session_maker() as session:
        model = await provider_repo.get_model(session, model_uuid)
        if model is None:
            return None

        if display_name is not _UNSET:
            model.display_name = str(display_name).strip() or _default_display_name(model.model_id)
        if description is not _UNSET:
            model.description = str(description) if description else None
        if reasoning is not _UNSET:
            model.reasoning = bool(reasoning) if reasoning is not None else None
        if supported_reasoning_levels is not _UNSET:
            assert isinstance(supported_reasoning_levels, (list, tuple)) or supported_reasoning_levels is None
            model.supported_reasoning_levels = list(supported_reasoning_levels or [])
        if context_window is not _UNSET:
            assert isinstance(context_window, (int, str, float, bytes, bool)) or context_window is None
            model.context_window = int(context_window) if context_window is not None else None
        if max_output_tokens is not _UNSET:
            assert isinstance(max_output_tokens, (int, str, float, bytes, bool)) or max_output_tokens is None
            model.max_output_tokens = int(max_output_tokens) if max_output_tokens is not None else None
        if enabled is not _UNSET:
            model.enabled = bool(enabled)
        if min_role is not _UNSET:
            model.min_role = _validate_min_role(min_role)
        if supports_vision is not _UNSET:
            model.supports_vision = bool(supports_vision) if supports_vision is not None else None

        if is_default is not _UNSET:
            if is_default:
                if not model.enabled:
                    raise InvalidModelStateError("停用的模型不能设为默认模型")
                await provider_repo.clear_default_model(session, keep_id=model.id)
                model.is_default = True
            else:
                model.is_default = False

        if not model.enabled:
            model.is_default = False

        await session.commit()
        await _log_provider_write(
            "update",
            target="model",
            target_id=model_uuid,
            actor=actor,
            changed=_touched_fields(
                {
                    "display_name": display_name,
                    "description": description,
                    "reasoning": reasoning,
                    "supported_reasoning_levels": supported_reasoning_levels,
                    "context_window": context_window,
                    "max_output_tokens": max_output_tokens,
                    "enabled": enabled,
                    "is_default": is_default,
                    "min_role": min_role,
                    "supports_vision": supports_vision,
                }
            ),
        )
        return model


async def set_provider_models_enabled(
    provider_id: uuid.UUID,
    *,
    enabled: bool,
    actor: uuid.UUID | None = None,
) -> int:
    """把一个提供商下的模型全部启用或停用，返回受影响行数。

    存在理由是「新模型默认不启用」的另一半：目录化提供商一次同步几百个，逐个点开关不现实，
    但开放整个目录应当是**一次显式动作**。停用会连带清掉默认标记（见 `provider_repo`）。
    """
    async with async_session_maker() as session:
        updated = await provider_repo.set_models_enabled(session, provider_id, enabled=enabled)
        await session.commit()
        await _log_provider_write(
            "update",
            target="provider_models",
            target_id=provider_id,
            actor=actor,
            # 只记字段名：审计行的契约是「值绝不进日志」（见 `_log_provider_write`）。
            changed=["enabled"],
        )
        logger.info("批量更新模型启用状态 (provider=%s, enabled=%s, rows=%d)", provider_id, enabled, updated)
        return updated


async def delete_provider_model(model_uuid: uuid.UUID, *, actor: uuid.UUID | None = None) -> bool:
    async with async_session_maker() as session:
        if not await provider_repo.delete_model(session, model_uuid):
            return False
        await session.commit()
    await _log_provider_write("delete", target="model", target_id=model_uuid, actor=actor, changed=[])
    return True


async def _fetch_models_page(
    provider: ModelProvider,
    client,  # noqa: ANN001 - httpx.AsyncClient；注入替身才能离线用例
    models_url: str,
    headers: dict[str, str],
    params: dict[str, str] | None,
) -> object:
    """请求一页模型列表并返回已解析的 JSON；5xx 与网络/超时错误在这里重试一次。

    只读接口可安全重试：上游抖动一次就让管理员手动重点「测试连接」是纯噪音，而这类 502
    在运维视角与「配置错了」不可区分。重试次数固定为 1 且带抖动，持续故障要尽早暴露，
    不能变成在 deadline 前不停重打上游。
    """
    attempts_left = SYNC_RETRY_ATTEMPTS
    source = f"provider={provider.name} provider_id={provider.id} url={models_url}"
    while True:
        try:
            # 流式限长读取（`upstream.get_bounded_json`）：被攻陷/第三方上游回超大 JSON 时在
            # 上限处中止，不先整包读进内存；非 200 不读响应体，状态码语义与原来一致。
            status_code, payload = await get_bounded_json(
                client,
                models_url,
                headers=headers,
                params=params,
                timeout=PROVIDER_SYNC_TIMEOUT_SECONDS,
                source=source,
            )
        except UpstreamResponseTooLargeError as exc:
            # 响应过大不是抖动：重试只会再灌一遍同样大的正文，直接向管理员说明原因。
            raise ProviderFetchError(
                f"提供商模型列表响应过大（超过 {upstream.MAX_UPSTREAM_RESPONSE_BYTES} 字节上限），"
                "已中止同步，请检查上游地址"
            ) from exc
        except ValueError as exc:
            # 限长 helper 抛出的 `ValueError` 只来自 JSON 解析（超限子类已在上面先捕获）。
            raise ProviderFetchError("提供商返回的不是 JSON") from exc
        except Exception as exc:  # noqa: BLE001 - 任何网络/超时/URL 错误都归为「连不上」
            if attempts_left:
                attempts_left -= 1
                logger.warning("拉取提供商模型列表失败，重试一次 (provider=%s): %s", provider.name, exc)
                await asyncio.sleep(_retry_backoff_seconds())
                continue
            logger.warning("拉取提供商模型列表失败 (provider=%s): %s", provider.name, exc, exc_info=True)
            raise ProviderFetchError(f"无法连接提供商（{type(exc).__name__}）") from exc
        if status_code >= 500 and attempts_left:
            attempts_left -= 1
            logger.warning("提供商返回 HTTP %d，重试一次 (provider=%s)", status_code, provider.name)
            await asyncio.sleep(_retry_backoff_seconds())
            continue
        break

    if status_code in (401, 403):
        raise ProviderFetchError("认证失败，请检查 API Key")
    if status_code == 404:
        raise ProviderFetchError("模型列表地址不存在，请检查 Base URL 是否需要包含 /v1")
    if status_code != 200:
        raise ProviderFetchError(f"提供商返回 HTTP {status_code}")
    return payload


async def _collect_upstream_entries(
    provider: ModelProvider,
    models_url: str,
    headers: dict[str, str],
) -> list[UpstreamModel]:
    """逐页拉取并解析，直到上游说没有下一页或撞上页数上限。

    游标必须带参数名：Anthropic 形状用 `after_id=`，`links.next` 的 offset 形状用 `offset=`。
    统一拼 `after_id=` 会让 offset 上游忽略这个参数、每轮又返回第一页——那就是「静默重复拉第一页」，
    而且因为没有真实游标，永远不会撞上 `SYNC_MAX_PAGES` 的告警。

    停滞检测：上游无视分页参数恒返回同一页时，每轮签名与上一轮相同即停拉并留一行告警，
    不再靠页数上限兜底（那会把同一页重复计入 20 次）。签名取两个信号的「或」：本轮产出的
    下一页参数（`after_id`，或经 `links.next` 提取的 `offset`——本仓 `links.next` 只经
    `next_page_offset` 取 offset 参数，没有逐字跟随 next URL 的路径，该信号同时覆盖该形状）
    与上一轮相同，说明下一轮请求将与本轮完全重复；本页条目 id 序列与上一页完全相同，
    则兜住「本地 offset 逐轮递增、上游却无视它返回同一页」——那种形状下链接里的 offset
    照样前进，单看参数签名永远扫不出来。
    """
    client = get_http_client()
    entries: list[UpstreamModel] = []
    seen_ids: set[str] = set()
    params: dict[str, str] | None = None
    prev_page_ids: tuple[str, ...] | None = None
    prev_next_params_sig: tuple[tuple[str, str], ...] | None = None
    for page in range(SYNC_MAX_PAGES):
        payload = await _fetch_models_page(provider, client, models_url, headers, params)

        if isinstance(payload, list):
            remote_entries: list[object] = payload
        elif isinstance(payload, dict) and isinstance(payload.get("data"), list):
            remote_entries = payload["data"]
        elif isinstance(payload, dict) and isinstance(payload.get("models"), list):
            remote_entries = payload["models"]
        else:
            raise ProviderFetchError("提供商响应格式不是 OpenAI /v1/models 结构")

        if not remote_entries and page == 0:
            return []

        parsed_page = parse_upstream_models(
            payload,
            settings.model_description_field,
            source=f"provider={provider.name} provider_id={provider.id} url={models_url}",
        )

        # 本轮签名（见函数 docstring）：下一页参数 + 本页条目 id 序列，各与上一轮比，
        # 任一相同即停滞。签名在本轮条目入册之前算，但停滞时仍先入册本轮（重复页去重后是
        # 空操作；参数停滞但数据有新条目时不丢已拉到的页），只停「再拉下一轮」。
        page_ids = tuple(entry.model_id for entry in parsed_page)
        cursor = next_page_cursor(payload)
        if cursor is not None:
            next_params: dict[str, str] | None = {"after_id": cursor}
        else:
            offset = next_page_offset(payload)
            next_params = {"offset": offset} if offset is not None else None
        next_params_sig = tuple(sorted(next_params.items())) if next_params else None
        stalled_reason: str | None = None
        if prev_next_params_sig is not None and next_params_sig == prev_next_params_sig:
            stalled_reason = "下一页参数与上一轮相同"
        elif prev_page_ids is not None and page_ids == prev_page_ids:
            stalled_reason = "本页条目序列与上一页相同"

        # 按 model_id 去重（保留先出现者，与下游按 model_id 合并的语义一致）：重复条目不进
        # `entries`，fetched 计数以去重后为准，也不占下面的条目上限名额。
        fresh_page: list[UpstreamModel] = []
        for entry in parsed_page:
            if entry.model_id in seen_ids:
                continue
            seen_ids.add(entry.model_id)
            fresh_page.append(entry)

        # 累计条目上限：单页已在解析层截断过，跨页累计还要在这里钉住（20 页 × 单页上限会
        # 攒出远超上限的清单）。策略是保留已收集的、不整批作废：截在上限处、记一行告警、停拉后续页。
        # 按去重后的 `fresh_page` 计数：重复页/重叠条目不耗上限名额。
        remaining = upstream.MAX_UPSTREAM_MODEL_ENTRIES - len(entries)
        if len(fresh_page) > remaining:
            logger.warning(
                "提供商模型条目累计超过数量上限，已截断 (provider=%s provider_id=%s url=%s 已收集=%d 上限=%d)",
                provider.name,
                provider.id,
                models_url,
                len(entries) + max(remaining, 0),
                upstream.MAX_UPSTREAM_MODEL_ENTRIES,
            )
            entries.extend(fresh_page[: max(remaining, 0)])
            break
        entries.extend(fresh_page)

        if stalled_reason is not None:
            logger.warning(
                "提供商模型列表分页停滞，已停止收集 (%s provider=%s provider_id=%s url=%s 已收集=%d)",
                stalled_reason,
                provider.name,
                provider.id,
                models_url,
                len(entries),
            )
            break
        if next_params is None:
            break
        prev_page_ids = page_ids
        prev_next_params_sig = next_params_sig
        params = next_params
    else:
        logger.warning("提供商 %s 的模型列表分页超过 %d 页，结果已截断", provider.name, SYNC_MAX_PAGES)
    return entries


async def _fetch_remote_models(provider: ModelProvider) -> list[UpstreamModel]:
    """向单个提供商请求模型列表并解析，失败抛 `ProviderFetchError`。

    信封别名由 `upstream.parse_upstream_models` 兼容，分页认两种显式形状（见 `_collect_upstream_entries`）。
    错误文案只给管理员看、不含上游响应体（可能含内部信息），只保留状态码与异常类型。
    整个拉取（含翻页与重试）受 `PROVIDER_SYNC_TOTAL_TIMEOUT_SECONDS` 约束：只卡单页超时时，
    一次卡住的上游能让管理请求挂满 20 页 × 15s。
    """
    # 先检查目标地址，再组装认证头——这些请求带着明文 API Key
    await reject_private_target(provider.base_url)

    headers = build_auth_headers(provider)
    models_url = build_models_url(provider.base_url)
    try:
        entries = await asyncio.wait_for(
            _collect_upstream_entries(provider, models_url, headers),
            timeout=PROVIDER_SYNC_TOTAL_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError as exc:
        logger.warning(
            "拉取提供商模型列表超过总时长上限 (provider=%s, deadline=%.0fs)",
            provider.name,
            PROVIDER_SYNC_TOTAL_TIMEOUT_SECONDS,
        )
        raise ProviderFetchError("同步超时，请稍后重试") from exc

    # 列宽上限（`upstream.MAX_MODEL_ID_CHARS`）：Postgres 会直接报错，超长 id 也放不进
    # ChatRequest 的 300 字符上限。跳过并留日志，不静默截断。
    too_long = [entry.model_id for entry in entries if len(entry.model_id) > upstream.MAX_MODEL_ID_CHARS]
    if too_long:
        logger.warning(
            "跳过上游返回的超长模型 id (provider=%s provider_id=%s): %s", provider.name, provider.id, too_long[:5]
        )
    return [entry for entry in entries if len(entry.model_id) <= upstream.MAX_MODEL_ID_CHARS]


async def test_provider_connection(provider_id: uuid.UUID) -> int:
    """测试提供商可达性，返回上游声明的模型数量。"""
    provider = await get_provider(provider_id)
    if provider is None:
        raise ProviderNotFoundError(str(provider_id))
    return len(await _fetch_remote_models(provider))


async def sync_provider_models(
    provider_id: uuid.UUID,
    *,
    enable_new: bool = False,
    actor: uuid.UUID | None = None,
) -> tuple[int, int, int]:
    """把上游模型列表同步进库，返回 `(上游数量, 新增, 更新)`。

    已存在模型的 `enabled` / `is_default` 保持不变；上游不再返回的模型不删除，那可能只是一时不完整。
    已存在模型的展示名/描述/思考能力/等级只在**上游本次确实给了**时才覆盖，否则保留管理员手填值
    （理由见 `_merge_upstream_entry`）。
    上游重复 id 与并发同步都会撞 `uq_provider_model`：循环里跳过重复，提交处把冲突翻译成可重试提示。

    **新模型默认不启用**（`enable_new=False`）。同步是「把上游目录抄下来」，不是「对所有用户开放」：
    OpenRouter 这类目录化提供商一次就是几百个模型，含按 token 计价的高价项，而启用（新行
    `min_role` 默认全员可用的 `user`）即意味着每个登录用户都能用服务端 key 调它。开放整个目录
    必须是一次独立的决定（「全部启用」或逐个打开），
    不能是同步的副作用。
    """
    provider = await get_provider(provider_id)
    if provider is None:
        raise ProviderNotFoundError(str(provider_id))

    remote = await _fetch_remote_models(provider)

    async with async_session_maker() as session:
        existing_rows = await provider_repo.list_provider_models(session, provider_id)
        existing = {row.model_id: row for row in existing_rows}
        #: 本轮已处理的 id：上游重复返回同一 id 时跳过，既不能重复 add 也不该算作更新。
        seen: set[str] = set()
        created = 0
        updated = 0
        duplicated = 0

        for item in remote:
            if item.model_id in seen:
                duplicated += 1
                continue
            seen.add(item.model_id)

            # 写入前最后一道上限（解析层已挡过正常路径）：`raw` 超限整条跳过，
            # 与合并路径、解析层一致；不计数为新增/更新。
            if raw_exceeds_limit(item.raw):
                logger.warning(
                    "跳过 raw 超过字节上限的模型（provider=%s provider_id=%s 模型=%s raw_bytes=%s 上限=%d）",
                    provider.name,
                    provider_id,
                    item.model_id,
                    raw_serialized_size(item.raw),
                    upstream.MAX_MODEL_RAW_BYTES,
                )
                continue

            row = existing.get(item.model_id)
            if row is None:
                await provider_repo.insert_model(
                    session,
                    provider_id=provider_id,
                    model_id=item.model_id,
                    display_name=(item.display_name or _default_display_name(item.model_id))[:200],
                    description=bounded_description(
                        item.description, model_id=item.model_id, source=f"provider_id={provider_id}"
                    ),
                    reasoning=item.reasoning,
                    supported_reasoning_levels=item.supported_reasoning_levels,
                    # 钳到可用区间：上游报的 1/1024（预算上限会被算成 0）或 100 亿（PG INTEGER 溢出，
                    # asyncpg 抛 DataError → 同步 500）都按「未知」落成 NULL，见 `_usable_context_window`。
                    context_window=_usable_context_window(item.context_window, model_id=item.model_id),
                    max_output_tokens=_usable_max_output_tokens(item.max_output_tokens, model_id=item.model_id),
                    raw=dict(item.raw) if item.raw else None,
                    enabled=enable_new,
                )
                created += 1
                continue

            # 只覆盖上游确实表态的字段：上游省略 = 管理员手填的值继续生效（见 `_merge_upstream_entry`）。
            _merge_upstream_entry(row, item, description_field=settings.model_description_field)
            updated += 1

        if duplicated:
            logger.warning("上游模型列表里有 %d 个重复 id，已跳过（provider=%s）", duplicated, provider.name)

        try:
            await session.commit()
        except IntegrityError as exc:
            # 并发同步抢插同一 (provider_id, model_id)：把约束冲突翻译成可重试提示。
            await session.rollback()
            logger.warning("同步提供商模型撞唯一约束（可能是并发同步）: provider=%s", provider.name)
            raise ProviderFetchError("同步与另一次同步冲突，请稍后重试") from exc

    logger.info(
        "同步提供商模型 (provider=%s): 上游=%d 新增=%d 更新=%d",
        provider.name,
        len(remote),
        created,
        updated,
    )
    # 同步拿不到操作者身份就只能回答「模型清单被改过」，回答不了「谁改的」；计数在上面那条日志里。
    await _log_provider_write(
        "sync",
        target="provider",
        target_id=provider_id,
        actor=actor,
        changed=["model_list"],
    )
    return len(remote), created, updated


def validate_bootstrap_base_url(raw: str | None) -> tuple[str | None, str]:
    """校验 `LITELLM_API_BASE` 能否用来引导提供商，返回 `(地址, 不可用原因)`。

    刻意不联网：出站守卫（`outbound_guard.reject_private_target`）发请求时会按当时解析结果再拦一次。
    必须先于写库：写入后库即权威、环境变量路径停用，一行笔误就把新实例变成零可用模型。
    """
    # 先校验原值再归一化：`http://` 去掉尾斜杠会变成 `http:`，报错里就看不出问题。
    original = (raw or "").strip()
    if not original:
        return None, "LITELLM_API_BASE 为空"

    try:
        parsed = urlsplit(original)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        # 畸形 IPv6 或端口越界（如 `:abc`、`:99999`）会让 urlsplit / `.port` 抛 ValueError。
        # 这个函数的契约是「返回 (地址, 原因)」，不能把异常漏给启动引导。
        return None, f"LITELLM_API_BASE 格式不合法（{exc}）"
    if parsed.scheme.lower() not in _BOOTSTRAP_ALLOWED_SCHEMES:
        return None, f"LITELLM_API_BASE 必须以 http:// 或 https:// 开头（收到 {original!r}）"
    if not hostname:
        return None, f"LITELLM_API_BASE 缺少主机名（收到 {original!r}）"
    if port is not None and not 1 <= port <= 65535:
        return None, f"LITELLM_API_BASE 端口不合法（收到 {original!r}）"

    base_url = original.rstrip("/")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return base_url, ""
    if _is_metadata_range(address):
        return None, f"LITELLM_API_BASE 指向链路本地/未指定地址（{address}），不能作为模型网关"
    return base_url, ""


async def seed_default_provider() -> bool:
    """首次启动时把环境变量里的网关引导成一条提供商记录，返回是否真的写入。

    只写库、不访问上游：启动不应因网关不可达而变慢或失败，模型列表等管理员点「同步模型」。
    """
    if not settings.bootstrap_provider_from_env:
        return False

    base_url, reason = validate_bootstrap_base_url(settings.litellm_api_base)
    if base_url is None:
        logger.warning(
            "跳过从环境变量引导模型提供商：%s。目前仍按环境变量网关工作，"
            "修正 LITELLM_API_BASE 后重启，或直接到管理后台添加提供商。",
            reason,
        )
        return False

    async with async_session_maker() as session:
        if await provider_repo.registry_configured(session):
            return False

        provider = await provider_repo.insert_provider(
            session,
            name=DEFAULT_PROVIDER_NAME,
            slug=await provider_repo.unique_provider_slug(session, DEFAULT_PROVIDER_NAME),
            base_url=base_url,
            api_key=settings.litellm_api_key,
            auth_style="bearer",
            extra_headers={},
            preset_key=None,
            enabled=True,
        )

        model_id = (settings.model_name or "").strip() or "openai/gpt-4o"
        await provider_repo.insert_model(
            session,
            provider_id=provider.id,
            model_id=model_id,
            display_name=_default_display_name(model_id),
            description=f"{DEFAULT_PROVIDER_NAME} {_default_display_name(model_id)}",
            is_default=True,
        )
        await provider_repo.mark_registry_initialized(session)
        await session.commit()
        seeded_provider_id = provider.id

    logger.info("已从环境变量引导默认模型提供商: base_url=%s model=%s", base_url, model_id)
    # 环境变量引导没有操作者：审计行 actor 两列落 NULL 照样留痕（见 `_log_provider_write`），
    # 否则库里第一条提供商（可能带环境变量里的凭据）的来历只在启动日志里看得到。
    await _log_provider_write(
        "create",
        target="provider",
        target_id=seeded_provider_id,
        actor=None,
        changed=_set_fields(
            {
                "name": DEFAULT_PROVIDER_NAME,
                "base_url": base_url,
                "api_key": settings.litellm_api_key,
            }
        ),
    )
    return True
