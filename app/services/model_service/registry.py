"""模型解析与对外清单：一轮对话的模型目标、可用模型列表、默认模型与窗口上限。

有任一提供商行或 registry 标记后数据库即唯一权威。启用行集合在进程内短 TTL 缓存
（默认 5 秒，`MODEL_SNAPSHOT_CACHE_SECONDS`，0 = 关；实现与多进程窗口见 `provider_repo`）：
管理写成功后写入进程立即失效，其他进程最迟在 TTL 到期后看到新集合。缓存的只是行字段
快照；解析出的目标（`ModelTarget`）仍每次重组装、出站地址仍每次重新校验，
DNS rebinding 的窗口不会被这一层拉长。零启用行不进缓存，歧义仍逐次查 `registry_configured`。
写库与上游同步在 `provider_sync`，行级查询与快照缓存（及失效入口）在 `provider_repo`，
这里只负责在快照上做角色过滤与解析。
"""

import logging
from dataclasses import dataclass, replace

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import ModelProvider, ProviderModel, async_session_maker
from app.roles import ROLE_USER, Role
from app.schemas.chat import ModelItem, ModelListResponse
from app.services.fallback_config import configured_fallback_name, warn_fallback_unavailable
from app.services.model_service import gateway, outbound_guard
from app.services.model_service.provider_repo import (
    EnabledModelRow,
    ModelProviderSnapshot,
    ProviderModelSnapshot,
    enabled_model_rows,
    invalidate_model_snapshot_cache,  # noqa: F401 - 失效入口在此转出（定义在 provider_repo）
    registry_configured,
)
from app.services.model_target import ModelTarget

logger = logging.getLogger(__name__)


def make_model_key(provider_slug_value: str, model_id: str) -> str:
    """对外路由键：`{provider.slug}/{model_id}`。"""
    return f"{provider_slug_value}/{model_id}"


def _effective_role(role: str | Role | None = ROLE_USER, user_role: str | Role | None = None) -> Role:
    """把调用方传的角色（字符串或枚举）归一成等级；`user_role` 只是 `role` 的别名，传了优先。

    默认值就是最小权限 `user`：没有用户上下文的内部调用（标题生成之外的脚本、评测装配）
    不传参时看不到任何受限模型，而不是因为「不知道是谁」就放行到最高档。
    无法识别的字符串由 `Role.parse` 降级为 `user`，与 `user.role` 的开放存储口径一致。
    """
    chosen = user_role if user_role is not None else role
    if isinstance(chosen, Role):
        return chosen
    return Role.parse(chosen if isinstance(chosen, str) else None)


def _visible_model_rows(
    rows: list[EnabledModelRow],
    role: str | Role | None = ROLE_USER,
    user_role: str | Role | None = None,
) -> list[EnabledModelRow]:
    """从已启用行里挑出当前角色有权使用的：`Role.parse(model.min_role) <= 当前等级`。

    过滤放在调用侧而不是 `enabled_model_rows` 的行级查询里：解析对话模型时还要靠全量行
    区分「模型存在但无权」（`forbidden`）与「不存在/已停用」，行级先滤掉就只剩后者一种说法。
    行对象上没有 `min_role`（测试替身、滚动升级读到旧行）时按默认 `user` 处理，即存量语义。
    """
    level = _effective_role(role, user_role)
    return [
        (model, provider)
        for model, provider in rows
        if Role.parse(getattr(model, "min_role", None) or ROLE_USER) <= level
    ]


async def _build_target(
    model: ProviderModel | ProviderModelSnapshot,
    provider: ModelProvider | ModelProviderSnapshot,
) -> ModelTarget:
    """组装一次调用目标并在出站前校验地址；这里是唯一构造带 `base_url` 的 ModelTarget 处。

    地址非法抛 `ProviderFetchError`：返回 None 会变成「模型已停用」的误导提示。
    不缓存解析结果，否则 DNS rebinding 的窗口会从单次请求拉到整个进程生命周期——行快照缓存
    缓的只是字段值，这里每次解析仍重新校验出站地址，窗口不因此变长。
    """
    await outbound_guard.reject_private_target(provider.base_url)
    return ModelTarget(
        key=make_model_key(provider.slug, model.model_id),
        upstream_model=model.model_id,
        provider_name=provider.name,
        base_url=provider.base_url,
        api_key=provider.api_key,
        context_window=model.context_window,
        max_output_tokens=model.max_output_tokens,
        reasoning=model.reasoning,
        # 鉴权细节必须跟着目标走：不拷进 ModelTarget，对话链路就只会发 `Authorization: Bearer`，
        # Azure/Anthropic/Gemini 配好也是 401。
        auth_style=provider.auth_style or "bearer",
        # 元组而不是 dict：`ModelTarget` 进 `lru_cache` 的键，必须可哈希；str() 兜住历史行里
        # 手改过的非字符串值（JSONB 里的 list 不可哈希，会让装配直接 TypeError）。
        extra_headers=tuple(sorted((str(key), str(value)) for key, value in (provider.extra_headers or {}).items())),
    )


def _configured_fallback_name(primary_name: str) -> str | None:
    """备用模型名（口径见 `app/services/fallback_config.py`）；这里只管配没配。

    配了却因未启用用不上时，调用方必须 `warn_fallback_unavailable`，否则运维以为自己有兜底。
    """
    return configured_fallback_name(primary_name)


def _fallback_name_for(target: ModelTarget) -> str | None:
    """数据库模式下这个目标的备用模型名；与主模型同名（路由键或上游 id）都视为不启用。

    `FALLBACK_MODEL_NAME` 的配置口径是 LiteLLM 路由格式（`{provider.slug}/{model_id}`），
    而 `target.upstream_model` 只是裸 `model_id`：只拿裸 id 判同名会漏掉「配了主模型自己的
    路由键」，那样下面会选到主模型自身并把同一模型包进 FallbackModel。
    """
    configured = _configured_fallback_name(target.upstream_model)
    if configured is None or configured == target.key:
        return None
    return configured


def _matches_fallback_model(
    candidate_model: ProviderModel | ProviderModelSnapshot,
    candidate_provider: ModelProvider | ModelProviderSnapshot,
    fallback_name: str,
) -> bool:
    """候选行是否就是 `FALLBACK_MODEL_NAME` 指向的模型。

    以路由键 `slug/model_id` 为准（模型清单与文档展示的都是它），同时接受裸 `model_id`：
    历史部署/测试里有只写 `model_id` 的配置，同一提供商内两者指向同一个模型，没有歧义。
    """
    return fallback_name in (
        candidate_model.model_id,
        make_model_key(candidate_provider.slug, candidate_model.model_id),
    )


@dataclass(frozen=True, slots=True)
class ChatModelSnapshot:
    """一轮对话的模型解析结果：路由键、调用目标、窗口/输出上限、白名单。

    `context_window` 与 `fallback_*` 分开存：备用模型接手时用量事件必须报真正回答的模型窗口。
    `key` 为空串 = 库已接管但无启用模型，调用方必须拒绝；`reasoning_levels` 为空 = 无法校验，不用于拒绝。
    `forbidden` 只在「显式请求的模型已启用、只是当前角色等级不够」时为真，与未知/停用
    （`target=None` 且 `forbidden=False`）分开，调用方据此给「无权使用」的明确文案，
    而不是把权限问题误报成「模型已停用」。
    """

    key: str
    target: ModelTarget | None
    context_window: int | None
    max_output_tokens: int | None
    fallback_key: str | None
    fallback_context_window: int | None
    known_ids: frozenset[str] | None
    registry_managed: bool
    reasoning_levels: frozenset[str] = frozenset()
    #: 主模型是否支持图片输入：`False` = 明确不支持（带图预检要拦），`None` = 未知/网关兜底（不拦，
    #: 与 `reasoning_levels` 为空不校验的口径一致）。备用模型各自的视觉能力不在快照里，见对话预检处注释。
    supports_vision: bool | None = None
    forbidden: bool = False

    def context_window_for(self, answered_by: str) -> int | None:
        """本轮实际回答的模型对应的上下文窗口。"""
        if self.fallback_key is not None and answered_by == self.fallback_key:
            return self.fallback_context_window
        return self.context_window


async def provider_config_exists() -> bool:
    """True 表示管理后台是权威（即使此刻零个提供商）；False 才退回环境变量兜底网关。"""
    async with async_session_maker() as session:
        return await registry_configured(session)


async def resolve_chat_model(
    requested_key: str | None,
    *,
    role: str | Role | None = ROLE_USER,
    user_role: str | Role | None = None,
) -> ChatModelSnapshot:
    """解析本轮对话的模型：白名单 + 目标 + 窗口/输出上限；在短 TTL 快照上解析。

    启用行走 `provider_repo` 的进程内快照缓存（默认 5 秒）：命中时本次解析不查库，
    角色过滤仍在该行集合上逐次进行。零行不进缓存，所以零行歧义分支（下面的
    `registry_configured` 二查）保持逐次查库的原语义，不被缓存覆盖。

    `requested_key` 为 None 取后台默认；库路径下未知或已停用的模型返回 `target=None`，调用方必须拒绝而不是退回环境变量。
    备用模型只在同一提供商内找：跨提供商的参数兼容性无法保证（如思考等级词表不同）。

    `role` 是当前用户角色（`user_role` 为同义别名），默认最小权限 `user`：没有用户上下文的
    内部调用（如不带登录态的标题生成、脚本装配）不传参就按普通用户处理，受限模型不可见、
    显式点名也拿不到目标。显式请求的模型已启用但角色等级不够时返回 `forbidden=True`（`target=None`），
    调用方必须给明确的「无权使用」文案，而不是落到「模型已停用或不存在」那条老路；
    未知/已停用模型保持 `forbidden=False` 的原行为。默认模型的选取同样只在对当前角色可见的行里挑。
    """
    async with async_session_maker() as session:
        # 先取可用模型：有行就已经能确定「库接管了」，不必再查 registry 标记与"存在任意提供商"
        # 那两条 SQL。远端库一个 RTT 2ms、还带 `pool_pre_ping`，这两条全落在 TTFT 之前。
        rows: list[EnabledModelRow] = await enabled_model_rows(session)
        # 只有"零个可用模型"时才有歧义：「库已接管但全部停用」与「从未配置 → 环境变量兑底」。
        # 行非空不可能属于后者（那时库里根本没有提供商行）。
        registry_managed = bool(rows) or await registry_configured(session)

    if not registry_managed:
        return await _resolve_from_gateway(requested_key)

    # 全量行只用来区分「无权」与「不存在」；对外白名单（known_ids）与实际目标都只认对当前角色可见的行。
    all_by_key = {make_model_key(provider.slug, model.model_id): (model, provider) for model, provider in rows}
    visible_rows = _visible_model_rows(rows, role, user_role)
    by_key = {make_model_key(provider.slug, model.model_id): (model, provider) for model, provider in visible_rows}
    key = requested_key or _default_key_of(visible_rows) or ""
    match = by_key.get(key)
    if match is None:
        return ChatModelSnapshot(
            key=key,
            target=None,
            context_window=None,
            max_output_tokens=None,
            fallback_key=None,
            fallback_context_window=None,
            known_ids=frozenset(by_key),
            registry_managed=True,
            # 只在「点名的模型确实启用、只是角色不够」时为真；不传模型而当前角色无任何可见模型时
            # key 为空串，不冒充无权——那是「没有可用模型」的原拒绝路径。
            forbidden=bool(key) and key in all_by_key,
        )

    model, provider = match
    target = await _build_target(model, provider)
    fallback_key: str | None = None
    fallback_context_window: int | None = None

    fallback_name = _fallback_name_for(target)
    if fallback_name is not None:
        matched = False
        # 备用也只在当前角色可见的行里找：主模型可见不代表兜底模型对这个人开放，
        # 静默切到一个无权模型等于绕过刚查过的角色门槛。
        for candidate_model, candidate_provider in visible_rows:
            if candidate_provider.id == provider.id and _matches_fallback_model(
                candidate_model, candidate_provider, fallback_name
            ):
                fallback = await _build_target(candidate_model, candidate_provider)
                target = replace(target, fallback=fallback)
                fallback_key = fallback.key
                fallback_context_window = fallback.context_window
                matched = True
                break
        if not matched:
            warn_fallback_unavailable(
                target.upstream_model,
                fallback_name,
                "同一提供商内没有这个对当前角色可用的已启用模型（跨提供商的参数兼容性无法保证，因此不做跨提供商兜底）",
            )

    return ChatModelSnapshot(
        key=key,
        target=target,
        context_window=model.context_window,
        max_output_tokens=model.max_output_tokens,
        fallback_key=fallback_key,
        fallback_context_window=fallback_context_window,
        known_ids=frozenset(by_key),
        registry_managed=True,
        reasoning_levels=frozenset(str(level).strip().lower() for level in (model.supported_reasoning_levels or [])),
        # 旧行/测试替身没有这列时按未知处理（getattr 兜底），未知不拦截带图请求。
        supports_vision=getattr(model, "supports_vision", None),
    )


async def _resolve_from_gateway(requested_key: str | None) -> ChatModelSnapshot:
    """环境变量兜底路径的解析：列表来自缓存，不碰数据库（凭据与地址由环境变量提供）。

    兜底时白名单收敛到 `settings.model_name` 与 `FALLBACK_MODEL_NAME` 而不放行任意模型名：
    否则网关 `/v1/models` 抖一下，任意登录用户就能用服务端 key 调未启用的高价模型。
    """
    result, is_fallback = await gateway._load_models(use_cache=True)
    key = requested_key or settings.model_name
    fallback_key = _configured_fallback_name(key)

    if is_fallback:
        allowed = {settings.model_name}
        if fallback_key is not None:
            allowed.add(fallback_key)
        known_ids: frozenset[str] | None = frozenset(allowed)
    else:
        known_ids = frozenset(model.id for model in result.models)

    def limits_of(model_id: str) -> tuple[int | None, int | None]:
        if is_fallback:
            # 兜底条目刻意不伪造窗口
            return None, None
        for model in result.models:
            if model.id == model_id:
                return model.context_window, model.max_output_tokens
        return None, None

    context_window, max_output_tokens = limits_of(key)
    fallback_context_window = limits_of(fallback_key)[0] if fallback_key is not None else None

    # 兜底时列表不可信，思考等级不做校验（空集合 = 无法判定）。
    reasoning_levels: frozenset[str] = frozenset()
    if not is_fallback:
        for model in result.models:
            if model.id == key:
                reasoning_levels = frozenset(str(level).strip().lower() for level in model.supported_reasoning_levels)
                break

    return ChatModelSnapshot(
        key=key,
        target=None,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        fallback_key=fallback_key,
        fallback_context_window=fallback_context_window,
        known_ids=known_ids,
        registry_managed=False,
        reasoning_levels=reasoning_levels,
    )


def _default_key_of(rows: list[EnabledModelRow]) -> str | None:
    """启用模型里的默认路由键：优先 `is_default`，否则取展示顺序第一条。"""
    for model, provider in rows:
        if model.is_default:
            return make_model_key(provider.slug, model.model_id)
    if rows:
        model, provider = rows[0]
        return make_model_key(provider.slug, model.model_id)
    return None


async def _public_models(
    session: AsyncSession | None = None,
    *,
    role: str | Role | None = ROLE_USER,
    user_role: str | Role | None = None,
) -> ModelListResponse:
    """对外模型清单（库路径）：只列已启用且当前角色有权使用的模型，默认也只从可见行里选。

    `role` 默认最小权限 `user`：无用户上下文的内部调用看不到受限模型。注意受限模型不在清单里
    不等于不存在——显式点名时的「无权」区分在 `resolve_chat_model` 的 `forbidden` 上。
    """
    if session is None:
        async with async_session_maker() as own_session:
            return await _public_models(own_session, role=role, user_role=user_role)

    rows = _visible_model_rows(await enabled_model_rows(session), role, user_role)

    if not rows:
        return ModelListResponse(models=[], default_model="")

    items: list[ModelItem] = []
    explicit_default: str | None = None
    for model, provider in rows:
        key = make_model_key(provider.slug, model.model_id)
        if model.is_default and explicit_default is None:
            explicit_default = key
        items.append(
            ModelItem(
                id=key,
                name=model.display_name,
                provider=provider.name,
                model_id=model.model_id,
                description=model.description or f"{provider.name} {model.display_name}",
                reasoning=model.reasoning,
                supported_reasoning_levels=list(model.supported_reasoning_levels or []),
                context_window=model.context_window,
                max_output_tokens=model.max_output_tokens,
                is_default=False,
            )
        )

    default_key = explicit_default or items[0].id
    for item in items:
        item.is_default = item.id == default_key

    return ModelListResponse(models=items, default_model=default_key)


async def fetch_available_models(
    *,
    use_cache: bool = True,
    role: str | Role | None = ROLE_USER,
    user_role: str | Role | None = None,
) -> ModelListResponse:
    """获取可用模型列表：库已接管时只看后台开关与当前角色，否则走环境变量兜底网关。

    库路径的启用行与对话解析同源，走同一份短 TTL 快照缓存（默认 5 秒，`use_cache` 只影响
    环境变量兜底路径的网关列表缓存）：对外清单与本轮解析看到的是同一集合、同一失效窗口，
    不再各查各的。`registry_configured` 的接管判定仍逐次查库，不在缓存覆盖内。

    `role`（别名 `user_role`）默认 `user`，即最小权限：内部无上下文调用只能看到全员模型。
    环境变量兜底路径没有库里的角色门槛列，清单仍是网关的全部模型（部署侧用环境变量决定给了什么）。

    只开一个 session：原先 `provider_config_exists()` 与 `_public_models()` 各开一个，
    同样的探测做两遍，而这是每次页面加载都会打的端点。
    """
    async with async_session_maker() as session:
        if await registry_configured(session):
            return await _public_models(session, role=role, user_role=user_role)

    result, _ = await gateway._load_models(use_cache=use_cache)
    return result


async def get_default_model_key(
    *,
    role: str | Role | None = ROLE_USER,
    user_role: str | Role | None = None,
) -> str | None:
    """当前角色可见范围内的默认模型路由键（`role` 默认最小权限 `user`，见 `fetch_available_models`）。

    无提供商配置时返回 `MODEL_NAME`；有配置但没有启用模型（或当前角色一个都看不到）时返回 None，
    调用方应明确拒绝而不是回退环境变量。
    """
    async with async_session_maker() as session:
        if not await registry_configured(session):
            return settings.model_name

        rows = await enabled_model_rows(session)

    return _default_key_of(_visible_model_rows(rows, role, user_role))


async def get_known_model_ids(
    *,
    role: str | Role | None = ROLE_USER,
    user_role: str | Role | None = None,
) -> set[str]:
    """当前角色可用模型的路由键集合，任何路径都不返回 None（`role` 默认最小权限 `user`）。

    库路径下一个模型都没启用（或当前角色无权使用任何已启用模型）也是确定的空集合，调用方必须拒绝所有显式模型。
    旧网关兜底时收敛为 `MODEL_NAME` / `FALLBACK_MODEL_NAME`，否则上游一抖动任意模型名都能用服务端 key。
    """
    if await provider_config_exists():
        async with async_session_maker() as session:
            rows = await enabled_model_rows(session)
        return {
            make_model_key(provider.slug, model.model_id)
            for model, provider in _visible_model_rows(rows, role, user_role)
        }

    result, is_fallback = await gateway._load_models(use_cache=True)
    if is_fallback:
        allowed = {settings.model_name}
        fallback_name = _configured_fallback_name(settings.model_name)
        if fallback_name is not None:
            allowed.add(fallback_name)
        return allowed
    return {model.id for model in result.models}


async def get_model_limits(
    model_id: str,
    *,
    role: str | Role | None = ROLE_USER,
    user_role: str | Role | None = None,
) -> tuple[int | None, int | None]:
    """取某个模型的 `(context_window, max_output_tokens)`。

    返回 None 的语义是「无法判定」，调用方（上下文预算）据此放行而不是猜默认窗口：兜底网关条目不伪造窗口，
    未知 id 也已被白名单放行过。库路径按启用状态查找；对话路径改用 `resolve_chat_model`，本函数留给 token_budget。

    `role` 默认最小权限 `user`：无上下文的预算回退查不到受限模型的窗口时按「无法判定」放行，
    不把管理员模型的窗口信息当通用值用；对话主路径把快照里的窗口直接传进预算，不走这里。
    """
    if await provider_config_exists():
        async with async_session_maker() as session:
            rows = await enabled_model_rows(session)
        for model, provider in _visible_model_rows(rows, role, user_role):
            if make_model_key(provider.slug, model.model_id) == model_id:
                return model.context_window, model.max_output_tokens
        return None, None

    result, is_fallback = await gateway._load_models(use_cache=True)
    if is_fallback:
        return None, None

    for model in result.models:
        if model.id == model_id:
            return model.context_window, model.max_output_tokens
    return None, None


async def resolve_model_target(
    key: str,
    *,
    role: str | Role | None = ROLE_USER,
    user_role: str | Role | None = None,
) -> ModelTarget | None:
    """把对外路由键解析成完整调用目标；不存在/已停用/当前角色无权时返回 None。

    不带白名单与窗口上限，目标每次重新组装（启用行走短 TTL 快照缓存，目标本身不缓存）：
    一个请求里同时要目标和预算时应改用 `resolve_chat_model`。
    `role` 默认最小权限 `user`：内部无上下文调用拿不到受限模型的目标（与需区分「无权」文案的
    对话路径不同，这里只有一个「拿不到」的结果，所以不设 `forbidden`）。
    """
    async with async_session_maker() as session:
        rows = _visible_model_rows(await enabled_model_rows(session), role, user_role)

    match: EnabledModelRow | None = None
    for model, provider in rows:
        if make_model_key(provider.slug, model.model_id) == key:
            match = (model, provider)
            break

    if match is None:
        return None

    target = await _build_target(*match)
    fallback_name = _fallback_name_for(target)
    if fallback_name is None:
        return target

    for model, provider in rows:
        if provider.id == match[1].id and _matches_fallback_model(model, provider, fallback_name):
            return replace(target, fallback=await _build_target(model, provider))

    warn_fallback_unavailable(
        target.upstream_model,
        fallback_name,
        "同一提供商内没有这个对当前角色可用的已启用模型（跨提供商的参数兼容性无法保证，因此不做跨提供商兜底）",
    )
    return target
