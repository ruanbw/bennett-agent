"""管理后台 HTTP 接口：模型提供商 / 模型开关 / 用户封禁 / 角色管理 / 建号删号与重置链接签发。
整个路由挂在 `current_admin`（未登录 401，role < admin 403），等级见 `app/roles.py`；只有建号与
改别人角色要求 `superadmin`，且没有任何接口能给自己提权；封禁 = `is_active=False` + 删该用户全部 token 行。
"""

import asyncio
import logging
import uuid
from dataclasses import replace
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi_users.exceptions import InvalidPasswordException, UserAlreadyExists, UserInactive
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.system_config import GROUP_ORDER, SPEC_BY_KEY, SPECS, SettingSpec, SystemConfigError
from app.db import Attachment, User, delete_user_access_tokens, get_async_session
from app.roles import Role
from app.schemas.admin import (
    AdminAuditPage,
    AdminAuditRead,
    AdminUserCreate,
    McpRediscoverResult,
    McpRediscoverServerResult,
    McpTestRequest,
    McpTestResult,
    ModelBulkResult,
    ModelBulkUpdate,
    ModelCreate,
    ModelRead,
    ModelUpdate,
    PasswordResetLinkRead,
    ProviderCreate,
    ProviderPresetRead,
    ProviderRead,
    ProviderSyncResult,
    ProviderTestResult,
    ProviderUpdate,
    RoleUpdate,
    SystemConfigCatalog,
    SystemConfigGroup,
    SystemConfigItem,
    SystemConfigUpdate,
    UserAdminRead,
    UserPage,
    mask_api_key,
)
from app.schemas.usage import (
    MONTH_PATTERN,
    AdminUsageSummaryResponse,
    ModelUsageBreakdown,
    UserUsageBreakdown,
)
from app.schemas.user import UserCreate
from app.services import admin_audit, model_service, system_config_service, usage_ledger
from app.services.auth import (
    UserManager,
    apply_role,
    current_admin,
    current_superadmin,
    get_user_manager,
    role_assignment,
)
from app.services.model_service import (
    ApiKeyRequiredError,
    DuplicateModelError,
    InvalidModelStateError,
    ProviderFetchError,
    ProviderNotFoundError,
)
from app.services.model_service.presets import list_presets
from app.tools import mcp_client

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/admin",
    tags=["admin"],
    dependencies=[Depends(current_admin)],
)


def _client_ip(request: Request) -> str | None:
    """端点层拿到的真实客户端地址；没有 client（如单测直调传 None）就 None，不伪造。

    截到 `admin_audit.ip` 的列宽（64）：超长值宁可截断也不要让审计 insert 因长度失败——
    审计是 best-effort，截断比整行丢失好，但正常 IP 远短于此。
    """
    client = getattr(request, "client", None) if request else None
    host = getattr(client, "host", None) if client else None
    return str(host)[:64] if host else None


def _provider_read(provider) -> ProviderRead:  # noqa: ANN001 - ORM 对象，避免在这里引入导入环
    return ProviderRead(
        id=provider.id,
        name=provider.name,
        slug=provider.slug,
        base_url=provider.base_url,
        api_key_hint=mask_api_key(provider.api_key),
        enabled=provider.enabled,
        model_count=len(provider.models or []),
        enabled_model_count=sum(1 for model in (provider.models or []) if model.enabled),
        created_at=provider.created_at,
        auth_style=provider.auth_style,
        preset_key=provider.preset_key,
        extra_headers=provider.extra_headers,
    )


def _model_read(model, provider) -> ModelRead:  # noqa: ANN001
    return ModelRead(
        id=model.id,
        provider_id=model.provider_id,
        key=model_service.make_model_key(provider.slug, model.model_id),
        model_id=model.model_id,
        display_name=model.display_name,
        description=model.description,
        reasoning=model.reasoning,
        supported_reasoning_levels=list(model.supported_reasoning_levels or []),
        context_window=model.context_window,
        max_output_tokens=model.max_output_tokens,
        enabled=model.enabled,
        is_default=model.is_default,
        # getattr 兜底：滚动升级期间读到尚未加列的旧行（或测试替身）时按存量语义展示，不让列表 500。
        min_role=getattr(model, "min_role", None) or Role.USER.value_str,
        supports_vision=getattr(model, "supports_vision", None),
        raw=model.raw,
    )


async def _require_provider(provider_id: uuid.UUID):  # noqa: ANN202
    provider = await model_service.get_provider(provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="提供商不存在")
    return provider


# ---------------------------------------------------------------------
# 提供商
# ---------------------------------------------------------------------
@router.get("/providers", response_model=list[ProviderRead], summary="列出模型提供商")
async def list_providers():
    providers = await model_service.list_providers()
    return [_provider_read(provider) for provider in providers]


@router.get("/provider-presets", response_model=list[ProviderPresetRead], summary="列出内置厂商预设")
async def list_provider_presets():
    """新增提供商弹窗的预设清单。纯静态目录，无需查询数据库。"""
    return [
        ProviderPresetRead(
            key=preset.key,
            name=preset.name,
            base_url=preset.base_url,
            auth_style=preset.auth_style,
            api_key_url=preset.api_key_url,
            needs_api_key=preset.needs_api_key,
            note=preset.note,
            group=preset.group,
        )
        for preset in list_presets()
    ]


@router.post(
    "/providers",
    response_model=ProviderRead,
    status_code=status.HTTP_201_CREATED,
    summary="新增模型提供商",
)
async def create_provider(payload: ProviderCreate, admin: User = Depends(current_admin)):  # noqa: B008
    try:
        provider = await model_service.create_provider(
            name=payload.name,
            base_url=payload.base_url,
            api_key=payload.api_key,
            enabled=payload.enabled,
            preset_key=payload.preset_key,
            auth_style=payload.auth_style,
            extra_headers=payload.extra_headers,
            actor=admin.id,
        )
    except ProviderFetchError as exc:
        # 输入问题返回 400 而非 502：用 502 会让管理员以为网关挂了（test/sync 的失败才是 502）。
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return _provider_read(provider)


@router.patch("/providers/{provider_id}", response_model=ProviderRead, summary="更新模型提供商")
async def update_provider(
    provider_id: uuid.UUID,
    payload: ProviderUpdate,
    admin: User = Depends(current_admin),  # noqa: B008
):
    fields = payload.model_dump(exclude_unset=True)
    # 显式 null 对名称/地址/启用状态/认证方式没有意义（api_key 例外：null 表示清空）
    for key in ("name", "base_url", "enabled", "auth_style", "extra_headers"):
        if fields.get(key) is None:
            fields.pop(key, None)

    await _require_provider(provider_id)

    # 「换地址必须重填 key」在服务层（`model_service.update_provider`）：它要先读库才知道有没有 key 可泄露。
    try:
        provider = await model_service.update_provider(provider_id, actor=admin.id, **fields)
    except ApiKeyRequiredError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except ProviderFetchError as exc:
        # 与 create 一致：地址不合法是输入问题（400），不是上游故障
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if provider is None:
        raise HTTPException(status_code=404, detail="提供商不存在")
    return _provider_read(provider)


@router.delete(
    "/providers/{provider_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除模型提供商",
)
async def delete_provider(provider_id: uuid.UUID, admin: User = Depends(current_admin)) -> Response:  # noqa: B008
    if not await model_service.delete_provider(provider_id, actor=admin.id):
        raise HTTPException(status_code=404, detail="提供商不存在")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/providers/{provider_id}/test",
    response_model=ProviderTestResult,
    summary="测试提供商连通性",
)
async def test_provider(provider_id: uuid.UUID):
    try:
        count = await model_service.test_provider_connection(provider_id)
    except ProviderNotFoundError:
        raise HTTPException(status_code=404, detail="提供商不存在") from None
    except ProviderFetchError as exc:
        # 测试失败是预期结果，返回 200 + ok=False：管理界面要把原因显示在按钮旁边。
        return ProviderTestResult(ok=False, model_count=0, error=str(exc))
    return ProviderTestResult(ok=True, model_count=count)


@router.post(
    "/providers/{provider_id}/sync",
    response_model=ProviderSyncResult,
    summary="同步提供商模型列表",
)
async def sync_provider(
    provider_id: uuid.UUID,
    enable_new: bool = False,
    admin: User = Depends(current_admin),  # noqa: B008
):
    """把上游模型列表抄进库。

    `enable_new` 默认 **false**：新模型默认不启用。启用（新行的 `min_role` 默认全员可用的
    `user`）即意味着每个登录用户都能用服务端 key 调它，而目录化提供商一次同步就是几百个模型、
    含高价项——「开放整个目录」应当是独立决定，不是同步的副作用。要一次开放就带
    `enable_new=true`，或在模型列表里用批量启用。
    """
    try:
        fetched, created, updated = await model_service.sync_provider_models(
            provider_id,
            enable_new=enable_new,
            actor=admin.id,
        )
    except ProviderNotFoundError:
        raise HTTPException(status_code=404, detail="提供商不存在") from None
    except ProviderFetchError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return ProviderSyncResult(
        fetched=fetched,
        created=created,
        updated=updated,
        created_enabled=created if enable_new else 0,
    )


# ---------------------------------------------------------------------
# 模型
# ---------------------------------------------------------------------
@router.get(
    "/providers/{provider_id}/models",
    response_model=list[ModelRead],
    summary="列出某提供商下的模型",
)
async def list_provider_models(provider_id: uuid.UUID):
    provider = await _require_provider(provider_id)
    models = await model_service.list_provider_models(provider_id)
    return [_model_read(model, provider) for model in models]


@router.patch(
    "/providers/{provider_id}/models",
    response_model=ModelBulkResult,
    summary="批量启用/停用某提供商的全部模型",
)
async def bulk_update_provider_models(
    provider_id: uuid.UUID,
    payload: ModelBulkUpdate,
    admin: User = Depends(current_admin),  # noqa: B008
):
    """一次开放或关闭整个上游目录（同步默认不启用，这里是那个「显式决定」）。

    不做成逐个 PATCH：目录化提供商一次几百个模型，逐个点既慢又容易点漏，而「漏了几个没启用」
    在界面上看不出来——用户只会觉得「这个模型怎么用不了」。
    """
    await _require_provider(provider_id)
    updated = await model_service.set_provider_models_enabled(
        provider_id,
        enabled=payload.enabled,
        actor=admin.id,
    )
    return ModelBulkResult(updated=updated)


@router.post(
    "/providers/{provider_id}/models",
    response_model=ModelRead,
    status_code=status.HTTP_201_CREATED,
    summary="手动添加模型",
)
async def create_provider_model(
    provider_id: uuid.UUID,
    payload: ModelCreate,
    admin: User = Depends(current_admin),  # noqa: B008
):
    provider = await _require_provider(provider_id)
    try:
        model = await model_service.create_provider_model(
            provider_id,
            model_id=payload.model_id,
            display_name=payload.display_name,
            description=payload.description,
            reasoning=payload.reasoning,
            supported_reasoning_levels=payload.supported_reasoning_levels,
            context_window=payload.context_window,
            max_output_tokens=payload.max_output_tokens,
            enabled=payload.enabled,
            is_default=payload.is_default,
            min_role=payload.min_role,
            supports_vision=payload.supports_vision,
            actor=admin.id,
        )
    except DuplicateModelError:
        raise HTTPException(status_code=409, detail="该模型已存在") from None
    except InvalidModelStateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return _model_read(model, provider)


@router.patch("/models/{model_uuid}", response_model=ModelRead, summary="更新模型")
async def update_model(
    model_uuid: uuid.UUID,
    payload: ModelUpdate,
    admin: User = Depends(current_admin),  # noqa: B008
):
    fields = payload.model_dump(exclude_unset=True)
    # 展示名不允许显式清成 null；空字符串由服务层回退成 model_id
    if fields.get("display_name") is None:
        fields.pop("display_name", None)
    # min_role 同理：列是 NOT NULL，显式 null 表示「不修改」而不是清空（supports_vision 的 null 例外，
    # 表示清回未知，故不在这里丢弃）。
    if fields.get("min_role") is None:
        fields.pop("min_role", None)
    # enabled / is_default 是 NOT NULL 的布尔开关：显式 null 同样表示「不修改」，不能在服务层
    # 被 `bool(None)` 当成 False（那会把模型停用并连带清掉默认标记）。
    if fields.get("enabled") is None:
        fields.pop("enabled", None)
    if fields.get("is_default") is None:
        fields.pop("is_default", None)

    try:
        model = await model_service.update_provider_model(model_uuid, actor=admin.id, **fields)
    except InvalidModelStateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if model is None:
        raise HTTPException(status_code=404, detail="模型不存在")

    provider = await model_service.get_provider(model.provider_id)
    if provider is None:
        raise HTTPException(status_code=409, detail="模型所属提供商不存在")
    return _model_read(model, provider)


@router.delete(
    "/models/{model_uuid}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除模型",
)
async def delete_model(model_uuid: uuid.UUID, admin: User = Depends(current_admin)) -> Response:  # noqa: B008
    if not await model_service.delete_provider_model(model_uuid, actor=admin.id):
        raise HTTPException(status_code=404, detail="模型不存在")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------
# 用户管理
# ---------------------------------------------------------------------
def _user_read(user: User) -> UserAdminRead:
    return UserAdminRead(
        id=user.id,
        email=user.email,
        is_active=user.is_active,
        is_superuser=user.is_superuser,
        is_verified=user.is_verified,
        role=user.role,
    )


def escape_like_pattern(term: str) -> str:
    """转义 SQL `LIKE` 元字符，让用户输入按字面匹配：不转义时搜 `%` 会列出全部账号。
    调用处必须同时传 `escape="\\"`，否则 PG 把反斜杠当普通字符。
    """
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/users", response_model=UserPage, summary="搜索/筛选/分页列出用户")
async def list_users(
    query: str | None = Query(None, max_length=200, description="按邮箱模糊搜索"),
    status_filter: Literal["all", "active", "banned"] = Query(
        "all",
        alias="status",
        description="按账号状态筛选：all=全部，active=正常，banned=已封禁",
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
):
    """列出用户；筛选必须发生在计数之前（`total` 要是筛选后的总数），否则分页器会指向不存在的页。"""
    stmt = select(User)
    cleaned = (query or "").strip()
    if cleaned:
        pattern = f"%{escape_like_pattern(cleaned.lower())}%"
        stmt = stmt.where(func.lower(User.email).like(pattern, escape="\\"))
    if status_filter == "active":
        stmt = stmt.where(User.__table__.c.is_active.is_(True))  # 基类 TYPE_CHECKING 声明裸 bool，注释见 maintenance.py
    elif status_filter == "banned":
        stmt = stmt.where(User.__table__.c.is_active.is_(False))

    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    users = (await session.scalars(stmt.order_by(User.email).limit(limit).offset(offset))).all()
    return UserPage(
        items=[_user_read(user) for user in users],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("/users/{user_id}/ban", response_model=UserAdminRead, summary="封禁用户")
async def ban_user(
    user_id: uuid.UUID,
    admin: User = Depends(current_admin),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
):
    """封禁用户并立即踢下线：不能封自己，也不能封同级或更高级（按 `role` 判而非 `is_superuser`）。
    收回管理员身份要用 `set_user_role` 降级，不是封号。
    """
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="不能封禁当前登录的管理员账号")

    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if target.role_level >= admin.role_level:
        raise HTTPException(
            status_code=400,
            detail=("不能封禁超级管理员" if target.role_level >= Role.SUPERADMIN else "不能封禁同级管理员"),
        )

    target.is_active = False
    await session.commit()
    removed = await delete_user_access_tokens(target.id)
    # 机器必须和会话一起失效：否则被改过的客户端仍能用已有租约烧算力；失败只告警，
    # 封禁本身已生效，剩下的机器最迟被空闲回收带走。
    try:
        from app.services.sandbox.reaper import destroy_leases_for_user

        destroyed = await destroy_leases_for_user(target.id)
        if destroyed:
            logger.info("封禁用户: id=%s 已回收执行环境=%d", target.id, destroyed)
    except Exception:  # noqa: BLE001 - 不影响封禁结果
        logger.warning("封禁用户后回收沙箱失败: id=%s", target.id, exc_info=True)
    logger.info("封禁用户: id=%s 已失效会话=%d", target.id, removed)
    # 结构化审计与上面的文本日志双写：只记字段名（is_active），不记封禁原因等值；
    # 本端点没有 Request 参数，ip 落 NULL（只有 system-config 的 PUT 从端点取真实地址）。
    await admin_audit.record_admin_audit(admin.id, admin.email, "user.ban", "user", user_id, ["is_active"])
    return _user_read(target)


@router.post("/users/{user_id}/unban", response_model=UserAdminRead, summary="解封用户")
async def unban_user(
    user_id: uuid.UUID,
    admin: User = Depends(current_admin),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
):
    """解封用户，等级校验必须与 `ban_user` 完全对称：不对称就等于任意 admin 都能放回被超管封的 admin。
    被封着的人没有有效会话，所以不需要 `delete_user_access_tokens`。
    """
    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if target.role_level >= admin.role_level:
        raise HTTPException(
            status_code=400,
            detail=("不能解封超级管理员" if target.role_level >= Role.SUPERADMIN else "不能解封同级管理员"),
        )

    target.is_active = True
    await session.commit()
    await admin_audit.record_admin_audit(admin.id, admin.email, "user.unban", "user", user_id, ["is_active"])
    return _user_read(target)


# ---------------------------------------------------------------------
# 角色管理（仅 superadmin）
# ---------------------------------------------------------------------
@router.patch(
    "/users/{user_id}/role",
    response_model=UserAdminRead,
    summary="设置用户角色（仅超级管理员）",
)
async def set_user_role(
    user_id: uuid.UUID,
    payload: RoleUpdate,
    admin: User = Depends(current_superadmin),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
):
    """把用户的角色改成 `payload.role`：不能改自己、不能改已封禁账号、不能降级最后一个 superadmin。
    「最后一个超管」用一条带子查询的 UPDATE 守卫，先 count 再写会让并发的 A、B 互降都通过；
    成功后删掉该用户全部会话，否则旧 token 还能用等于权限变更要等下次登录才生效。
    """
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="不能修改自己的角色")

    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if not target.is_active:
        raise HTTPException(status_code=400, detail="该账号已被封禁，请先解封再修改角色")

    new_role = Role.parse(payload.role)
    old_role = target.role_level
    if new_role == old_role:
        # 幂等：重复提交同一个角色不算错误，但也不必写库与踢会话
        return _user_read(target)

    if old_role >= Role.SUPERADMIN > new_role:
        # 守卫语句本身是原子的，但 PG 的 READ COMMITTED 下子查询用语句级快照、且两条 UPDATE
        # 锁的是不同行：A、B 同时降对方时，彼此都不阻塞、都看到 count=2，于是双双成功。
        # 先用一把事务级 advisory lock 把「降级超管」串行化；锁在事务结束（含回滚）时自动放。
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('admin:superadmin-role'))"))
        # 计数与写入同一条 UPDATE：锁只解决并发窗口，不替代 WHERE 里的最后一道守卫。
        remaining_superadmins = (
            select(func.count()).select_from(User).where(User.role == Role.SUPERADMIN.value_str).scalar_subquery()
        )
        statement = (
            update(User)
            .where(
                User.__table__.c.id == user_id,
                User.role == Role.SUPERADMIN.value_str,
                remaining_superadmins > 1,
            )
            .values(**role_assignment(new_role))
            .execution_options(synchronize_session=False)
        )
        result = await session.execute(statement)
        # 不用 `assert isinstance(result, CursorResult)`：它在 `python -O` 下会被剥掉，
        # 而 DML 的返回类型本来就不该是路由逻辑的断言对象（驱动换实现就 500）。
        if getattr(result, "rowcount", 0) == 0:
            await session.rollback()
            raise HTTPException(status_code=400, detail="不能降级最后一个超级管理员，后台将无人可管")
    else:
        apply_role(target, new_role)
    await session.commit()
    # commit 后对象已过期，刷一次再序列化；不重新查库是因为同一 session 里就是刚写的行
    await session.refresh(target)

    # 权限变更立即生效：删掉旧会话，对方下次请求即 401，重新登录后拿到新角色
    removed = await delete_user_access_tokens(target.id)
    logger.info(
        "角色变更: id=%s %s -> %s by=%s 已失效会话=%d",
        target.id,
        old_role.name.lower(),
        new_role.name.lower(),
        admin.id,
        removed,
    )
    # 只记字段名 role，不记新旧角色值（与文本日志同一契约）；同角色幂等早返回不写审计（没有发生变更）。
    await admin_audit.record_admin_audit(admin.id, admin.email, "user.role", "user", user_id, ["role"])
    return _user_read(target)


# ---------------------------------------------------------------------
# 用户生命周期（建号 / 删号 / 重置链接签发）
# ---------------------------------------------------------------------
@router.post(
    "/users",
    response_model=UserAdminRead,
    status_code=status.HTTP_201_CREATED,
    summary="管理员建号（仅超级管理员）",
)
async def create_user(
    payload: AdminUserCreate,
    request: Request,
    admin: User = Depends(current_superadmin),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
    user_manager: UserManager = Depends(get_user_manager),  # noqa: B008
):
    """以指定角色新建账号；守卫与 `set_user_role` 同级（superadmin）。

    定级依据：建号时选定 role 等于「一次性完成注册 + 授角色」，与改角色是同一类授信动作，
    故与改角色同级，而不是停在 router 的 `current_admin`。`superadmin` 不可经 HTTP 授予
    （`AdminUserCreate.role` 的 `Literal` 与 `RoleUpdate` 同一条红线，最高档只能走
    `scripts/seed_admin.py`），因此这里不存在「超管建超管」的既有例外：新角色等级必须
    严格低于操作者，超管最多建到 admin。函数内再显式判一次 operator 等级是纵深防御，
    也让直调单测能断言该守卫（`_require_config_authority` 同一先例）。
    邮箱冲突回 409（与模型创建重复的既有口径）：注册的 202 是为防匿名枚举，管理员端
    本就能看全量用户列表，不需要这层遮挡；密码不合规回 400 并带 `validate_password` 的
    具体原因（与注册的 `REGISTER_INVALID_PASSWORD` 同一信息，只是没有机器码前缀——
    管理界面直接把 detail 显示给管理员）。
    """
    if admin.role_level < Role.SUPERADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="需要超级管理员权限（只有超级管理员可以创建用户）",
        )
    new_role = Role.parse(payload.role)
    if new_role >= admin.role_level:
        raise HTTPException(status_code=400, detail="不能创建与自身等级相同或更高的账号")

    try:
        # safe=True：只收 email/password，is_active/is_superuser/is_verified 不接受请求值；
        # 角色在落库后经 apply_role 单点写入（与改角色同一入口），密码哈希走 UserManager
        # 的 PasswordHelper（与注册/登录同一套 Argon2）。
        created = await user_manager.create(
            UserCreate(email=payload.email, password=payload.password),
            safe=True,
            request=request,
        )
    except UserAlreadyExists:
        raise HTTPException(status_code=409, detail="该邮箱已被注册") from None
    except InvalidPasswordException as exc:
        raise HTTPException(status_code=400, detail=f"密码不合规：{exc.reason}") from None

    apply_role(created, new_role)
    await session.commit()
    await session.refresh(created)
    # 审计只记字段名：password 在列里只说明凭据被设置过，值本身从不经过审计（provider 的 api_key 同一契约）。
    await admin_audit.record_admin_audit(
        admin.id,
        admin.email,
        "user.create",
        "user",
        created.id,
        ["email", "password", "role"],
    )
    return _user_read(created)


@router.delete(
    "/users/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除用户（仅超级管理员可删同级，见守卫说明）",
)
async def delete_user(
    user_id: uuid.UUID,
    admin: User = Depends(current_admin),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> Response:
    """删除用户行并靠既有外键级联清掉其全部关联数据（不可逆，不做软删除）。

    守卫与封禁对称，但多一条与改角色同源的例外：不能删自己、不能删同级或更高级；
    唯一例外是超管删另一个超管——前提是库里不止一个超管（删完仍有人可管）。
    「最后一个超管」与降级守卫共用同一把事务级 advisory lock 和同一条带子查询的
    原子语句（`remaining > 1`），共用锁是因为守的是同一个不变量：两条路径各拿
    不同锁时，并发「降级 A + 删除 B」仍能双双通过计数守卫，后台从此无人可管。

    流程顺序：先回收沙箱机器（失败只告警，如封禁先例）→ 在删行前捕获附件对象键
    （行删后键即失联）→ 删 user 行（`accesstoken` / `sync_counter` / `conversation`
    / `message` / `attachment` / `usage_ledger` / `tool_audit` / `sandbox_lease` /
    `sandbox_command` 均有 ON DELETE CASCADE，`admin_audit.actor` 是 SET NULL，
    删行后历史审计仍保留 actor_email 快照）→ 尽力删附件对象（逐条删、失败只记日志
    留孤儿对象，与孤儿附件回收同一取舍）→ 再撤一次该用户会话（级联其实已删光，
    这次是显式兜底，保证调用方的顺序契约直观可读）→ 落审计。
    沙箱产物对象（`{prefix}/{user_id}/{lease_id}/…`）本批**不删**：对象存储接口
    （`ObjectStore` 协议）没有列举/前缀删除，逐键删除又删不干净（tar 与清单是两个
    键）；决策是记一条 warning 后留待存储桶生命周期规则清理（回收批在做），
    不在本端点发明前缀删除。
    """
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="不能删除当前登录的管理员账号")

    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="用户不存在")

    peer_superadmin = admin.role_level >= Role.SUPERADMIN and target.role_level >= Role.SUPERADMIN
    if target.role_level >= admin.role_level and not peer_superadmin:
        raise HTTPException(
            status_code=400,
            detail=("不能删除超级管理员" if target.role_level >= Role.SUPERADMIN else "不能删除同级管理员"),
        )

    # 机器必须先于账号失效：否则被改过的客户端在删行窗口里仍能驱动旧租约。
    try:
        from app.services.sandbox.reaper import destroy_leases_for_user

        destroyed = await destroy_leases_for_user(target.id)
        if destroyed:
            logger.info("删除用户前回收沙箱: id=%s 已回收执行环境=%d", target.id, destroyed)
    except Exception:  # noqa: BLE001 - 不影响删除结果，与封禁同一取舍
        logger.warning("删除用户前回收沙箱失败: id=%s", target.id, exc_info=True)

    attachment_keys = list(
        (await session.scalars(select(Attachment.storage_key).where(Attachment.user_id == user_id))).all()
    )
    logger.warning(
        "删除用户: 沙箱产物对象不随行删除（对象存储无前缀删除接口，留待存储桶生命周期清理）: id=%s",
        user_id,
    )

    if peer_superadmin:
        # 与 set_user_role 降级守卫同一把锁、同一原子语义，理由见 docstring。
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('admin:superadmin-role'))"))
        remaining_superadmins = (
            select(func.count()).select_from(User).where(User.role == Role.SUPERADMIN.value_str).scalar_subquery()
        )
        statement = delete(User).where(
            User.__table__.c.id == user_id,
            User.role == Role.SUPERADMIN.value_str,
            remaining_superadmins > 1,
        )
        result = await session.execute(statement)
        if getattr(result, "rowcount", 0) == 0:
            await session.rollback()
            raise HTTPException(status_code=400, detail="不能删除最后一个超级管理员，后台将无人可管")
    else:
        await session.delete(target)
    await session.commit()

    # 附件对象：行已删（键从上面捕获的列表来），逐条尽力删除；失败只记日志。
    if attachment_keys:
        store = None
        try:
            from app.services.storage import get_object_store

            store = get_object_store()
        except Exception:  # noqa: BLE001 - 对象删除是尽力而为，配置缺失不回滚已成功的删行
            logger.warning("删除用户取对象存储失败，附件对象成为孤儿: id=%s", user_id, exc_info=True)
        if store is not None:
            for key in attachment_keys:
                try:
                    await store.delete(key)
                except Exception:  # noqa: BLE001 - 逐条隔离：一个键失败不该跳过其余键
                    logger.warning("删除附件对象失败（对象成为孤儿）: key=%s", key, exc_info=True)

    removed = await delete_user_access_tokens(user_id)
    logger.info(
        "删除用户: id=%s by=%s 附件对象=%d 已失效会话=%d",
        user_id,
        admin.id,
        len(attachment_keys),
        removed,
    )
    # actor 快照保留在审计行里；target_id 记被删用户 id，changed_fields 为空（删除不改字段）。
    await admin_audit.record_admin_audit(admin.id, admin.email, "user.delete", "user", user_id, [])
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/users/{user_id}/reset-link",
    response_model=PasswordResetLinkRead,
    summary="签发密码重置链接（一次性令牌）",
)
async def issue_password_reset_link(
    user_id: uuid.UUID,
    request: Request,
    admin: User = Depends(current_admin),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
    user_manager: UserManager = Depends(get_user_manager),  # noqa: B008
):
    """为指定用户签发一次性密码重置令牌，令牌本身只在这一次响应里出现。

    守卫定在与封禁同级（而非与改角色同级）：签发重置是「日常管人」动作，不是授信——
    它不改变对方权限等级、不授予任何能力，效果等同于帮用户找回登录入口；改角色才会
    改变谁能进后台。超管本人不在此列：超管行沿既有口径不可经 HTTP 操作（前端同步
    禁用、后端对称拒绝），其密码丢失仍走运维通道 `scripts/seed_admin.py --force-reset`。

    令牌出处是框架方法，不自研签名：`BaseUserManager.forgot_password(user)` 生成 JWT
    （`AUTH_SECRET` 签名、有效期 `reset_password_token_lifetime_seconds`，框架默认 1 小时）
    后调用 `on_after_forgot_password` 钩子；本端点在请求级 manager 实例上临时接住该钩子
    取令牌（实例用完即弃，不污染类级行为）。封禁账号拒绝签发并在框架层同语义兜底
    （`forgot_password` 对 inactive 用户抛 `UserInactive`）：封禁账号改了密码也登录不了，
    签发它没有意义、还多一个可传播的凭据。
    消费前提缺口（本批不造）：框架的消费端 `reset_password` 在 manager 上存在，但产品
    没有挂任何路由、用户端也没有重置页组件，令牌目前无法经 HTTP 自助消费——管理员
    拿到后只能通过安全渠道把令牌交给用户，待后续改密入口接入后才真正可用。
    审计只记动作与目标，令牌值绝不进审计行或日志。
    """
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="不能为当前登录账号签发重置链接")

    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if target.role_level >= admin.role_level:
        raise HTTPException(
            status_code=400,
            detail=(
                "不能为超级管理员签发重置链接"
                if target.role_level >= Role.SUPERADMIN
                else "不能为同级管理员签发重置链接"
            ),
        )
    if not target.is_active:
        raise HTTPException(status_code=400, detail="该账号已被封禁，请先解封再签发重置链接")

    captured: list[str] = []

    async def _capture_token(_user: User, token: str, _request: Request | None = None) -> None:
        captured.append(token)

    user_manager.on_after_forgot_password = _capture_token  # type: ignore[method-assign]
    try:
        await user_manager.forgot_password(target, request=request)
    except UserInactive:
        raise HTTPException(status_code=400, detail="该账号已被封禁，请先解封再签发重置链接") from None
    if not captured:
        # 框架改版悄悄不再调用钩子时宁可 500 也不回空令牌冒充成功——管理员会拿着假成功
        # 去找用户，用户那边只会收到一个不存在的凭据。
        logger.error("重置令牌签发未产生令牌（框架钩子未被调用）: id=%s", user_id)
        raise HTTPException(status_code=500, detail="重置令牌签发失败，请稍后重试")

    await admin_audit.record_admin_audit(admin.id, admin.email, "user.password_reset_link", "user", user_id, [])
    return PasswordResetLinkRead(
        reset_token=captured[0],
        expires_in=int(user_manager.reset_password_token_lifetime_seconds),
    )


# ---------------------------------------------------------------------
# 用量账本汇总（全站，按月；读持久账本而非进程内计数器，口径见 services/usage_ledger.py）
# ---------------------------------------------------------------------
@router.get("/usage/summary", response_model=AdminUsageSummaryResponse, summary="全站本月 token 用量汇总")
async def usage_summary(
    month: str | None = Query(
        None,
        pattern=MONTH_PATTERN,
        description="统计窗口 YYYY-MM（UTC）；不传用当前月",
    ),
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
):
    """全站某月合计 + 按模型 / 按用户拆分。权限由 router 级 `current_admin` 守卫。

    `month` 与用户端 `/api/usage/me` 同一口径（`?month=YYYY-MM`，不传当前月 UTC；
    pattern 在入口挡成 422，服务层校验兜直接调用）。只汇总 token，不做金额换算。
    """
    try:
        start, end, label = usage_ledger.month_range(month)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    summary = await usage_ledger.summarize_admin_month(session, start, end)
    totals = summary.totals
    return AdminUsageSummaryResponse(
        month=label,
        prompt_tokens=totals.prompt_tokens,
        completion_tokens=totals.completion_tokens,
        cache_read_tokens=totals.cache_read_tokens,
        turns=totals.turns,
        by_model=[
            ModelUsageBreakdown(
                model=item.model,
                prompt_tokens=item.prompt_tokens,
                completion_tokens=item.completion_tokens,
                cache_read_tokens=item.cache_read_tokens,
                turns=item.turns,
            )
            for item in summary.by_model
        ],
        by_user=[
            UserUsageBreakdown(
                user_id=item.user_id,
                prompt_tokens=item.prompt_tokens,
                completion_tokens=item.completion_tokens,
                cache_read_tokens=item.cache_read_tokens,
                turns=item.turns,
            )
            for item in summary.by_user
        ],
    )


# ---------------------------------------------------------------------
# 管理动作审计（admin_audit 表：成功的管理写操作双写落库，见 services/admin_audit.py）
# ---------------------------------------------------------------------
@router.get("/audit", response_model=AdminAuditPage, summary="查询管理动作审计")
async def list_admin_audit(
    action: str | None = Query(None, max_length=64, description="按动作筛选，如 user.ban、provider.create"),
    target_type: str | None = Query(
        None, max_length=64, description="按目标类型筛选，如 user、provider、system_config"
    ),
    actor_user_id: uuid.UUID | None = Query(None, description="按操作者用户 id 筛选"),  # noqa: B008
    start: datetime | None = Query(None, description="时间窗起点（该时刻起，含）"),  # noqa: B008
    end: datetime | None = Query(None, description="时间窗终点（该时刻止，不含；半开区间）"),  # noqa: B008
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
):
    """分页列出管理审计行（最新在前）。权限与本 router 其他 GET 一致：router 级 `current_admin`
    守卫（未登录 401、role < admin 403），不自升 superadmin——审计的敏感度由整组后台的
    进入门槛兜底，与提供商密钥掩码等 GET 同级。"""
    rows, total = await admin_audit.list_admin_audit(
        session,
        limit=limit,
        offset=offset,
        action=action,
        target_type=target_type,
        actor_user_id=actor_user_id,
        start=start,
        end=end,
    )
    return AdminAuditPage(
        items=[
            AdminAuditRead(
                id=row.id,
                actor_user_id=row.actor_user_id,
                actor_email=row.actor_email,
                action=row.action,
                target_type=row.target_type,
                target_id=row.target_id,
                changed_fields=list(row.changed_fields or []),
                ip=row.ip,
                created_at=row.created_at,
            )
            for row in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


# ---------------------------------------------------------------------
# 系统配置（运行期可调项：定义在代码里，值在 `app_setting`）
# ---------------------------------------------------------------------
def _config_item(spec: SettingSpec) -> SystemConfigItem:
    """服务层的 `snapshot` 直接铺成响应模型：两边字段一一对应，中间不再手抄一遍。"""
    return SystemConfigItem(**system_config_service.snapshot(spec))


def _require_spec(key: str) -> SettingSpec:
    """URL 里的 key → 注册表项。大小写不敏感：它来自环境变量名，手打小写是常态。"""
    spec = SPEC_BY_KEY.get((key or "").strip().upper())
    if spec is None:
        raise HTTPException(status_code=404, detail=f"没有名为 {key} 的系统配置项")
    return spec


#: 注册在「限流与配额」组，但 `=0` 等于关掉登录防护，与安全组同一道 superadmin 门槛：
#: `AUTH_RATE_LIMIT_PER_MINUTE=0` 关掉登录 IP 限流，`ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR=0`
#: 关掉账号登录失败计数。只按 `spec.group == "security"` 判会让这两项漏给普通 admin。
_AUTH_THROTTLE_CONFIG_KEYS = frozenset({"AUTH_RATE_LIMIT_PER_MINUTE", "ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR"})


def _require_config_authority(spec: SettingSpec, admin: User) -> None:
    """安全组与认证限流类的配置只允许 superadmin 改。

    `PERMISSION_CEILING` 是「客户端能声明的权限上界」，`AUTH_RATE_LIMIT_PER_MINUTE=0`
    会直接关掉登录限流。这些不是日常运维项，交给最低一档 admin 等于让一个被盗的后台账号
    能单方面拆掉审批闸门与暴力破解防护。文档也把上限定义为 operator 的决定。
    """
    if (spec.group == "security" or spec.key in _AUTH_THROTTLE_CONFIG_KEYS) and admin.role_level < Role.SUPERADMIN:
        raise HTTPException(status_code=403, detail="安全与权限配置仅超级管理员可修改")


@router.get("/system-config", response_model=SystemConfigCatalog, summary="列出全部系统配置")
async def list_system_config():
    """返回完整目录：分组 + 每一项的当前值、默认值、来源与说明。

    先做一次机会式刷新（15 秒 TTL）：别的实例刚改过的值打开后台就能看到，不必等本进程那轮
    30 秒的刷新循环。刷新失败不影响返回——旧值也比 500 有用。
    """
    await system_config_service.refresh_if_stale()
    return SystemConfigCatalog(
        groups=[
            SystemConfigGroup(
                key=key,
                label=label,
                description=description,
                items=[_config_item(spec) for spec in SPECS.get(key, ())],
            )
            for key, label, description in GROUP_ORDER
        ]
    )


@router.put("/system-config/{key}", response_model=SystemConfigItem, summary="修改一项系统配置")
async def update_system_config(
    key: str,
    payload: SystemConfigUpdate,
    request: Request,
    admin: User = Depends(current_admin),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
):
    """写入覆盖值：从此数据库是权威，`.env` 里的同名值只在没有覆盖值时才是初始默认。

    key 不存在回 404（「没有这扇门」，不是「参数写错了」）；值不合法回 422，`detail` 里点名是哪一项、
    为什么——后台自己拼错误文案只会变成「保存失败」，而管理员需要的是「它必须大于 0」。
    """
    spec = _require_spec(key)
    _require_config_authority(spec, admin)
    try:
        record = await system_config_service.set_value(session, spec.key, payload.value, admin.email)
    except SystemConfigError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    # 只记配置 key（字段名），绝不记新值原文：密钥类配置的原文进了可查询的审计表等于二次泄露。
    await admin_audit.record_admin_audit(
        admin.id,
        admin.email,
        "system_config.set",
        "system_config",
        spec.key,
        [spec.key],
        ip=_client_ip(request),
    )
    return SystemConfigItem(**record)


@router.delete(
    "/system-config/{key}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="恢复一项系统配置的默认值",
)
async def reset_system_config(
    key: str,
    request: Request,
    admin: User = Depends(current_admin),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> Response:
    """删掉覆盖值，这一项回到部署配置（`Settings` 的默认，可能是 `.env` 给的）给的值。

    刻意不把「删行」实现成「把默认值写回库」：写了就又多一条覆盖值，之后改代码里的默认值或改 `.env`
    都不再生效，而界面上还会一直显示「已覆盖」——真正想要的状态是「库里什么都不存」。
    """
    spec = _require_spec(key)
    _require_config_authority(spec, admin)
    await system_config_service.clear_value(session, spec.key)
    await admin_audit.record_admin_audit(
        admin.id,
        admin.email,
        "system_config.reset",
        "system_config",
        spec.key,
        [spec.key],
        ip=_client_ip(request),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------
# MCP server 连接测试（纯探测：不落库、不改 MCP_SERVERS、不触发工具重发现）
# ---------------------------------------------------------------------
#: 测试探测比启动发现更短的超时（秒）。启动发现用 `DISCOVERY_TIMEOUT_SECONDS`（5s），
#: 那是 lifespan 里跑的；这里是请求路径，叠加守卫的 DNS 解析后管理员要久等，故取更短
#: 的显式值并写在端点旁——免得日后把发现超时改大时把测试端点一起拖长。
MCP_TEST_TIMEOUT_SECONDS = 3.0

#: 响应里回的工具名上限：server 声明的工具总数仍在 `tool_count` 里，`tools` 只回前 N 个。
MCP_TEST_MAX_TOOLS = 100

#: 临时单 server 配置的专用名：只用于建 toolset 的标识，不进运行期注册表、不会成为
#: 模型可见的工具前缀（这里只取原始工具名列表）。
MCP_TEST_SERVER_NAME = "admin-test"


@router.post("/mcp/test", response_model=McpTestResult, summary="测试 MCP server 连通性")
async def test_mcp_server(
    payload: McpTestRequest,
    admin: User = Depends(current_admin),  # noqa: B008
):
    """探测一个 `url:` 型 MCP server 是否可达并列得出工具名。

    守卫与配置写入同级：整个 admin router 已挂 router 级 `current_admin`，本函数签名
    再声明同款显式依赖（同 `update_system_config` 的写法）。理由是本端点会让服务进程
    主动外连管理员给的任意 URL——对普通登录用户开放就等于任意 URL 探测器。纯探测：
    不落库、不改 `MCP_SERVERS` 配置、不触发注册表重发现。

    口径分工：地址形状不合法在 schema 层 422（stdio 型尤其明确拒绝）；目标不合法
    （出站守卫拦下）在本层 400；连通性失败（含超时）沿提供商测试连接端点的先例
    （`test_provider`）返回 200 + `ok=false`，让管理界面把原因显示在按钮旁边。
    `error` 一律是写死的类别短语，绝不回显上游响应原文、URL 中的凭据或异常栈。
    """
    # 与启动加载同一道解析：`load_server_configs` 逐条走的正是 `parse_server_spec`，这里
    # 把请求里的地址拼成一条临时 `url:` 声明复用它，不自己再写一份 URL 校验。stdio 型
    # 已在 schema 层拒绝，不会走到这里。
    try:
        parsed = mcp_client.parse_server_spec(f"url:{payload.url}")
    except ValueError:
        # 不回显 `str(exc)`：其文案带地址原文，可能含 URL 里的凭据。
        raise HTTPException(
            status_code=400,
            detail="MCP server 地址不合法，请填写以 http:// 或 https:// 开头的完整地址",
        ) from None
    config = replace(parsed, name=mcp_client.validate_server_name(MCP_TEST_SERVER_NAME))
    assert config.url is not None  # `url:` 型声明保证有 url（见 parse_server_spec）

    # 与启动时 `McpRegistry._screen_outbound` 同一道出站守卫：先于建 toolset 与取工具
    # 列表拦下元数据族等不允许的目标，命中时连列表函数都不调。
    try:
        await mcp_client.reject_unsafe_target(config.url)
    except mcp_client.UnsafeOutboundTargetError:
        raise HTTPException(status_code=400, detail="出站地址被拒绝：目标指向不允许的地址") from None

    try:
        binding = mcp_client.build_toolset(config)
    except Exception as exc:  # noqa: BLE001 - 构造失败多半是守卫未覆盖的畸形地址，按地址不合法回 400
        logger.warning("MCP 连接测试构造失败（%s）", type(exc).__name__)
        raise HTTPException(
            status_code=400,
            detail="MCP server 地址不合法，请填写以 http:// 或 https:// 开头的完整地址",
        ) from None

    try:
        discovered = await asyncio.wait_for(
            mcp_client._list_server_tools(binding.raw), timeout=MCP_TEST_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        logger.warning("MCP 连接测试超时（%ss）", MCP_TEST_TIMEOUT_SECONDS)
        return McpTestResult(ok=False, error="连接超时")
    except Exception as exc:  # noqa: BLE001 - 任何上游失败都只译成类别短语，不回显原文
        # 只记异常类型：异常原文可能带 URL 与凭据，进响应或日志都多一分泄露面。
        logger.warning("MCP 连接测试失败（%s）", type(exc).__name__)
        return McpTestResult(ok=False, error="连接失败")

    names = [name for name, _description in discovered]
    return McpTestResult(ok=True, tool_count=len(names), tools=names[:MCP_TEST_MAX_TOOLS])


# ---------------------------------------------------------------------
# MCP 工具重发现（按当前 MCP_SERVERS 重新发现并原子替换注册表；不重启进程）
# ---------------------------------------------------------------------


@router.post("/mcp/rediscover", response_model=McpRediscoverResult, summary="重发现 MCP 工具")
async def rediscover_mcp_servers(
    admin: User = Depends(current_admin),  # noqa: B008
):
    """按当前 `MCP_SERVERS` 配置重新发现全部 server 的工具，并替换进程内的注册表。

    守卫与 `POST /api/admin/mcp/test` 同级（整个 admin router 已挂 `current_admin`，
    本函数签名再显式声明同款依赖）。重发现本身在工具层（`mcp_client.rediscover_mcp_tools`）：
    先在候选注册表上发现完才单次赋值换代，配置解析失败/总超时（30s）保留旧注册表，
    部分 server 连不上则换上其余 server 的结果并在 `servers` 里逐项报类别短语。
    已有一次在发现时不排队，返回 `in_progress=true`。预期失败沿测试端点先例返回
    HTTP 200 + `ok=false`，错误一律是类别短语的拼装，不回显上游原文或 URL 凭据。

    本进程内通过系统配置后台改 `MCP_SERVERS` 时，`system_config_service` 已会后台自动
    触发同一条路径；这个端点是给手动补触发（及其它进程）用的——跨进程的配置传播仍需
    在每个进程上调一次本端点或重启，刷新循环只同步配置值本身、不同步工具集。
    """
    result = await mcp_client.rediscover_mcp_tools()
    return McpRediscoverResult(
        ok=result.ok,
        servers=[
            McpRediscoverServerResult(
                name=server.name,
                ok=server.ok,
                tool_count=server.tool_count,
                error=server.error,
            )
            for server in result.servers
        ],
        tool_count=result.tool_count,
        errors=result.errors,
        in_progress=result.in_progress,
        installed=result.installed,
    )
