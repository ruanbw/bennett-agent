"""用户相关的请求/响应模型：复用 fastapi-users 基类，邮箱与密码校验交给框架。
`role` 只加在 `UserRead` 上，注册请求绝不接受它；注册走 `safe=True` 的 `create_update_dict()`，
它排除 is_active/is_superuser/is_verified，客户端无法自封管理员（回归锁 `tests/test_user_create.py`）。
"""

import uuid

from fastapi_users import schemas
from pydantic import BaseModel, Field

from app.roles import ROLE_USER


class UserRead(schemas.BaseUser[uuid.UUID]):
    """对外返回的用户信息。不含密码哈希。"""

    #: 角色字符串（`user` / `admin` / `superadmin`），见 `app/roles.py`；默认值让直接构造的调用点不必补字段。
    role: str = Field(default=ROLE_USER, description="角色：user / admin / superadmin")
    #: 两步验证是否已启用（true 才会在登录第二步要求验证码）。只回布尔位：secret 本身绝不进任何响应，
    #: 否则拿到 `/me` 响应就能离线生成验证码。默认值让不带该列的替身用户对象也能构造本模型。
    totp_enabled: bool = Field(default=False, description="是否已启用 TOTP 两步验证")


class UserCreate(schemas.BaseUserCreate):
    """注册入参：`email` + `password`，刻意不含 `role`（见模块文档）。
    基类的 is_active / is_superuser / is_verified 由 `safe=True` 的 `create_update_dict()` 在落库前排除。
    """


class UserUpdate(schemas.BaseUserUpdate):
    """管理侧更新入参（目前只用于种子脚本重置密码），调用点只传 `password`。
    保留独立类型而非裸 dict：`UserManager.update()` 的 `validate_password` 才与线上登录走同一条路。
    """


class PasswordChangeRequest(BaseModel):
    """改密入参，不带 user_id：改的永远是当前会话对应的账号（接受它等于让「改别人密码」变成一个参数）。
    长度下限只在 `UserManager.validate_password` 里校验一次，这里只挡空串，避免两处规则分叉。
    """

    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


class PasswordResetRequest(BaseModel):
    """重置密码入参：管理员签发的重置令牌 + 新密码，不带 user_id / 邮箱。

    消费的账号由令牌本身决定（框架从 JWT 的 `sub` 取用户）：接受客户端指定身份
    等于让端点变成「替任意账号试令牌」。令牌是 `forgot_password` 签发的 JWT
    （三段式，正常几百字符），上限只挡异常体积的输入；密码强度不在这里判——与
    注册/改密同一口径，只在 `UserManager.validate_password` 里校验一次（框架的
    `reset_password` 经 `_update` 调它），这里只挡空串与超长，避免两处规则分叉。
    """

    token: str = Field(min_length=1, max_length=2048)
    password: str = Field(min_length=1, max_length=128)


class MfaSetupResponse(BaseModel):
    """`POST /api/auth/mfa/setup` 的响应：本次生成的待确认 secret 与 otpauth URI。

    secret 明文只在这一次响应里出现（前端拿去展示手动输入码与 otpauth URI），之后只存在于
    服务端加密列里，前端不得持久化它。此时 secret 已以未启用态落库，confirm 通过才真正启用。
    """

    secret: str = Field(description="TOTP secret（Base32），供用户在验证器 App 里手动输入")
    otpauth_uri: str = Field(description="otpauth:// URI，可交给验证器 App 扫码/导入（本批前端只展示文本）")


class MfaConfirmRequest(BaseModel):
    """启用确认入参：只带六位验证码，账号永远是会话 cookie 对应的那个（与改密/step-up 同理）。"""

    code: str = Field(min_length=1, max_length=16)


class MfaVerifyRequest(BaseModel):
    """登录第二步入参：半程令牌（登录第一步响应回的 `mfa_token`）+ 六位验证码。

    令牌上限只挡异常体积的输入；令牌本身是三段式 JWT（几百字符），验证码长度上限同 confirm。
    不带邮箱/密码：身份已由第一步在服务端认定，令牌的 `sub` 决定是哪个账号。
    """

    mfa_token: str = Field(min_length=1, max_length=2048)
    code: str = Field(min_length=1, max_length=16)


class MfaDisableRequest(BaseModel):
    """关闭两步验证入参：当前密码 + 六位验证码，双因子都对才关（关 MFA 是高敏动作，见端点注释）。"""

    password: str = Field(min_length=1, max_length=128)
    code: str = Field(min_length=1, max_length=16)


class MfaRequiredResponse(BaseModel):
    """登录第一步命中已启用 TOTP 时的响应形状（定版）：不发 cookie，只回半程信号。

    与正常登录的 204 空响应严格分开：拿到这个形状就表示「密码对了，但还没登录」，
    客户端应在同一页切到验证码步骤，凭 `mfa_token` + 验证码调 `POST /api/auth/mfa/verify`。
    """

    mfa_required: bool = Field(description="恒为 true：本次登录需要走第二步验证码")
    mfa_token: str = Field(description="短期半程令牌（JWT，aud=bennett:mfa-login），只用于第二步")


class StepUpRequest(BaseModel):
    """step-up 再认证入参：只带当前密码，不带 user_id / 邮箱。

    认证对象永远是会话 cookie 对应的账号（与改密同理：接受客户端指定身份等于
    让端点变成「替任意账号试密码」）。长度上限与改密同为 128：同一口令要在两处
    都能输入，且超长输入是对 Argon2 的免费放大量。
    """

    password: str = Field(min_length=1, max_length=128)
