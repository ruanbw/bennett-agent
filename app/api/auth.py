"""认证 HTTP 接口：注册 / 登录 / 登出 / 当前用户 / 改密 / 重置密码消费 / TOTP 两步验证。

登录必须发表单编码（`username` 填邮箱 + `password`），发 JSON 直接 422；凭据错误返回 400，401 专指没有有效登录态
（MFA 第二步的 401 是「验证码/半程令牌没通过」的专用形状，见 `mfa_verify`，前端按端点路径单独处置，不当会话过期）。
没有按邮箱自助申请的忘记密码 / 邮箱验证路由：未配 SMTP，挂上却不发信比没有更糟。重置只有凭令牌消费一条路
（令牌由管理员线下转交，无邮件通道）；超管密码丢失只能 `seed_admin.py --force-reset`。
"""

import logging
from typing import Any

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import OAuth2PasswordRequestForm
from fastapi_users.exceptions import (
    InvalidPasswordException,
    InvalidResetPasswordToken,
    UserAlreadyExists,
    UserInactive,
    UserNotExists,
)
from fastapi_users.router.common import ErrorCode
from sqlalchemy.exc import IntegrityError

from app.api.rate_limit import enforce_auth_rate_limit, make_limiter, too_many
from app.config import settings
from app.db import User, delete_user_access_tokens
from app.schemas.user import (
    MfaConfirmRequest,
    MfaDisableRequest,
    MfaRequiredResponse,
    MfaSetupResponse,
    MfaVerifyRequest,
    PasswordChangeRequest,
    PasswordResetRequest,
    StepUpRequest,
    UserCreate,
    UserRead,
    UserUpdate,
)
from app.services.auth import (
    MIN_PASSWORD_LENGTH,
    UserManager,
    auth_backend,
    complete_login,
    cookie_transport,
    current_active_user,
    fastapi_users,
    get_user_manager,
)
from app.services.mfa import (
    decode_mfa_token,
    generate_totp_secret,
    issue_mfa_token,
    mfa_is_enabled,
    provisioning_uri,
    verify_totp_code,
)
from app.services.step_up import grant_step_up

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])


#: 框架自动生成的三条路由的中文说明（fastapi-users 给的是英文 summary 且没有 description）。
#: 生成的路由没有能加装饰器的函数，只能按路径改写。
_FRAMEWORK_ROUTE_TEXT: dict[str, tuple[str, str]] = {
    "/login": (
        "登录（下发会话 cookie）",
        "请求体是**表单编码**（`application/x-www-form-urlencoded`，字段 `username` / `password`），"
        "不是 JSON：这是 OAuth2 密码流的标准形状。成功返回 204 并设置 HttpOnly 会话 cookie；"
        "失败返回 400（凭据错误）。同一来源 IP 有请求频率上限。",
    ),
    "/logout": (
        "登出（删除会话记录并清除 cookie）",
        "删除服务端 `access_token` 里的那一行，因此该会话立刻失效（不是「只让客户端忘掉」）。不要求请求体，幂等。",
    ),
    "/register": (
        "注册账号（新账号的角色是普通用户）",
        f"邮箱 + 密码（至少 {MIN_PASSWORD_LENGTH} 位）。新账号的角色固定为 **普通用户**（`user`）："
        "**没有任何请求参数能指定角色**，管理员身份只能由 `scripts/seed_admin.py` 播种"
        "或由超管在后台授予。同一来源 IP 有请求频率上限。",
    ),
}


def _localize_generated_routes(auth_router: APIRouter) -> None:
    """把框架生成的英文 summary/description 换成本项目的中文说明。"""
    for route in auth_router.routes:
        text = _FRAMEWORK_ROUTE_TEXT.get(getattr(route, "path", ""))
        if text is not None:
            # fastapi 把 route 声明为 BaseRoute；这里的元素实际是 APIRoute，中文文案就挂在其上
            assert isinstance(route, APIRoute)
            route.summary, route.description = text


# POST /api/auth/login、POST /api/auth/logout
#
# 登录不用框架生成的路由：已启用 TOTP 的账号第一步必须能「验完密码不发 cookie」，
# 而框架路由在 authenticate 之后无条件走 `backend.login` 发会话，没有插入点
# （耦合面只有这三步）。所以这里只摘掉生成路由里的 /login、保留 /logout，
# 自定义登录端点（下方 `/login`）与框架逐项同形：authenticate → is_active 检查 →
# `complete_login` 发会话（`auth_backend.login` + `on_after_login`，与框架同一条路径）。
# 唯一插入点在发会话之前：启用了 MFA 就改回半程信号。未启用用户走到的仍是原来那条路。
_auth_router = fastapi_users.get_auth_router(auth_backend)
_auth_router.routes = [route for route in _auth_router.routes if getattr(route, "path", None) != "/login"]
_localize_generated_routes(_auth_router)
router.include_router(_auth_router)


@router.post(
    "/login",
    summary="登录（下发会话 cookie；已启用两步验证的账号先回半程信号）",
    description=(
        "请求体是**表单编码**（`application/x-www-form-urlencoded`，字段 `username` / `password`），"
        "不是 JSON：这是 OAuth2 密码流的标准形状。未启用两步验证时成功返回 204 并设置 HttpOnly 会话 cookie；"
        '已启用两步验证时密码正确也**不发 cookie**，改回 200 `{"mfa_required": true, "mfa_token": "..."}`，'
        "客户端凭该半程令牌 + 六位验证码调 `POST /api/auth/mfa/verify` 完成登录。"
        "失败返回 400（凭据错误）。同一来源 IP 有请求频率上限。"
    ),
    dependencies=[Depends(enforce_auth_rate_limit)],
)
async def login(
    request: Request,
    credentials: OAuth2PasswordRequestForm = Depends(),  # noqa: B008
    user_manager: UserManager = Depends(get_user_manager),  # noqa: B008
    strategy: Any = Depends(auth_backend.get_strategy),  # noqa: B008, ANN401
) -> Response:
    """登录第一步：表单密码校验；启用了 TOTP 的账号到此为止、不发会话，只回半程信号。

    与框架生成路由逐项同形（`fastapi_users/router/auth.py` 的 login 体），差别只有 MFA 分支：
    框架那条在 authenticate 后先查 `is_active`（本项目没有邮箱验证，`requires_verification`
    恒为 False，框架的未验证分支不适用、无需复刻），再 `backend.login` 发会话并发
    `on_after_login`。这里发会话统一走 `services.auth.complete_login`——第二步端点用的是
    同一个函数，两条路各写一份发 cookie 逻辑是明确禁止的（漂移一处 = MFA 登录绕过另一处）。
    MFA 分支不发 cookie、也不调 `on_after_login`（没有会话可清理）：过期会话清理发生在
    第二步真正发会话时。
    """
    user = await user_manager.authenticate(credentials)

    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ErrorCode.LOGIN_BAD_CREDENTIALS,
        )
    if mfa_is_enabled(user):
        return JSONResponse(
            content=MfaRequiredResponse(mfa_required=True, mfa_token=issue_mfa_token(user.id)).model_dump()
        )
    return await complete_login(request, user, user_manager, strategy)


async def enforce_registration_enabled() -> None:
    """注册开关：私有部署可用 `REGISTRATION_ENABLED=false` 关掉公开注册，改由种子脚本/管理员建号。"""
    if not settings.registration_enabled:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="注册功能已关闭")


# POST /api/auth/register
#
# 不用框架自带的注册路由：它邮箱已存在时返回 400，等于给了邮箱枚举接口；
# 这里新建成功与邮箱已存在都返回 202 + 空 body，前端随后用同一组凭据登录。
@router.post(
    "/register",
    status_code=status.HTTP_202_ACCEPTED,
    summary="注册账号（新账号的角色是普通用户）",
    description=(
        f"邮箱 + 密码（至少 {MIN_PASSWORD_LENGTH} 位）。新账号的角色固定为**普通用户**（`user`）："
        "**没有任何请求参数能指定角色**，管理员身份只能由 `scripts/seed_admin.py` 播种"
        "或由超管在后台授予。同一来源 IP 有请求频率上限。"
        "无论邮箱是否已存在都返回 202，避免把注册接口变成邮箱枚举器。"
    ),
    dependencies=[Depends(enforce_auth_rate_limit), Depends(enforce_registration_enabled)],
)
async def register_account(
    payload: UserCreate,
    request: Request,
    user_manager: UserManager = Depends(get_user_manager),  # noqa: B008
) -> Response:
    try:
        await user_manager.create(payload, safe=True, request=request)
    except (UserAlreadyExists, IntegrityError):
        # 时间旁路：新邮箱要走一次 Argon2（约 65ms），已存在的邮箱若直接返回，「秒回」本身就
        # 等于「这个邮箱注册过」——202 加统一文案的设计意图被这个延迟差完全抵消。
        # 所以这里补算一次哈希（同样放进线程池），两条分支的耗时才对得上。
        await anyio.to_thread.run_sync(user_manager.password_helper.hash, payload.password)
        # 不区分「已注册」与「刚创建」：两者响应完全一致
        logger.info("注册请求命中已存在邮箱（返回 202，不泄露存在性）")
    except InvalidPasswordException as exc:
        # 密码策略不是身份信息，可以如实告诉用户
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"REGISTER_INVALID_PASSWORD: {exc.reason}",
        ) from exc
    return Response(status_code=status.HTTP_202_ACCEPTED)


# POST /api/auth/reset-password
#
# 令牌消费端：没有按邮箱自助申请的公开入口（无 SMTP，发不出去的申请只会给枚举面），
# 只有管理员签发（POST /api/admin/users/{id}/reset-link）后线下转交令牌这一条闭环。
# 限流复用认证 IP 桶 `enforce_auth_rate_limit`：它按路径末段分桶，本端点的键就是
# 独立的 `reset-password` 作用域，不与 login/register 共用配额。JWT 令牌空间足够大、
# 靠猜命中的概率可忽略，但爆破面不能没有防御层——同一 IP 一分钟十次的上限与登录同级，
# 正常消费一次就够（输错新密码强度被拒后令牌未被消费，可原地重试）。
@router.post(
    "/reset-password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="重置密码（凭管理员签发的令牌）",
    description=(
        "凭管理员签发的重置令牌（`POST /api/admin/users/{id}/reset-link` 的响应）设置新密码。"
        "本部署**没有邮件通道**：管理员把令牌拼成 `<站点>/reset-password?token=...` 通过安全渠道"
        "交给用户，用户在重置页提交。本端点不提供按邮箱自助申请令牌。"
        "令牌有效期 3600 秒且一次性（指纹绑定签发时的密码哈希，密码一变即失效）。"
        "令牌无效/过期/已消费统一返回 400 `RESET_PASSWORD_BAD_TOKEN`，不区分原因；"
        "新密码不合规返回 400 `RESET_PASSWORD_INVALID_PASSWORD: <reason>`。消费成功后该账号全部会话立即失效。"
    ),
    dependencies=[Depends(enforce_auth_rate_limit)],
)
async def reset_password(
    payload: PasswordResetRequest,
    request: Request,
    user_manager: UserManager = Depends(get_user_manager),  # noqa: B008
) -> Response:
    """凭管理员签发的令牌重置密码，成功后该账号的全部会话立即失效。

    消费走框架 `BaseUserManager.reset_password(token, password, request)`：它验 JWT
    签名与过期、按 `sub` 取用户、核对指纹（绑定签发时的密码哈希，故令牌一次性）、
    拒停用账号，再经 `_update` 校验新密码强度并落库。本项目不覆盖它，原因见各分支：

    - 强度不合规（`InvalidPasswordException`）：框架在写库前校验、失败不落库也不
      消费令牌（指纹仍与旧哈希匹配），所以回 400 带 `RESET_PASSWORD_INVALID_PASSWORD: <reason>`
      后用户可用同一令牌原地重试——与注册的密码错误同口径（策略不是身份信息）。
    - 令牌无效/过期/已消费（`InvalidResetPasswordToken`）、令牌指向的用户不存在
      （`UserNotExists`，框架 `get` 抛出）、账号已封禁（`UserInactive`）：三者统一回
      400 `RESET_PASSWORD_BAD_TOKEN`，响应上不可区分，不泄露账号是否存在、是否封禁。
      封禁口径与签发端一致：签发端拒绝给封禁账号签发（`is_active=False` 时 400），
      消费端同样拒绝——封禁语义是「账号不可用」，持有令牌也不能借重置绕过封禁登录；
      若账号在签发后被封禁，解封后应重新签发而不是复用旧令牌。
    - 会话失效必须端点层显式做：框架 `reset_password` 走 `_update` 而非 `update`，
      不触发 `on_after_update`（改密靠后者删会话），所以这里显式对齐改密口径，重置
      成功后删该用户全部会话行。密码重置场景恰是「密码可能已泄露」，旧会话必须全死。
    """
    try:
        user = await user_manager.reset_password(payload.token, payload.password, request=request)
    except InvalidPasswordException as exc:
        # 与注册保持同一个错误形状（机器码前缀 + reason）：前端把 reason 直接展示给用户，
        # 令牌没有被消费（框架写库前就抛了错），用户改正强度后可原地重试。
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{ErrorCode.RESET_PASSWORD_INVALID_PASSWORD}: {exc.reason}",
        ) from exc
    except (InvalidResetPasswordToken, UserNotExists, UserInactive) as exc:
        # 统一口径：不区分「令牌过期」「用户不存在」「账号封禁」——响应可区分即是枚举信号。
        # 日志只记异常类型（运维定位用），不记令牌、密码或账号标识。
        logger.warning("密码重置被拒: reason=%s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ErrorCode.RESET_PASSWORD_BAD_TOKEN,
        ) from exc

    # 密码重置是管理员签发令牌背书的恢复通道：重置成功一并关闭两步验证。
    # 用户丢了验证器时这条通道是他唯一能自助恢复的路——只让改密码、不清 MFA 的话，
    # 他改完密码仍卡在登录第二步，不等于真把人救回来。重置本身已等于账号接管级动作
    # （改密码、旧会话全死都在这里发生），在此多清一个 TOTP 不扩大失陷面。
    # 只在确有启用位或 secret 时多写一次：从未启用 MFA 的用户走这条路逐字不变（不多一次 update）。
    # 直写 user_db 而不是 manager.update()：后者删会话的副作用上一行已显式做过，不重复。
    if mfa_is_enabled(user) or getattr(user, "totp_secret", None):
        await user_manager.user_db.update(user, {"totp_secret": None, "totp_enabled": False})
        logger.info("密码重置已一并关闭两步验证: id=%s", user.id)

    removed = await delete_user_access_tokens(user.id)
    # 普通日志一行收尾（自助面，不走管理面 admin_audit）；只记用户 id 与失效数，绝不记令牌/密码。
    logger.info("密码重置成功，已失效其全部会话: id=%s 删除=%d", user.id, removed)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


#: 改密限流桶，按账号计数（登录是 IP 桶）：挡的是拿到会话后反复试当前密码与用 Argon2 打满 CPU。
_change_password_limiter: object | None = None


def get_change_password_limiter():  # noqa: ANN201
    """取改密限流器；配额/后端变化时重建（测试改 settings 后立即生效）。"""
    global _change_password_limiter
    _change_password_limiter = make_limiter(
        _change_password_limiter,
        max(settings.change_password_rate_limit_per_minute, 1),
    )
    return _change_password_limiter


def reset_change_password_limiter() -> None:
    """清空改密计数（测试用；与 `SlidingWindowLimiter.reset` 同口径）。"""
    global _change_password_limiter
    _change_password_limiter = None


async def enforce_change_password_rate_limit(
    user: User = Depends(current_active_user),  # noqa: B008
) -> None:
    """按账号限制改密尝试次数。

    声明了 `current_active_user`，所以即使配额配成 0 提前 return，登录要求依然成立。
    """
    if settings.change_password_rate_limit_per_minute <= 0:
        return
    # 带维度前缀：与对话、同步共用 `user:{id}` 会撞同一个 Redis 键——改密配额只有 5 次/分钟，
    # 任何刚聊过天的用户都会立刻收到 429。
    allowed, retry_after = await get_change_password_limiter().acheck(f"change-password:user:{user.id}")
    if not allowed:
        raise too_many(retry_after, limit=get_change_password_limiter().limit)


@router.post(
    "/change-password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="修改当前账号密码",
    dependencies=[Depends(enforce_change_password_rate_limit)],
)
async def change_password(
    payload: PasswordChangeRequest,
    request: Request,
    user: User = Depends(current_active_user),  # noqa: B008
    user_manager: UserManager = Depends(get_user_manager),  # noqa: B008
) -> Response:
    """修改当前会话所属账号的密码，成功后该账号的全部会话（含本次）立即失效。

    必须验证当前密码：会话 cookie 可能来自别人临时用过的设备。新密码走与注册同一条校验。
    密码校验放进线程池：Argon2 约 65ms，跑在事件循环上等于让人拿改密端点打满 CPU。
    """
    # `verify_and_update` 顺带返回重算后的哈希，但本路由马上整行重写密码，不用在这落库。
    # Argon2 是 CPU 密集调用，必须放进 worker 线程，否则一次改密就能阻塞整个事件循环。
    valid, _ = await anyio.to_thread.run_sync(
        user_manager.password_helper.verify_and_update,
        payload.current_password,
        user.hashed_password,
    )
    if not valid:
        # 400 而非 401：401 会被前端的全局处理当成「会话过期」直接登出，而这里只是填错了当前密码。
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CHANGE_PASSWORD_BAD_CREDENTIALS",
        )

    if payload.current_password == payload.new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CHANGE_PASSWORD_SAME",
        )

    try:
        await user_manager.update(UserUpdate(password=payload.new_password), user, request=request)
    except InvalidPasswordException as exc:
        # 与注册保持同一个错误形状：前端把 reason 直接展示给用户
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"CHANGE_PASSWORD_INVALID: {exc.reason}",
        ) from exc

    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    # `on_after_update` 已经删掉服务端的全部会话行，客户端却还拿着那个 cookie：不清掉的话
    # 它会一直带着死令牌打 401（共享电脑上持续到 Max-Age）。属性必须与下发时逐项一致——
    # 浏览器按 name+domain+path 认定「是哪个 cookie」，对不上就删不掉（`__Host-` 前缀还要
    # 求 Secure），所以直接从 `cookie_transport` 取，不在第二个地方重新写死一遍。
    response.delete_cookie(
        cookie_transport.cookie_name,
        path=cookie_transport.cookie_path,
        domain=cookie_transport.cookie_domain,
        secure=cookie_transport.cookie_secure,
        httponly=cookie_transport.cookie_httponly,
        samesite=cookie_transport.cookie_samesite,  # type: ignore[arg-type]  # 上游声明窄于运行时赋值，构造处已用 resolved_cookie_samesite 校验
    )
    return response


def _step_up_audit_digest(user: User) -> str:
    """step-up 审计日志里的账号摘要：与登录失败日志同一口径（`UserManager._email_digest`）。

    只写摘要、不写明文邮箱，更不写密码或来源 IP：日志会轮转、抓取、进工单，
    明文凭据线索在那里没有任何正当用途。替身用户没有 `email` 时退到用户 id，
    保证审计行仍然存在、且不因为日志字段缺失让端点本身失败。
    """
    identifier = getattr(user, "email", None) or str(getattr(user, "id", ""))
    return UserManager._email_digest(identifier)


# step-up 与改密共用同一个限流桶（`enforce_change_password_rate_limit`，
# `change-password:user:{id}`，默认 5 次/分钟）：两个端点校验的是同一份当前密码，
# 分开计数等于给爆破把配额翻倍（在一个端点被限流就换另一个端点继续试），
# 共用一个桶则无论从哪条路试，同一账号的当前密码猜测总速率不变；
# Argon2 的 CPU 防护也因此只对应这一份配额。代价是两端点互相占用配额——
# 5 次/分钟本就是给「填错当前密码」留的人工重试窗口，不是正常流量。
@router.post(
    "/step-up",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="step-up 再认证（高权限键的近期凭据）",
    description=(
        "重新输入当前密码，成功后服务端在 Redis 写短时 grant（默认 5 分钟）。"
        "聊天链路每轮开始求交时凭它保留 `execute` / `manage` / `dangerous`，"
        "仍受 `PERMISSION_CEILING` 约束；无 grant 时这三键按未授予处理（工具退回逐次审批）。"
        "不签发新 cookie、不刷新会话。与改密共用账号限流桶（默认 5 次/分钟）。"
    ),
    dependencies=[Depends(enforce_change_password_rate_limit)],
)
async def step_up(
    payload: StepUpRequest,
    request: Request,
    user: User = Depends(current_active_user),  # noqa: B008
    user_manager: UserManager = Depends(get_user_manager),  # noqa: B008
) -> Response:
    """验证当前会话账号的密码并写入 step-up grant，成功 204（无响应体）。

    密码错回 401 + 与登录失败同一口径的 `LOGIN_BAD_CREDENTIALS`：已登录会话
    没理由把「当前密码错」与「账号不存在/密码错」区分开——区分它只会给枚举
    多一条可观测信号。注意与改密的 400 不同：改密 400 是为了让前端别把填错
    当前密码当成会话过期登出；step-up 的 401 由前端按「需要重新认证」处理，
    与全局的会话过期 401 分开处置（端点路径不同，前端可单独识别）。

    Redis 写不进 grant 回 503「再认证暂不可用」：假装成功会让客户端以为高权限
    已可用，而聊天求交时找不到 grant 只会继续弹审批——报错必须如实。
    """
    # 与改密同一条校验路径（`verify_and_update` 进 worker 线程，Argon2 不上事件循环）。
    # `request` 参数不使用：审计只记邮箱摘要，不记来源 IP（见 `_step_up_audit_digest`）。
    valid, _ = await anyio.to_thread.run_sync(
        user_manager.password_helper.verify_and_update,
        payload.password,
        user.hashed_password,
    )
    if not valid:
        logger.warning(
            "step-up 再认证失败: email_hash=%s reason=wrong_password",
            _step_up_audit_digest(user),
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=ErrorCode.LOGIN_BAD_CREDENTIALS,
        )

    try:
        await grant_step_up(user.id)
    except Exception:  # noqa: BLE001 - Redis 故障的统一翻译点：端点契约是 503，不是 500
        logger.warning(
            "step-up 再认证后 grant 写入失败: email_hash=%s reason=redis_unavailable",
            _step_up_audit_digest(user),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="再认证暂不可用，请稍后重试。",
        ) from None

    logger.info("step-up 再认证成功: email_hash=%s", _step_up_audit_digest(user))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------
# TOTP 两步验证（MFA）：启用（setup→confirm）/ 关闭（双因子）/ 登录第二步（verify）
#
# 管理类端点（setup/confirm/disable）都作用于已登录会话对应的账号，并与改密/step-up
# 共用账号限流桶 `enforce_change_password_rate_limit`（默认 5 次/分钟）：disable 要验当前
# 密码（Argon2 成本与猜密码面与改密同一份），分开计数等于把当前密码的猜测配额翻倍——
# 与 step-up 共用同一把桶是同一个理由。verify 是未登录的半程端点，没有账号可按，
# 挂认证 IP 桶 `enforce_auth_rate_limit`（与 reset-password 同先例，按路径末段自成分桶）。
# ---------------------------------------------------------------------


@router.post(
    "/mfa/setup",
    response_model=MfaSetupResponse,
    summary="生成新的两步验证 secret（待确认态，尚未启用）",
    description=(
        "为当前账号生成一个新的 TOTP secret，返回 secret 明文与 `otpauth://` URI 供用户扫码或手动录入。"
        "此时只是「待确认」：secret 以未启用态落库，直到 `POST /api/auth/mfa/confirm` 验过一次验证码才真正启用。"
        "重复调用会覆盖上一个待确认 secret（旧值作废）。账号已启用时拒绝并回 409，请先关闭再重设。"
    ),
    dependencies=[Depends(enforce_change_password_rate_limit)],
)
async def mfa_setup(
    request: Request,  # noqa: ARG001 - 与改密/step-up 同签名形状；审计只记邮箱摘要，不记来源
    user: User = Depends(current_active_user),  # noqa: B008
    user_manager: UserManager = Depends(get_user_manager),  # noqa: B008
) -> MfaSetupResponse:
    """生成新 secret 并以未启用态落库，返回给前端展示二维码物料（本批只展示 URI 文本）。

    语义定版：
    - 落库即写 `(secret, totp_enabled=False)`，覆盖任何上一个待确认 secret——旧待确认值
      被顶掉作废（拿它生成的验证码 confirm 必错）。这条保证用户中途放弃设置不会留下一个
      「半启用」状态：未 confirm 的账号登录行为与未启用逐字一致。
    - 已启用时不允许 setup 覆盖：那等于在不验验证码的情况下把已启用的 secret 降格成
      待确认态（未 confirm 前登录不再要求第二步），是静默降级。要改绑验证器必须先走
      disable（验密码+验证码）再重新 setup。
    - 直写 `user_db.update` 而非 `manager.update()`：后者触发 `on_after_update` 删除该用户
      全部会话（含本次），setup 不该把当前登录踢下线。
    """
    if mfa_is_enabled(user):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="MFA_ALREADY_ENABLED",
        )

    secret = generate_totp_secret()
    await user_manager.user_db.update(user, {"totp_secret": secret, "totp_enabled": False})
    logger.info("MFA setup 生成待确认 secret: email_hash=%s", _step_up_audit_digest(user))
    return MfaSetupResponse(secret=secret, otpauth_uri=provisioning_uri(secret, email=user.email))


@router.post(
    "/mfa/confirm",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="用验证码确认启用两步验证",
    description=(
        "校验用户在验证器 App 上生成的六位验证码；通过才把待确认 secret 置为启用，此后登录要走第二步。"
        "未 setup 过或已启用时拒绝；验证码错回 400 `MFA_BAD_CODE` 且不启用，可原地重试。"
    ),
    dependencies=[Depends(enforce_change_password_rate_limit)],
)
async def mfa_confirm(
    payload: MfaConfirmRequest,
    request: Request,  # noqa: ARG001 - 同 setup：审计只记邮箱摘要
    user: User = Depends(current_active_user),  # noqa: B008
    user_manager: UserManager = Depends(get_user_manager),  # noqa: B008
) -> Response:
    """验证码对了才置启用位；错码不启用、留在待确认态可重试（不消耗、不清 secret）。

    secret 取自本次会话在库里的待确认值，解不开密文时读回 None（`EncryptedText` 的口径），
    按「未 setup」拒绝——fail-closed，不因为读不出就直接启用。
    """
    if mfa_is_enabled(user):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="MFA_ALREADY_ENABLED",
        )
    secret = getattr(user, "totp_secret", None)
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="MFA_NOT_SETUP",
        )
    if not verify_totp_code(secret, payload.code):
        logger.warning("MFA confirm 验证码不对: email_hash=%s", _step_up_audit_digest(user))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="MFA_BAD_CODE",
        )

    await user_manager.user_db.update(user, {"totp_enabled": True})
    logger.info("MFA 已启用: email_hash=%s", _step_up_audit_digest(user))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/mfa/disable",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="关闭两步验证（当前密码 + 验证码双因子确认）",
    description=(
        "必须同时验对当前密码与六位验证码才可关闭，关后清掉 secret，此后登录不再要求第二步。"
        "关 MFA 是高敏动作：只持有会话 cookie 的人（或一台被解锁的设备）不该能单独把它关掉——"
        "密码错回 400 `MFA_BAD_CREDENTIALS`、验证码错回 400 `MFA_BAD_CODE`；未启用回 400 `MFA_NOT_ENABLED`。"
    ),
    dependencies=[Depends(enforce_change_password_rate_limit)],
)
async def mfa_disable(
    payload: MfaDisableRequest,
    request: Request,  # noqa: ARG001 - 同 setup：审计只记邮箱摘要
    user: User = Depends(current_active_user),  # noqa: B008
    user_manager: UserManager = Depends(get_user_manager),  # noqa: B008
) -> Response:
    """双因子确认后关闭：先验当前密码（与改密同一条 Argon2 路径、进 worker 线程），再验验证码。

    任一不对都不关、都不清 secret：密码对码错、密码错码对，两种都只回各自的 400 且状态不变。
    顺序刻意是密码在前：验证码猜测因此也要先知道密码，与「只拿到会话偷偷关 MFA」的攻击面正交。
    成功后 secret 清空、启用位归零，直写 `user_db` 不触发删会话（关闭 MFA 不该把人踢下线）。
    secret 解不开（读回 None）而启用位还在时，验证码必错、走 `MFA_BAD_CODE`——用户自己关不掉，
    只能走管理员重置恢复通道（见 docs/features/accounts.md），这正是 fail-closed 的代价面。
    """
    secret = getattr(user, "totp_secret", None)
    if not mfa_is_enabled(user) and not secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="MFA_NOT_ENABLED",
        )

    valid, _ = await anyio.to_thread.run_sync(
        user_manager.password_helper.verify_and_update,
        payload.password,
        user.hashed_password,
    )
    if not valid:
        logger.warning("MFA disable 密码不对: email_hash=%s", _step_up_audit_digest(user))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="MFA_BAD_CREDENTIALS",
        )
    if not verify_totp_code(secret, payload.code):
        logger.warning("MFA disable 验证码不对: email_hash=%s", _step_up_audit_digest(user))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="MFA_BAD_CODE",
        )

    await user_manager.user_db.update(user, {"totp_secret": None, "totp_enabled": False})
    logger.info("MFA 已关闭: email_hash=%s", _step_up_audit_digest(user))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/mfa/verify",
    summary="登录第二步：半程令牌 + 验证码换会话 cookie",
    description=(
        "凭登录第一步回的半程令牌（`mfa_token`）与六位验证码完成登录。"
        "令牌验不过（无效/过期/用途不符）或验证码错，一律回同一个 401 `LOGIN_BAD_CREDENTIALS`，不可区分。"
        "通过后走与正常登录完全同一条发会话路径下发 cookie 并回 204。同一来源 IP 有频率上限；"
        "验证码失败同时计入该账号的登录失败计数（与密码错误同一个每小时上限）。"
    ),
    dependencies=[Depends(enforce_auth_rate_limit)],
)
async def mfa_verify(
    payload: MfaVerifyRequest,
    request: Request,
    user_manager: UserManager = Depends(get_user_manager),  # noqa: B008
    strategy: Any = Depends(auth_backend.get_strategy),  # noqa: B008, ANN401
) -> Response:
    """半程登录的第二步：验令牌 → 取用户 → 验验证码 → 同一条发会话路径（`complete_login`）。

    失败统一 401 `LOGIN_BAD_CREDENTIALS`：码错、令牌失效/过期/被拿重置令牌混用、用户不存在、
    已封禁、两步验证期间被关闭，全都回同一个形状，不可区分（区分任意一种都会变成探测信号：
    攻击者先看「令牌还有效吗」再决定怎么试验证码）。401 在此处不是「会话过期」——前端按
    `notifyUnauthorized: false` 调用它（与 step-up 同理），留在验证码页原地重试，
    不触发全局退回登录页。验证码失败计入 per-account 同一失败桶（`record_mfa_failure`），
    定版与计数清零口径见该方法注释；令牌本身无效时无账号可计，靠端点的 IP 桶兜底。
    token 在窗口内可重复提交（无状态 JWT、不落 Redis 撤销表）：重放也需要同时持有同一条
    验证码，窗口（令牌 TTL 与 TOTP ±1 步）都以分钟计，本批接受这一残余面。
    """
    user_id = decode_mfa_token(payload.mfa_token)
    user: User | None = None
    if user_id is not None:
        try:
            user = await user_manager.get(user_id)
        except UserNotExists:
            user = None

    if user is None or not user.is_active or not mfa_is_enabled(user):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=ErrorCode.LOGIN_BAD_CREDENTIALS,
        )

    # 先看账号失败桶：打满后不再调用 verify_totp_code（正确验证码也按统一 401 拒）。
    await user_manager.raise_if_account_failure_limit_reached(user, status_code=status.HTTP_401_UNAUTHORIZED)

    # secret 解不开时 EncryptedText 给 None：verify_totp_code 对空 secret 直接判 False，
    # 第二步 fail-closed（统一 401），且这次失败照常计入账号桶，不因密钥事故静默放行。
    if not verify_totp_code(getattr(user, "totp_secret", None), payload.code):
        await user_manager.record_mfa_failure(user)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=ErrorCode.LOGIN_BAD_CREDENTIALS,
        )

    return await complete_login(request, user, user_manager, strategy)


@router.get("/me", response_model=UserRead, summary="获取当前登录用户")
async def read_current_user(user: User = Depends(current_active_user)) -> User:  # noqa: B008
    """前端用它判断登录态并在启动时取回用户信息；未登录返回 401。

    `role` 每次请求都从库里读出，所以升降级后刷新页面即生效，不需要重新登录。
    """
    return user
