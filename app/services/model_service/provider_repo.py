"""提供商/模型的行级读写：会话由调用方传入，这里不发 HTTP、也不提交事务。

出站校验、错误翻译与 `commit` 都留在 `provider_sync` 的用例里：仓储换个调用方（脚本、评测）
不需要知道管理端把哪个异常映射成 400/409。唯一例外是 `enabled_model_rows` 的进程内短 TTL
快照缓存：它读 `settings.model_snapshot_cache_seconds` 决定开关（0 = 关），失效入口是本模块的
`invalidate_model_snapshot_cache`，由写用例在成功提交后调用。
"""

import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.db import AppSetting, ModelProvider, ProviderModel
from app.roles import ROLE_USER


@dataclass(frozen=True, slots=True)
class ModelProviderSnapshot:
    """`ModelProvider` 行的不可变值快照：只带读路径真正消费的字段（见 `enabled_model_rows`）。

    缓存里绝不放活 ORM 行：`async_session_maker` 虽然 `expire_on_commit=False`，session 关闭后
    行仍是 detached 的，在别的 session 里访问未加载属性会触雷。这里在查询时就把字段抽成值对象
    （`extra_headers` 收成只读映射），之后任何调用方都拿不到能回写或触发懒加载的东西。
    `raw` 不在快照内：读路径（解析、对外清单）从不消费它，而后台详情走 `list_provider_models`
    直查，两者口径本就分开，没必要让最大的 JSON 字段进每轮解析的缓存。
    """

    # `id` 可空标注是给构建函数的兜底：真实行恒有值，缺列的旧行/替身才落 None（读路径只比对等值）。
    id: uuid.UUID | None
    name: str
    slug: str
    base_url: str
    api_key: str | None
    auth_style: str | None
    extra_headers: Mapping[str, str]
    preset_key: str | None
    enabled: bool
    created_at: datetime | None
    updated_at: datetime | None


@dataclass(frozen=True, slots=True)
class ProviderModelSnapshot:
    """`ProviderModel` 行的不可变值快照；`supported_reasoning_levels` 收成元组（DB 里是 list）。

    字段缺失（滚动升级中的旧行、测试替身）由构建函数 `_provider_model_snapshot` 按列默认值兜底，
    与读路径既有的 `getattr(..., "min_role", None)` 存量口径一致。
    """

    id: uuid.UUID | None
    provider_id: uuid.UUID | None
    model_id: str
    display_name: str
    description: str | None
    reasoning: bool | None
    supported_reasoning_levels: tuple[str, ...]
    context_window: int | None
    max_output_tokens: int | None
    enabled: bool
    is_default: bool
    min_role: str
    supports_vision: bool | None
    sort_order: int
    created_at: datetime | None
    updated_at: datetime | None


#: `enabled_model_rows` 的一行缓存快照。读路径只按属性访问，所以测试替身直接给 ORM 行也能冒充。
EnabledModelRow = tuple[ProviderModelSnapshot, ModelProviderSnapshot]


def _provider_snapshot(provider: ModelProvider) -> ModelProviderSnapshot:
    """把提供商行抽成值快照；`extra_headers` 深拷一份再冻住，源行之后被改不影响已缓存的快照。"""
    return ModelProviderSnapshot(
        id=getattr(provider, "id", None),
        name=getattr(provider, "name", "") or "",
        slug=getattr(provider, "slug", "") or "",
        base_url=getattr(provider, "base_url", "") or "",
        api_key=getattr(provider, "api_key", None),
        auth_style=getattr(provider, "auth_style", None) or "bearer",
        extra_headers=MappingProxyType(dict(getattr(provider, "extra_headers", None) or {})),
        preset_key=getattr(provider, "preset_key", None),
        enabled=bool(getattr(provider, "enabled", True)),
        created_at=getattr(provider, "created_at", None),
        updated_at=getattr(provider, "updated_at", None),
    )


def _provider_model_snapshot(model: ProviderModel) -> ProviderModelSnapshot:
    """把模型行抽成值快照；列表字段复制成元组，缺列时按该列的存量默认值兜底。"""
    model_id = getattr(model, "model_id", "") or ""
    levels = getattr(model, "supported_reasoning_levels", None)
    return ProviderModelSnapshot(
        id=getattr(model, "id", None),
        provider_id=getattr(model, "provider_id", None),
        model_id=model_id,
        display_name=getattr(model, "display_name", "") or model_id,
        description=getattr(model, "description", None),
        reasoning=getattr(model, "reasoning", None),
        supported_reasoning_levels=tuple(levels) if isinstance(levels, (list, tuple)) else (),
        context_window=getattr(model, "context_window", None),
        max_output_tokens=getattr(model, "max_output_tokens", None),
        enabled=bool(getattr(model, "enabled", True)),
        is_default=bool(getattr(model, "is_default", False)),
        min_role=getattr(model, "min_role", None) or ROLE_USER,
        supports_vision=getattr(model, "supports_vision", None),
        sort_order=int(getattr(model, "sort_order", 0) or 0),
        created_at=getattr(model, "created_at", None),
        updated_at=getattr(model, "updated_at", None),
    )


#: 初始化标记，写入后永不清除：删光提供商仍维持「数据库是权威」。
REGISTRY_MARKER_KEY = "model_registry_initialized"


def slugify_provider_name(name: str) -> str:
    """把提供商名称转成路由键前缀；非 ASCII 名称退回 `p<随机>`，保证非空唯一。

    slug 只生成一次，管理员改名不会改它。
    """
    base = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if not base:
        return f"p{uuid.uuid4().hex[:8]}"
    return base[:48]


async def registry_configured(session: AsyncSession) -> bool:
    """数据库是否已经接管模型清单：有 registry 标记或有提供商行都算。

    只有全新库且从未配置才返回 False，此时走环境变量兜底网关。
    """
    if await session.get(AppSetting, REGISTRY_MARKER_KEY) is not None:
        return True
    return await session.scalar(select(ModelProvider.id).limit(1)) is not None


async def mark_registry_initialized(session: AsyncSession) -> None:
    marker = await session.get(AppSetting, REGISTRY_MARKER_KEY)
    if marker is None:
        session.add(AppSetting(key=REGISTRY_MARKER_KEY, value="1"))
    else:
        marker.value = "1"


async def load_provider(session: AsyncSession, provider_id: uuid.UUID) -> ModelProvider | None:
    """按 id 读提供商，模型列表一起加载（后台展示与计数要用）。"""
    stmt = select(ModelProvider).where(ModelProvider.id == provider_id).options(selectinload(ModelProvider.models))
    return await session.scalar(stmt)


async def list_providers(session: AsyncSession) -> list[ModelProvider]:
    """全部提供商（含禁用的），带已加载的模型列表（用于计数与展示）。"""
    stmt = (
        select(ModelProvider)
        .options(selectinload(ModelProvider.models))
        .order_by(ModelProvider.created_at, ModelProvider.name)
    )
    return list((await session.scalars(stmt)).all())


async def provider_exists(session: AsyncSession, provider_id: uuid.UUID) -> bool:
    return await session.get(ModelProvider, provider_id) is not None


async def unique_provider_slug(session: AsyncSession, name: str) -> str:
    """在现有 slug 里找一个不冲突的：名称可能被改名重复使用，撞唯一约束就只能报错。"""
    base = slugify_provider_name(name)
    candidate = base
    index = 2
    while await session.scalar(select(ModelProvider.id).where(ModelProvider.slug == candidate)) is not None:
        candidate = f"{base}-{index}"[:60]
        index += 1
    return candidate


# ---------------------------------------------------------------------
# 启用行集合的进程内短 TTL 缓存（只缓这一层：解析目标 `ModelTarget` 与出站校验不缓存）
# ---------------------------------------------------------------------
# 取舍：不放 Redis。进程内字典够省掉每轮对话前那次串行查库（TTFT 前四跳之一），跨进程靠
# TTL 收敛——进程 A 的写只失效 A 的缓存，进程 B 最迟在 TTL（默认 5 秒，见
# `settings.model_snapshot_cache_seconds`）后看到新集合。这是可接受的最终一致窗口，但它确实
# 改变了旧承诺「禁用立刻生效」：B 进程在窗口内还能解析到刚被 A 停用的模型数秒。需要全实例
# 立刻生效的部署把 TTL 设为 0（关缓存，每次查库）。
#
# 并发与代号法：不加锁。CPython 下单次引用赋值原子，asyncio 单循环下「查代号 + 赋值」之间
# 没有 await、不会被别的协程插入，所以检查与落盘等效原子。真正的窗口是「旧值晚写覆盖新值」：
# 回填协程在查询期间被管理写失效（代号递增并清缓存），若回填完成后无条件写回，就会把失效后
# 的新值顶掉。防法是代号：回填开始时记下代号，落盘时代号变了就丢弃这次结果（本次调用照常
# 返回它查到的行——那是它开始查询那一刻的线性化点，下次调用重新回填）。
# 失效只丢弃不回填，回填统一发生在下次 `enabled_model_rows`，所以代号变化时丢弃是安全的。


def _now() -> float:
    """缓存时钟（单调钟）。单独成函数是为测试注入：用例替身拨这个值推进 TTL，不 sleep。"""
    return time.monotonic()


@dataclass(frozen=True, slots=True)
class _SnapshotCacheEntry:
    """一次回填的不可变条目：行集合 + 写入时刻 + 回填时的代号（与当前代号不一致即已失效）。"""

    rows: tuple[EnabledModelRow, ...]
    written_at: float
    generation: int


_snapshot_cache: _SnapshotCacheEntry | None = None
_snapshot_generation = 0


def invalidate_model_snapshot_cache() -> None:
    """丢弃本进程的启用行快照并递增代号（只丢弃不回填，下次读取时统一回填）。

    先递增代号再清条目：在途回填靠落盘时比对代号发现自己已过期，两步之间没有 await，
    单循环下不会被别的协程插入。跨进程写不走这里——别的进程靠 TTL 到期收敛（见上方注释）。
    """
    global _snapshot_cache, _snapshot_generation
    _snapshot_generation += 1
    _snapshot_cache = None


def _read_fresh_snapshot(ttl_seconds: float) -> tuple[EnabledModelRow, ...] | None:
    """命中未过期且代号未变的快照时返回行集合；过期/已失效/未回填都返回 None。"""
    entry = _snapshot_cache
    if entry is None or entry.generation != _snapshot_generation:
        return None
    if _now() - entry.written_at >= ttl_seconds:
        return None
    return entry.rows


def _store_snapshot(rows: tuple[EnabledModelRow, ...], generation: int) -> bool:
    """落盘一次回填；代号已变（回填期间发生过失效）或零行时拒绝并返回 False。

    零行不缓存是刻意的：零行时上层还要查 `registry_configured` 区分「未配置」与「全部停用」，
    缓存空集合省不下那次查询，反而会让另一进程刚建好的首个提供商在 TTL 内看不见
    （本进程的写会走失效，但跨进程没有这层保证）。空集合本就罕见（未配置/全部停用），
    每次重查的成本可以接受。测试 `test_model_snapshot_cache` 把这条决策锁住。
    """
    global _snapshot_cache
    if not rows or generation != _snapshot_generation:
        return False
    _snapshot_cache = _SnapshotCacheEntry(rows=rows, written_at=_now(), generation=generation)
    return True


async def enabled_model_rows(session: AsyncSession) -> list[EnabledModelRow]:
    """所有「提供商启用 + 模型启用」的行，按后台展示顺序，返回不可变字段快照。

    短 TTL 进程内缓存（默认 5 秒，`MODEL_SNAPSHOT_CACHE_SECONDS`，0 = 关）：命中时不查库，
    角色过滤等上层逻辑在快照上照常进行。缓存关闭或未命中时查库并抽快照；零行不落缓存。
    快照在 session 还能读属性时就地抽完，不把活 ORM 行带出本次查询。
    """
    ttl_seconds = float(settings.model_snapshot_cache_seconds)
    if ttl_seconds > 0:
        cached = _read_fresh_snapshot(ttl_seconds)
        if cached is not None:
            return list(cached)

    generation = _snapshot_generation
    stmt = (
        select(ProviderModel, ModelProvider)
        .join(ModelProvider, ProviderModel.provider_id == ModelProvider.id)
        .where(ProviderModel.enabled.is_(True), ModelProvider.enabled.is_(True))
        .order_by(ModelProvider.created_at, ProviderModel.sort_order, ProviderModel.display_name)
    )
    rows = (await session.execute(stmt)).all()
    snapshot = tuple((_provider_model_snapshot(row[0]), _provider_snapshot(row[1])) for row in rows)
    if ttl_seconds > 0:
        _store_snapshot(snapshot, generation)
    return list(snapshot)


async def insert_provider(
    session: AsyncSession,
    *,
    name: str,
    slug: str,
    base_url: str,
    api_key: str | None,
    auth_style: str,
    extra_headers: dict[str, str],
    preset_key: str | None,
    enabled: bool = True,
) -> ModelProvider:
    """插入一行提供商并 flush：调用方要拿 `id` 去建模型与重新读取。"""
    provider = ModelProvider(
        name=name,
        slug=slug,
        base_url=base_url,
        api_key=api_key,
        auth_style=auth_style,
        extra_headers=extra_headers,
        preset_key=preset_key,
        enabled=enabled,
    )
    session.add(provider)
    await session.flush()
    return provider


async def delete_provider(session: AsyncSession, provider_id: uuid.UUID) -> bool:
    """删除提供商及其全部模型，返回是否真的存在。"""
    provider = await session.get(ModelProvider, provider_id)
    if provider is None:
        return False
    # 显式删子表：不把数据完整性压在外键级联上
    await session.execute(delete(ProviderModel).where(ProviderModel.provider_id == provider_id))
    await session.delete(provider)
    return True


async def list_provider_models(session: AsyncSession, provider_id: uuid.UUID) -> list[ProviderModel]:
    stmt = (
        select(ProviderModel)
        .where(ProviderModel.provider_id == provider_id)
        .order_by(ProviderModel.sort_order, ProviderModel.display_name)
    )
    return list((await session.scalars(stmt)).all())


async def find_duplicate_model_id(session: AsyncSession, provider_id: uuid.UUID, model_id: str) -> uuid.UUID | None:
    """预检同一提供商下是否已有同名模型。

    单列成函数是为了让测试能把「先查」替换成查不到：并发写入时唯一约束才是裁决者，那条路径要能单独验证。
    """
    return await session.scalar(
        select(ProviderModel.id).where(
            ProviderModel.provider_id == provider_id,
            ProviderModel.model_id == model_id,
        )
    )


async def get_model(session: AsyncSession, model_uuid: uuid.UUID) -> ProviderModel | None:
    return await session.get(ProviderModel, model_uuid)


async def set_models_enabled(session: AsyncSession, provider_id: uuid.UUID, *, enabled: bool) -> int:
    """把一个提供商下的模型全部启用或停用，返回受影响行数。

    停用时同时清掉 `is_default`：与单条更新的口径一致（停用的模型不能当默认模型），
    否则会出现「默认模型是停用状态」，而 `resolve_request_model` 只认启用行——默认值指向一个
    用不了的模型，用户每次选默认都会失败。
    """
    values: dict[str, object] = {"enabled": enabled}
    if not enabled:
        values["is_default"] = False
    result = await session.execute(
        update(ProviderModel).where(ProviderModel.provider_id == provider_id).values(**values)
    )
    # `Session.execute` 的静态返回类型是 `Result`，但 UPDATE 实际给的是有 `rowcount` 的
    # `CursorResult`。用 `getattr` 而不是 `assert isinstance(...)`：`-O` 下断言会被剥掉，
    # 而这里读的属性本来就存在（同 `app/api/admin.py` 的写法）。
    return int(getattr(result, "rowcount", 0) or 0)


async def insert_model(
    session: AsyncSession,
    *,
    provider_id: uuid.UUID,
    model_id: str,
    display_name: str,
    description: str | None = None,
    reasoning: bool | None = None,
    supported_reasoning_levels: list[str] | None = None,
    context_window: int | None = None,
    max_output_tokens: int | None = None,
    raw: dict | None = None,
    enabled: bool = True,
    is_default: bool = False,
    min_role: str = ROLE_USER,
    supports_vision: bool | None = None,
) -> ProviderModel:
    model = ProviderModel(
        provider_id=provider_id,
        model_id=model_id,
        display_name=display_name,
        description=description,
        reasoning=reasoning,
        supported_reasoning_levels=list(supported_reasoning_levels or []),
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        raw=raw,
        enabled=enabled,
        is_default=is_default,
        # 默认值即存量语义：同步/引导新建的行全员可用、视觉未知不拦截，不因抄目录而收紧或放宽。
        min_role=min_role,
        supports_vision=supports_vision,
    )
    session.add(model)
    return model


async def delete_model(session: AsyncSession, model_uuid: uuid.UUID) -> bool:
    model = await session.get(ProviderModel, model_uuid)
    if model is None:
        return False
    await session.delete(model)
    return True


async def clear_default_model(session: AsyncSession, *, keep_id: uuid.UUID | None = None) -> None:
    """清掉默认标记，只留 `keep_id`：全局只能有一个默认模型。

    先在 PostgreSQL 上取事务级 advisory lock，让「清默认 + 设默认」整段串行执行。否则两个
    并发请求在 READ COMMITTED 下都先清、各自都看不到对方尚未提交的行，再各自设默认，库里
    就会留下两条 `is_default=true`。等锁的请求拿到锁后，下面这条 UPDATE 能看到并清掉前一个
    请求已提交的默认行。锁在事务结束（提交/回滚）时自动释放；SQLite 没有 advisory lock，
    单测（无 `bind` 的假 session）与 SQLite 方言都跳过。
    """
    bind = getattr(session, "bind", None)
    if getattr(getattr(bind, "dialect", None), "name", None) == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('provider_model:default'))"))

    stmt = update(ProviderModel).values(is_default=False)
    if keep_id is not None:
        stmt = stmt.where(ProviderModel.id != keep_id)
    await session.execute(stmt)
