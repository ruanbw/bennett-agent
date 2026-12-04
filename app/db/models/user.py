"""用户与会话表：`role` 是唯一权限判据，会话 token 只存摘要。"""

import base64
import hashlib

from fastapi_users.db import SQLAlchemyBaseUserTableUUID
from fastapi_users_db_sqlalchemy.access_token import (
    SQLAlchemyAccessTokenDatabase,
    SQLAlchemyBaseAccessTokenTableUUID,
)
from sqlalchemy import String, delete
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, enum_check
from app.db.session_cache import (
    _session_cache_delete,
    _session_cache_get,
    _session_cache_is_revoked,
    _session_cache_set,
)
from app.roles import ALL_ROLES, ROLE_USER, Role


class User(SQLAlchemyBaseUserTableUUID, Base):
    """用户表：fastapi-users 的标准列加上本项目的 `role`。

    `role` 是唯一权限判据（见 `app/roles.py`），只能由管理后台授予；`is_superuser` 只是它的
    派生镜像、由 `apply_role()` 单点写入，鉴权绝不读它，否则同一个问题会有两个答案。
    """

    __table_args__ = (
        # 取值直接取 `app.roles.ALL_ROLES`：这是三档权限的唯一事实来源，CHECK 只是把
        # 「手工改库写错字符串」从「静默降级为 USER」变成一条立即失败。
        enum_check("role", ALL_ROLES, name="ck_user_role"),
    )

    #: 存成小写字符串而非 Enum：加档位只改 sql/init.sql，不必在 PG 维护类型。取值见 `app/roles.py`。
    role: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=ROLE_USER,
        server_default=ROLE_USER,
    )

    @property
    def role_level(self) -> Role:
        """解析后的角色等级。非法值时降级为 USER（见 `Role.parse`）。"""
        return Role.parse(self.role)


class AccessToken(SQLAlchemyBaseAccessTokenTableUUID, Base):
    """会话表：`token` / `user_id` / `created_at`；`user_id` 级联，删用户即清会话行。

    `token` 存的是 SHA-256 的 base64url 摘要而不是 cookie 原文，库被读也无法直接回放。
    """


def hash_access_token(token: str) -> str:
    """会话 token → 入库值（SHA-256 base64url，43 字符，正好卡进基表的 `String(43)`）。"""
    digest = hashlib.sha256(token.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class HashedAccessTokenDatabase(SQLAlchemyAccessTokenDatabase):
    """写入摘要、**只**按摘要查询，并用 Redis 做 cache-aside 热缓存。

    库是权威：撤销先删库再删缓存，进程崩溃时的缓存残留由短 TTL（默认 60s）兜住。
    但「删键」本身挡不住**迟到回填**（见下面 `get_by_token` 的第二道标记检查），所以撤销会在
    Redis 里留一个 TTL 比缓存更长的 `session_revoked:<摘要>` 标记。键是摘要而非原始 token，
    Redis 被读也拿不到可回放的令牌。

    不接受明文 token 查询：历史上的「摘要查不到就按原文再查一次」兼容分支已移除。原因是
    库里的摘要本身是 43 字符 base64url，和 `secrets.token_urlsafe()` 生成的 token 形状一致；
    只要留一条原文回退，读过库（或读过 Redis 里的键）的人把该摘要当 cookie 发来，第一步
    摘要查不中、第二步原文命中，就等于拿到全部在线会话——「只存摘要」这个设计目的被完全
    抵消（OWASP Session Management 要求服务端只保存单向校验值）。升级前写入的明文行因此
    失效，那批会话需要重新登录一次：一次重新登录远好于「读库即接管」。
    """

    async def get_by_token(self, token: str, max_age=None):  # noqa: ANN001, ANN201
        hashed = hash_access_token(token)
        # 撤销标记优先于缓存：登出/改密/踢人时先写标记再删键，所以「键还在、会话其实已经没了」
        # 这段窗口里命中缓存也必须判失败——否则撤销要等缓存 TTL（默认 60 秒）才生效。
        if await _session_cache_is_revoked(hashed):
            return None

        cached = await _session_cache_get(hashed)
        if cached is not None:
            return cached

        # 只有摘要一次查询，没有任何原文回退——理由见类 docstring：
        # 回退分支会把「库里的摘要」当成可回放的明文 token 接受。
        row = await super().get_by_token(hashed, max_age)
        if row is None:
            return None
        # 回填前**再查一次**标记：库查询是 await，这期间用户完全可能刚好登出/改密（删行 + 写标记 +
        # 删键）。少了这一次检查，本次请求会把刚被删除的会话写回 Redis，撤销于是被「复活」到一个
        # TTL（默认 60 秒）之后——这正是「登出立即生效」此前有 60 秒漏洞的原因。
        if await _session_cache_is_revoked(hashed):
            return None
        await _session_cache_set(hashed, row)
        return row

    async def delete(self, access_token) -> None:  # noqa: ANN001
        # 缓存命中的行是临时构造、不在任何会话里的实例，上游 `session.delete()` 对它
        # 会抛 InvalidRequestError（登出 500），所以统一按主键删。
        token = str(access_token.token)
        await self.session.execute(delete(self.access_token_table).where(self.access_token_table.token == token))
        await self.session.commit()
        # 先库后缓存：缓存删除失败时，TTL 到期后仍会回源到已删除的行。
        await _session_cache_delete(token)
