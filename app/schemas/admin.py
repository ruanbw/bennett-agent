"""管理后台的请求/响应模型。

API key 只进不出：响应里只有掩码，编辑时留空表示不变，避免它出现在浏览器缓存/日志/截图里。
`base_url` 只接受 http(s)。更新用 `None`/缺省表示「不修改」，与 `model_service` 的哨兵语义对齐。
"""

import re
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.roles import ALL_ROLES, ROLE_USER
from app.services.model_service.limits import (
    MAX_CONTEXT_WINDOW,
    MAX_OUTPUT_TOKENS,
    MIN_CONTEXT_WINDOW,
    MIN_OUTPUT_TOKENS,
)
from app.services.model_service.presets import AUTH_STYLES

MAX_NAME_CHARS = 80
MAX_URL_CHARS = 500
MAX_API_KEY_CHARS = 1000
MAX_MODEL_ID_CHARS = 200

#: 自定义请求头（`extra_headers`）的名字白名单：字母/数字/连字符，覆盖 Azure 的 `api-key`
#: 与私有网关的 `x-project-id`，同时挡掉空格、冒号这类会让 httpx 自己抛 `InvalidHeader` 的写法。
EXTRA_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,64}$")

#: 固定请求头是配置而不是数据面：超过这个数量说明用法错了，而每一项都会进每条出站请求。
MAX_EXTRA_HEADERS = 20

#: 自定义请求头**值**的长度上限。值会原样进每条出站请求，几十 KB 的一个头既让每条请求都在抄它，
#: 也会撞上 httpx/网关自己的限制；正常网关的静态头（版本号、项目 ID）不超过几十个字符。
MAX_EXTRA_HEADER_VALUE_CHARS = 1024

#: 保留头：这些头的值由 httpx / HTTP 协议自己决定，管理员覆盖它只会让请求在**本地**就构造失败。
#: 具体后果：`Host`/`Content-Length`/`Transfer-Encoding`/`Connection`/`Expect`/`Upgrade` 由传输层
#: 逐跳生成，手填会抛 `httpx.LocalProtocolError`（例如 Content-Length 与真实 body 长度不符、
#: Transfer-Encoding 与 Content-Length 同时出现）。它是本地异常，却和「上游挂了」长得一样——
#: 脚本、同步、对话全走这套头，于是故障现象是「所有模型都不可用」，而根因在一条管理配置里。
RESERVED_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "expect",
        "upgrade",
        # 逐跳/协议协商类，同样由传输层生成
        "te",
        "trailer",
        "proxy-connection",
        "keep-alive",
    }
)

#: 控制字符（含 CR/LF/TAB 与控制台转义序列）。它能伪造一整行日志：这些名字会进 `provider_sync`
#: 的文本日志与 `admin_audit` 表（结构化审计只存字段名，字段名本身被污染同样有害）。
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _reject_control_chars(value: str) -> str:
    """拒绝名字/值里的控制字符（两端 strip 挡不住名字中间的 CR/LF）。"""
    if CONTROL_CHARS.search(value):
        raise ValueError("不能包含控制字符（含换行）")
    return value


def _validate_min_role(value: str | None) -> str | None:
    """`min_role` 必须落在 `app.roles.ALL_ROLES` 三档内：拼错的门槛若被 `Role.parse` 静默降级为
    `user`，管理员想收紧到 `admin` 就会变成全员可用且界面显示已保存——必须在入口 422。
    `None` 只对更新场景合法（表示不修改，由路由层丢弃），校验器本身放行以免三处各写一遍判空。
    """
    if value is None:
        return None
    if value not in ALL_ROLES:
        raise ValueError(f"min_role 必须是 {list(ALL_ROLES)} 之一")
    return value


def _validate_auth_style(value: str | None) -> str | None:
    """白名单来自 `presets.AUTH_STYLES`（单一真源）：拼错一个认证方式会让出站请求无凭据、上游 401。"""
    if value is None:
        return None
    if value not in AUTH_STYLES:
        raise ValueError(f"认证方式必须是 {sorted(AUTH_STYLES)} 之一")
    return value


def _validate_extra_headers(value: dict[str, str] | None) -> dict[str, str] | None:
    """自定义请求头的入口校验：名字形状、保留头、值里的 CR/LF、值长度、条数上限。

    值里带换行时 httpx 会抛 `LocalProtocolError`（变成 502），既不告诉管理员是哪个头，
    也让「上游挂了」与「配置错了」在日志里无法区分。保留头是同一类问题的另一半：
    `Host` / `Content-Length` / `Transfer-Encoding` 等由传输层生成，手填同样在**本地**就抛
    `LocalProtocolError`——而脚本、同步、对话共用这一套头，现象会变成「整个上游挂了」。
    这类配置必须在管理员点保存时就拒掉，而不是等某次对话把它抛出来。
    """
    if value is None:
        return None
    if len(value) > MAX_EXTRA_HEADERS:
        raise ValueError(f"自定义请求头最多 {MAX_EXTRA_HEADERS} 项")
    for name, header_value in value.items():
        if not EXTRA_HEADER_NAME.match(name or ""):
            raise ValueError(f"请求头名不合法：{name!r}（只允许字母、数字与连字符，1-64 位）")
        # 点名到具体的头：文案要能让管理员直接改对，而不是「有一项不合法」。
        if (name or "").strip().lower() in RESERVED_HEADERS:
            raise ValueError(
                f"请求头 {name!r} 是保留头，由 HTTP 客户端自己生成，不能自定义"
                f"（不允许：{', '.join(sorted(RESERVED_HEADERS))}）"
            )
        _reject_control_chars(header_value or "")
        if len(header_value or "") > MAX_EXTRA_HEADER_VALUE_CHARS:
            raise ValueError(f"请求头 {name!r} 的值过长：超过 {MAX_EXTRA_HEADER_VALUE_CHARS} 字符上限")
    return value


def mask_api_key(api_key: str | None) -> str | None:
    """把 API key 变成可安全展示的掩码。

    长度很短时不留任何字符：`sk-1` 没有可打码的余地，露出 2 个字符等于泄露一半。
    """
    if not api_key:
        return None
    if len(api_key) <= 8:
        return "••••"
    return f"{api_key[:3]}…{api_key[-4:]}"


class ProviderRead(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    base_url: str
    api_key_hint: str | None
    enabled: bool
    model_count: int
    #: 已启用的模型数。列表页用它判断「已启用 / 无可用模型」，前端于是不必为了这一列
    #: 对每个提供商各发一条「拉全量模型」的请求（打开后台就是 1+N 请求）。
    enabled_model_count: int = 0
    created_at: datetime
    #: 认证方式（API Key 放进哪个头），见 `model_service.presets.AUTH_STYLES`。
    auth_style: str = "bearer"
    #: 创建时使用的内置预设 key；自定义添加为 None。
    preset_key: str | None = None
    #: 固定请求头。编辑时应原样回传：换 Base URL 的凭据表态守卫要求对既有 extra_headers
    #: 给出新值或显式 {}，没有这个字段前端就无从得知要回传什么。
    extra_headers: dict[str, str] = Field(default_factory=dict)


class ProviderPresetRead(BaseModel):
    """内置厂商预设（`GET /api/admin/provider-presets`）。

    `note` 说明该厂商的模型列表能同步到哪些元数据，避免管理员对「同步完窗口还是未知」感到意外。
    """

    key: str
    name: str
    base_url: str
    auth_style: str
    api_key_url: str
    needs_api_key: bool
    note: str = ""
    #: 选择界面的分组：overseas=海外厂商 / cn=国内厂商 / local=本机网关。
    group: str = "overseas"


class ProviderCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=MAX_NAME_CHARS)
    #: 选了厂商预设时可省略（用预设地址）；自定义添加必填。
    base_url: str | None = Field(default=None, max_length=MAX_URL_CHARS)
    preset_key: str | None = Field(default=None, max_length=40)
    api_key: str | None = Field(default=None, max_length=MAX_API_KEY_CHARS)
    #: API Key 放进哪个头。不传时跟随预设/默认 `bearer`；Azure OpenAI 必须选 `api-key`
    #: （它不收 `Authorization: Bearer`，头名也不是 `x-api-key`）。
    auth_style: str | None = None
    #: 固定请求头：需要额外头（如 Azure 的私有网关头）的提供商靠它接入。
    extra_headers: dict[str, str] | None = None
    enabled: bool = True

    @model_validator(mode="after")
    def _require_base_url_or_preset(self) -> "ProviderCreate":
        if not self.preset_key and not self.base_url:
            raise ValueError("自定义提供商必须填写接口地址（或选择一个厂商预设）")
        return self

    @field_validator("name", "base_url")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("不能为空白")
        return _reject_control_chars(cleaned)

    @field_validator("base_url")
    @classmethod
    def _require_http_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.startswith(("http://", "https://")):
            raise ValueError("必须是以 http:// 或 https:// 开头的地址")
        return value.rstrip("/")

    @field_validator("api_key")
    @classmethod
    def _clean_api_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("auth_style")
    @classmethod
    def _known_auth_style(cls, value: str | None) -> str | None:
        return _validate_auth_style(value)

    @field_validator("extra_headers")
    @classmethod
    def _clean_extra_headers(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return _validate_extra_headers(value)


class ProviderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=MAX_NAME_CHARS)
    base_url: str | None = Field(default=None, min_length=1, max_length=MAX_URL_CHARS)
    #: None = 不修改；空串 = 清空；非空 = 更新。用 `model_fields_set` 区分「没传」与
    #: 「显式传 null」，路由层只把请求里真正出现的键往下传。
    api_key: str | None = Field(default=None, max_length=MAX_API_KEY_CHARS)
    auth_style: str | None = None
    #: 与 `api_key` 一样是凭据配置：传 `{}` 表示清空全部固定头，不传则保持不变。
    extra_headers: dict[str, str] | None = None
    enabled: bool | None = None

    @field_validator("name", "base_url")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("不能为空白")
        return _reject_control_chars(cleaned)

    @field_validator("auth_style")
    @classmethod
    def _known_auth_style(cls, value: str | None) -> str | None:
        return _validate_auth_style(value)

    @field_validator("extra_headers")
    @classmethod
    def _clean_extra_headers(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return _validate_extra_headers(value)

    @field_validator("base_url")
    @classmethod
    def _require_http_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.startswith(("http://", "https://")):
            raise ValueError("必须是以 http:// 或 https:// 开头的地址")
        return value.rstrip("/")


class ModelRead(BaseModel):
    id: uuid.UUID
    provider_id: uuid.UUID
    key: str
    model_id: str
    display_name: str
    description: str | None
    reasoning: bool | None
    supported_reasoning_levels: list[str]
    context_window: int | None
    max_output_tokens: int | None
    enabled: bool
    is_default: bool
    #: 谁能用这个模型：角色等级下限（`user` = 全员，默认值即存量语义；非法存量值读出时原样带出，
    #: 解析侧由 `Role.parse` 降级，不在这里假装归一，以免管理员看到的与库里存的不一样）。
    min_role: str = ROLE_USER
    #: 是否支持图片输入：`None` = 未知（不拦截带图请求），`False` = 明确不支持。
    supports_vision: bool | None = None
    #: 最近一次同步的上游原始条目；手动添加或从未同步过为 None。
    raw: dict | None = None


class ModelCreate(BaseModel):
    model_id: str = Field(..., min_length=1, max_length=MAX_MODEL_ID_CHARS)
    display_name: str | None = Field(default=None, max_length=MAX_MODEL_ID_CHARS)
    description: str | None = Field(default=None, max_length=1000)
    reasoning: bool | None = None
    supported_reasoning_levels: list[str] = Field(default_factory=list)
    #: 区间依据见 `MIN_CONTEXT_WINDOW` / `MAX_CONTEXT_WINDOW`：低于 4096 时预算上限会被固定开销
    #: 吃成 0（该模型 100% 不可用），高于 10M 会让 PG `INTEGER` 溢出成 500。
    context_window: int | None = Field(default=None, ge=MIN_CONTEXT_WINDOW, le=MAX_CONTEXT_WINDOW)
    max_output_tokens: int | None = Field(default=None, ge=MIN_OUTPUT_TOKENS, le=MAX_OUTPUT_TOKENS)
    enabled: bool = True
    is_default: bool = False
    #: 谁能用这个模型：角色等级下限，默认 `user`（全员可用，不改变存量行为）。
    #: 用 `Literal` 而不是裸 `str`：非法值在入口就 422，不被 `Role.parse` 悄悄降级。
    min_role: Literal["user", "admin", "superadmin"] = ROLE_USER  # type: ignore[assignment]
    #: 是否支持图片输入：`None` = 未知（不拦截带图请求），`False` = 明确不支持（对话预检拒绝带图）。
    supports_vision: bool | None = None

    @field_validator("min_role")
    @classmethod
    def _known_min_role(cls, value: str | None) -> str | None:
        return _validate_min_role(value)

    @field_validator("model_id")
    @classmethod
    def _strip_model_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("不能为空白")
        return cleaned


class ModelUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=MAX_MODEL_ID_CHARS)
    description: str | None = Field(default=None, max_length=1000)
    reasoning: bool | None = None
    supported_reasoning_levels: list[str] | None = None
    #: 量纲约束与 `ModelCreate` 同一套理由：低于 `MIN_CONTEXT_WINDOW` 会让该模型下每条对话都被判
    #: 超限（上限算成 0），超过 `MAX_CONTEXT_WINDOW` 会让 PG INTEGER 溢出成 500。
    context_window: int | None = Field(default=None, ge=MIN_CONTEXT_WINDOW, le=MAX_CONTEXT_WINDOW)
    max_output_tokens: int | None = Field(default=None, ge=MIN_OUTPUT_TOKENS, le=MAX_OUTPUT_TOKENS)
    #: 两个开关列都是 NOT NULL：显式 null 表示「不修改」，不是「关掉」——路由层会丢弃。
    enabled: bool | None = None
    is_default: bool | None = None
    #: 角色门槛：不传/显式 `null` = 不修改（列是 NOT NULL，没有「清空」一说）；取值必须在三档内。
    min_role: Literal["user", "admin", "superadmin"] | None = None  # type: ignore[assignment]
    #: 图片能力：不传 = 不修改，显式 `null` = 清回「未知」，`False` = 明确不支持。
    supports_vision: bool | None = None

    @field_validator("min_role")
    @classmethod
    def _known_min_role(cls, value: str | None) -> str | None:
        return _validate_min_role(value)


class ProviderSyncResult(BaseModel):
    fetched: int
    created: int
    updated: int
    #: 本次新增的模型里有几个是启用状态。同步默认不启用新模型（`enable_new=false`），
    #: 管理端据此提示「要在下方逐个打开，或用『全部启用』」——不该让管理员自己去数。
    created_enabled: int = 0


class ModelBulkUpdate(BaseModel):
    """把一个提供商下的模型整体启用/停用。"""

    enabled: bool


class ModelBulkResult(BaseModel):
    updated: int


class ProviderTestResult(BaseModel):
    ok: bool
    model_count: int
    error: str | None = None


class McpTestRequest(BaseModel):
    """`POST /api/admin/mcp/test` 的请求体：只测一个 streamable HTTP 型 MCP server。

    `McpServerConfig` 还支持 `stdio:` 本地命令，但本端点**明确不支持**：stdio 是在服务
    进程权限下执行本地程序，不是一次网络连通性探测。含糊接受会假装测过了，明确拒绝
    （schema 层 422）让管理员知道要改用 `url` 型。`extra="forbid"` 同理挡掉用
    `command` 等字段冒充 stdio 输入的写法。
    """

    model_config = ConfigDict(extra="forbid")

    url: str = Field(
        ...,
        min_length=1,
        max_length=MAX_URL_CHARS,
        description="streamable HTTP MCP server 地址（http:// 或 https:// 开头）；不支持 stdio 本地命令",
    )

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("不能为空白")
        _reject_control_chars(cleaned)
        if cleaned.lower().startswith("stdio:"):
            raise ValueError("测试端点只支持 streamable HTTP 地址（url），不支持 stdio 本地命令")
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError("必须以 http:// 或 https:// 开头的 streamable HTTP 地址；不支持 stdio 本地命令")
        return cleaned


class McpTestResult(BaseModel):
    """`POST /api/admin/mcp/test` 的响应：与 `ProviderTestResult` 同一口径。

    连接失败/超时是预期结果，端点返回 HTTP 200 + `ok=false`（见 `admin.py` 提供商测试
    端点的先例），`error` 只是管理员可读的类别短语——绝不回显上游响应原文、URL 中的
    凭据或异常栈。`tool_count` 是上游声明的工具总数；`tools` 只回前若干个名字
    （上限在端点模块的 `MCP_TEST_MAX_TOOLS`），避免一个多工具 server 把响应撑爆。
    """

    ok: bool
    tool_count: int = 0
    tools: list[str] = Field(default_factory=list)
    error: str | None = None


class McpRediscoverServerResult(BaseModel):
    """一次重发现中单个配置 server 的结果；`error` 是类别短语，不含上游原文或 URL 凭据。"""

    name: str
    ok: bool
    tool_count: int = 0
    error: str | None = None


class McpRediscoverResult(BaseModel):
    """`POST /api/admin/mcp/rediscover` 的响应（预期失败同样是 HTTP 200 + `ok=false`）。

    `ok` 表示全部配置 server 都发现成功。部分 server 连不上时 `ok=false` 但
    `installed=true`：其余 server 的新工具集已生效，失败的逐项写在 `servers`/`errors` 里。
    配置解析失败、重发现超时、已有一次正在发现（`in_progress=true`）时 `installed=false`，
    旧工具集原封不动。
    """

    ok: bool
    servers: list[McpRediscoverServerResult] = Field(default_factory=list)
    tool_count: int = 0
    errors: list[str] = Field(default_factory=list)
    in_progress: bool = False
    installed: bool = False


class UserAdminRead(BaseModel):
    id: uuid.UUID
    email: str
    is_active: bool
    is_superuser: bool
    is_verified: bool
    #: 角色字符串（`user` / `admin` / `superadmin`），前端展示角色标识与按钮禁用状态都靠它。
    role: str = ROLE_USER


class RoleUpdate(BaseModel):
    """角色变更请求。

    用 `Literal` 而不是裸 `str`：非法值必须在入口就 422，而不是被 `Role.parse` 悄悄降级成
    `user`。`superadmin` 刻意不在允许值里：最高一档只能经运维通道（`scripts/seed_admin.py`）授予。
    """

    role: Literal["user", "admin"]

    @field_validator("role")
    @classmethod
    def _known(cls, value: str) -> str:
        # Literal 已挡住非法值；显式检查让「新增中档位却忘了同步 ALL_ROLES」在这里立刻炸掉。
        if value not in ALL_ROLES:
            raise ValueError(f"必须是 {list(ALL_ROLES)} 之一")
        return value


class UserPage(BaseModel):
    items: list[UserAdminRead]
    total: int
    limit: int
    offset: int


class AdminUserCreate(BaseModel):
    """管理员建号请求。

    与 `RoleUpdate` 同一条红线：`superadmin` 不在允许值里，最高一档只能经运维通道
    （`scripts/seed_admin.py`）授予，不能通过 HTTP 互相提权。端点侧再以「新角色等级
    必须低于操作者」兜底（见 `admin.py:create_user`），这里的 `Literal` 只是入口形状。
    密码长度下限不在这里挡：`UserManager.validate_password` 是注册/改密共用的同一判据，
    在这里再写一遍上限就会分叉；只挡空串与超长（与改密入参同一理由）。
    """

    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)
    role: Literal["user", "admin"] = ROLE_USER  # type: ignore[assignment]


class PasswordResetLinkRead(BaseModel):
    """管理员签发重置链接的响应：只回一次性令牌与有效期秒数。

    令牌值只出现在这一次响应里（管理员手动转交），审计与日志只记动作、绝不记令牌值。
    本产品目前没有消费该令牌的页面/路由（见 docs/features/accounts.md 的前提缺口），
    管理员拿到令牌后需通过安全渠道交给用户，由后续改密入口消费。
    """

    reset_token: str
    expires_in: int


class AdminAuditRead(BaseModel):
    """`GET /api/admin/audit` 的一行：一次成功的管理写操作。

    `actor_email` 是落库时的快照，操作者账号被删后仍可读；`changed_fields` 只含
    字段名（如 `api_key`、`role`），绝不含值。无操作者身份的写入（环境变量引导/
    脚本）`actor_user_id`/`actor_email` 为 None。
    """

    id: int
    actor_user_id: uuid.UUID | None = None
    actor_email: str | None = None
    action: str
    target_type: str
    target_id: str | None = None
    changed_fields: list[str] = []
    ip: str | None = None
    created_at: datetime


class AdminAuditPage(BaseModel):
    items: list[AdminAuditRead]
    total: int
    limit: int
    offset: int


# ---------------------------------------------------------------------
# 系统配置（库里的覆盖值，见 `app/config/system_config.py` 与 `system_config_service`）
# ---------------------------------------------------------------------
#: 单个配置值的长度上限。MCP server 声明、逗号分隔清单是最长的一类，几个 server 也就几百字符；
#: 给到 8000 是因为密钥类（`TAVILY_API_KEY` 之类）偶有很长的令牌，而写错成长文时也该在入口挡掉。
MAX_SETTING_VALUE_CHARS = 8000


class SystemConfigUpdate(BaseModel):
    """`PUT /api/admin/system-config/{key}` 的请求体。

    `value` 一律是**文本**：布尔写 true/false、枚举写取值、清单写原文。不用
    `str | int | bool` 联合类型，是因为「保存时的类型」必须与「库里存的文本」一一对应——
    联合类型会让 `1` 与 `"1"` 两种写法都能过，而它们在枚举与整数字段上含义并不相同。
    """

    value: str = Field(
        max_length=MAX_SETTING_VALUE_CHARS,
        description="新值的文本形态（布尔 true/false，枚举写取值，密钥写明文）",
    )


class SystemConfigItem(BaseModel):
    """一项系统配置的当前状态。

    `value` 是**生效值本身**（bool/int/float 就是原生类型，其余是字符串），因为开关控件判的是
    `value === true`；`default_text` 才是给人读的字符串。密钥项的 `value` 恒为 `null`，只给
    `value_hint` 掩码——任何响应体里都不能出现明文密钥，否则它会进浏览器缓存、日志与截图。
    """

    key: str
    field: str
    label: str
    help: str
    kind: str
    choices: list[str] = []
    #: `bool` 放在 `int` 前面：pydantic 的联合类型会先尝试精确类型，顺序颠倒时 `true` 可能被吃成 1。
    value: str | bool | int | float | None = None
    #: 是否被数据库里的覆盖值接管（false = 用的是 `.env`/代码默认）。
    is_overridden: bool = False
    source: Literal["database", "default"] = "default"
    default_text: str = ""
    is_secret: bool = False
    value_hint: str | None = None
    minimum: float | None = None
    maximum: float | None = None
    #: `minimum` / `maximum` 是否为开区间（字段约束是 `gt=` / `lt=`）。
    minimum_exclusive: bool = False
    maximum_exclusive: bool = False
    risk: str = "normal"
    #: 仅 superadmin 可修改（安全与权限组、以及关掉即等于拆掉登录防护的认证限流项）。
    #: 后台据此提前禁用输入，而不是等管理员填完点保存才收到 403。
    superadmin_only: bool = False
    #: 改了要不要重启才生效（装配期读取的项为 true）。
    restart_required: bool = False
    updated_at: datetime | None = None
    updated_by: str | None = None


class SystemConfigGroup(BaseModel):
    key: str
    label: str
    description: str
    items: list[SystemConfigItem]


class SystemConfigCatalog(BaseModel):
    """`GET /api/admin/system-config` 的响应：分组顺序即后台的展示顺序。"""

    groups: list[SystemConfigGroup]
