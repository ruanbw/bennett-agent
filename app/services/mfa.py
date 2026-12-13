"""TOTP 两步验证（MFA）：secret 生成/校验与登录半程令牌。

两列语义（`user.totp_secret` + `user.totp_enabled`，见 `app/db/models/user.py`）：
- `(NULL, false)`：未启用、或已关闭后清掉；
- `(secret, false)`：setup 已生成待确认的 secret，还没通过 confirm——不设防，不要求验证码；
- `(secret, true)`：已启用，登录必须走第二步。
单列语义表达不了「待确认」中间态（secret 非空既可能是待确认也可能是已启用），故两列。

secret 落库走 `EncryptedText` 列类型（与提供商 API Key 同一加密原语）：业务代码拿到的永远是
解密后明文，解不开时该列类型返回 None（见 `app/db/base.py` 对错误密钥的处理）。对 MFA 的
登录语义定版为 **fail-closed**：`totp_enabled=true` 但 secret 解不开（读回 None）时，第二步
一律判未通过（401），绝不因为「读不出 secret」就跳过第二步放行——那等于密钥轮换事故
顺带关掉所有人的两步验证。恢复办法见 docs/features/accounts.md「管理员重置」一节。

半程令牌与重置令牌同源同基建、不共用形状：同是 `AUTH_SECRET` 签名的 HS256 JWT（走
fastapi-users 的 `generate_jwt`/`decode_jwt`，不自研签名格式），但 `aud` 固定为本模块的
`MFA_TOKEN_AUDIENCE`，与重置令牌的 `fastapi-users:reset` 严格分离——拿重置令牌来第二步、
或拿 MFA 令牌去重置密码，`aud` 校验都直接拒（有用例锁住）。令牌里只带 `sub`（用户 id）
与 `aud`/`exp`：它回答的只是「密码这一步刚刚通过」，本身不含任何登录态，
绝不进 cookie、绝不写 Redis（与已登录态的 step-up grant 是两种完全不同的状态，别混用）。

TOTP 算法本身不自研：生成、时间窗（30 秒步长 ±1 窗）、provisioning URI 全交给 pyotp。
"""

from __future__ import annotations

import logging
import uuid

import jwt
import pyotp
from fastapi_users.jwt import decode_jwt, generate_jwt
from pyotp.totp import TOTP

from app.config import settings

logger = logging.getLogger(__name__)

#: 半程令牌的 audience（用途 claim）。与重置令牌的 `fastapi-users:reset` 分离，混用在解码层就拒。
MFA_TOKEN_AUDIENCE = "bennett:mfa-login"

#: otpauth URI 里的发行方名：验证器 App 的条目名，用户在 App 里看到的就是它。
MFA_ISSUER = "Bennett Agent"

#: 验证码窗口容忍：pyotp 的 `valid_window=1` = 允许前后各一步（共 90 秒），覆盖时钟漂移，
#: 与主流验证器 App 的默认容忍一致，不再放大。
TOTP_VALID_WINDOW = 1


def _ttl_seconds() -> int:
    """半程令牌 TTL（秒）；下限 1 与 step-up 同口径，是 JWT 数值时间的硬约束而非产品取值。"""
    return max(int(settings.auth_mfa_token_ttl_seconds), 1)


def issue_mfa_token(user_id: uuid.UUID | str) -> str:
    """登录第一步通过、且账号已启用 TOTP 时签发半程令牌（`sub` + `aud` + `exp`）。

    只在端点层调用：签发本身不落任何状态，校验全靠签名+过期+`aud`，所以不需要 Redis，
    也没有「撤销半程令牌」的概念——作废它等于等它过期（默认 300 秒）。
    """
    return generate_jwt(
        {"sub": str(user_id), "aud": MFA_TOKEN_AUDIENCE},
        settings.auth_secret,
        _ttl_seconds(),
    )


def decode_mfa_token(token: str) -> uuid.UUID | None:
    """验半程令牌的签名/过期/`aud`，回用户 id；任何失败都回 None（调用方统一回 401）。

    不区分失败原因：签名错、过期、`aud` 不对（重置令牌混用）、缺 `sub`、空串——对攻击者全是
    同一个「没通过」，区分只会多给一条可观测信号。`jwt.PyJWTError` 是 PyJWT 的全部校验错误
    （签名、过期、格式），一并接住，与框架 `reset_password` 解码失败的接法同形。
    """
    try:
        data = decode_jwt(token, settings.auth_secret, [MFA_TOKEN_AUDIENCE])
    except jwt.PyJWTError:
        return None
    sub = data.get("sub")
    if not sub:
        return None
    try:
        return uuid.UUID(str(sub))
    except ValueError:
        return None


def clean_totp_code(code: str) -> str:
    """验证码归一化：去掉空白与连字符（用户常从 App 复制带空格的形状粘贴）。

    只做这一件清洗，不在此判长度/纯数字：判错与判对都交给 pyotp 的 `verify`（非六位数字自然
    不匹配），端点层若先判一道格式，只会多一层与库规则分叉的口径。
    """
    return "".join(ch for ch in code if not ch.isspace() and ch != "-")


def generate_totp_secret() -> str:
    """生成一个新的 TOTP secret（Base32）。每次 setup 都换新值，旧待确认值随之作废。"""
    return pyotp.random_base32()


def provisioning_uri(secret: str, *, email: str) -> str:
    """验证器导入 URI（`otpauth://totp/...`）。secret 在 URI 里是明文参数——这一次响应内可见，
    落库的仍是同一 secret 的密文；URI 本身不落库、不进日志。
    """
    return TOTP(secret).provisioning_uri(name=email, issuer_name=MFA_ISSUER)


def verify_totp_code(secret: str | None, code: str) -> bool:
    """验证码校验：secret 为空（含解不开密文时 `EncryptedText` 回的 None）直接判失败（fail-closed）。

    `valid_window=1` 是 pyotp 的窗口容忍（±1 步）。验证码错、格式怪、secret 损坏都只回 False，
    不抛错：调用方统一翻译成各自端点的失败响应，异常细节不进响应体。
    """
    if not secret:
        return False
    try:
        return bool(TOTP(secret).verify(clean_totp_code(code), valid_window=TOTP_VALID_WINDOW))
    except Exception:  # noqa: BLE001 - secret 损坏（非 Base32）时 pyotp 可能抛错，校验失败即 False，不冒泡成 500
        logger.warning("TOTP secret 无法校验验证码（secret 形状损坏，按未通过处理）")
        return False


def mfa_is_enabled(user: object) -> bool:
    """账号是否要求登录第二步：只看 `totp_enabled` 位。

    secret 解不开（读回 None）时仍返回 True：第二步照样要走，只是走不过（fail-closed）。
    替身用户对象没有该属性时按未启用——既有测试的假用户与存量行的口径一致。
    另注意未启用态的 `(secret, false)` 待确认 secret 不触发第二步：是否启用只认这一位。
    """
    return bool(getattr(user, "totp_enabled", False))
