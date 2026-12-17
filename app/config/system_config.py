"""运行期可调配置的注册表：**定义放代码，值放数据库**。

数据库里只存「覆盖值」（`app_setting` 中 `config:<ENV_KEY>` 前缀的行），默认值一律回读
`Settings.model_fields`。不在库里铺 40 行默认值，也不在注册表里再抄一份默认值：同一个默认值存两处，
迟早有一处先改——而漂移的表现是「后台显示的默认值和实际生效的值不一样」，没有任何报错，
只能靠人肉比对。

同理，`kind` 能从 `Settings` 上的注解推出来的就不写（bool/int/float/str/Literal），
数值边界也回读字段上的 `Field(ge=/gt=/le=/lt=)`。只有推不出来的（密钥、逗号分隔清单）
才在本文件里显式声明。

**为什么注册表在代码里而不是在库里**：一个配置项是不是存在、属于哪一组、改了要不要重启，
是发布物的一部分——它跟着代码走才能被 review、被测试锁住；放进库就变成「某个环境的库里
长什么样」，回滚代码后残留的键没人说得清该不该信。
"""

from __future__ import annotations

import math
import types
from dataclasses import dataclass
from typing import Any, Literal, Union, get_args, get_origin

from app.config.settings import (
    SANDBOX_EXEC_TIMEOUT_CEILING_SECONDS,
    SANDBOX_IDLE_OVER_EXEC_TIMEOUT_SECONDS,
    Settings,
)

#: 配置项的形态。`secret` 只影响落库方式（加密、响应只给掩码）与展示（`value` 恒为 null），
#: `csv` 表示「逗号/分号分隔的清单」——这类字段下游本来就按字符串解析，所以保持 str 原样传递。
SettingKind = Literal["int", "float", "bool", "enum", "str", "secret", "csv"]

#: 风险等级。`caution` 的项改错会直接影响安全或可用性，后台应当在保存前二次确认。
Risk = Literal["normal", "caution"]

#: 库里键的前缀。与 `model_registry_initialized` 这类纯粹的标记行分开：前缀让「读全部覆盖值」
#: 是一次 `LIKE 'config:%'` 前缀扫描，而不是把别的模块写进去的标记一起当成配置。
DB_KEY_PREFIX = "config:"

#: 掩码至少要能藏住一半以上：少于这个长度就只给 `*`（见 `mask_secret`）。
MASK_MIN_VISIBLE_LENGTH = 12

#: 注册在「限流与配额」组，但 `=0` 等于关掉登录防护的配置项：
#: `AUTH_RATE_LIMIT_PER_MINUTE=0` 关掉登录 IP 限流，`ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR=0`
#: 关掉账号登录失败计数。它们与「安全与权限」组同一道 superadmin 门槛——
#: 只按 `group == "security"` 判会让这两项漏给普通 admin。
SUPERADMIN_ONLY_CONFIG_KEYS = frozenset({"AUTH_RATE_LIMIT_PER_MINUTE", "ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR"})


class SystemConfigError(ValueError):
    """配置值不合法（或注册表本身写错了）。

    继承 `ValueError` 是有意的：调用方（HTTP 层）只需要按一个大类把它翻译成 422，
    不必认识「越界 / 枚举不匹配 / 不是整数」这些细分——细分在消息里说清楚就够了。
    """


class UnknownSettingKey(LookupError):
    """库里/URL 里出现了一个注册表里没有的 key（回滚后残留，或后台调错了接口）。"""


@dataclass(frozen=True, slots=True)
class SettingSpec:
    """一个可在线调整的配置项：`Settings` 上的字段 + 后台展示所需的元信息。"""

    #: 环境变量名（如 `CONTEXT_GUARD_MODE`）。同时是 DB 键的后半段与对外接口里的 key。
    key: str
    #: `Settings` 上的属性名（如 `context_guard_mode`）。由 `key` 机械推导后校验，见 `_resolve_field`。
    field: str
    group: str
    label: str
    kind: SettingKind
    choices: tuple[str, ...] = ()
    #: 数值边界只用于后台的输入提示；真正的校验回读 pydantic 的 `Field` 元数据（见 `coerce`）。
    minimum: float | None = None
    maximum: float | None = None
    #: 边界是开区间（`gt=` / `lt=`）还是闭区间（`ge=` / `le=`）。只看 `minimum == 0` 分不出
    #: 「可以填 0」与「必须大于 0」，后台的输入提示与前端口径必须跟着这一位走。
    minimum_exclusive: bool = False
    maximum_exclusive: bool = False
    risk: Risk = "normal"
    #: 是否只在进程启动时读一次（改了要重启）。判定见 `_Entry.restart_required`。
    restart_required: bool = False

    @property
    def db_key(self) -> str:
        return f"{DB_KEY_PREFIX}{self.key}"

    @property
    def is_secret(self) -> bool:
        return self.kind == "secret"

    @property
    def help(self) -> str:
        """后台的帮助文案：直接取字段的 `description`（本来就是中文，写两遍必然漂移）。"""
        return Settings.model_fields[self.field].description or ""

    @property
    def default(self) -> Any:
        return Settings.model_fields[self.field].default

    @property
    def default_text(self) -> str:
        """默认值的文本形态。后台输入框里显示的就是它，不另存一份。

        `None` 落成空串（`ENABLE_API_DOCS` 的 None 是「按环境自动」）；布尔落成小写，
        与 `coerce` 认的写法一致——显示 `False` 而只接受 `false` 是会让人试错一次的分歧。
        """
        default = self.default
        if default is None:
            return ""
        if isinstance(default, bool):
            return "true" if default else "false"
        return str(default)


@dataclass(frozen=True, slots=True)
class _Entry:
    """注册表里的一行原始声明；`field`/`kind`/`choices`/边界由构建期从 `Settings` 补齐。"""

    key: str
    label: str
    #: `None` = 按 `Settings` 上的注解推导；推导不出来的（密钥、清单）显式写。
    kind: SettingKind | None = None
    risk: Risk = "normal"
    restart_required: bool = False


#: 分组顺序即后台的展示顺序。description 说明「这一组改了会影响什么」，不是「这一组有哪些项」。
GROUP_ORDER: tuple[tuple[str, str, str], ...] = (
    (
        "model",
        "模型运行时",
        "每轮对话都会用到的参数：上游超时、备用模型、上下文预算。这几个是请求期读取的，改完对新请求立刻生效。",
    ),
    (
        "limits",
        "限流与配额",
        "限流配额与附件/请求体上限。调小会立刻开始拒绝超出部分，调大之前先确认后端真的扛得住。",
    ),
    (
        "sandbox",
        "沙箱",
        "隔离执行环境（每个用户一台机器）的容量与生命周期。上限类参数影响的是节点池容量，不是付费分级。",
    ),
    (
        "integrations",
        "外部集成",
        "联网搜索与 MCP 外部工具：密钥、server 声明与调用超时。",
    ),
    (
        "security",
        "安全与权限",
        "改错代价最大的一类：能授予客户端的权限上限、登录态时长。",
    ),
    (
        "observability",
        "日志与开关",
        "日志级别、访问日志与端点开关。这一类只在进程启动时读一次，改完必须重启才生效。",
    ),
)

#: 注册表本体。按分组排列，每条只有 key / 中文标签 + 需要显式声明的少量元信息。
_SPEC_TABLE: tuple[tuple[str, tuple[_Entry, ...]], ...] = (
    (
        "model",
        (
            _Entry("MODEL_UPSTREAM_TIMEOUT", "上游空闲超时（秒）"),
            _Entry("FALLBACK_MODEL_NAME", "备用模型"),
            _Entry("MODEL_DESCRIPTION_FIELD", "模型描述字段"),
            _Entry("ASSISTANT_NAME", "助手名称"),
            _Entry("CONTEXT_GUARD_MODE", "上下文超限策略"),
            _Entry("CONTEXT_RESERVE_TOKENS", "预留 token 数"),
            _Entry("CONTEXT_SAFETY_RATIO", "预算安全系数"),
            _Entry("CONTEXT_COMPACT_KEEP_RECENT_TURNS", "压缩保留轮次"),
            _Entry("CONTEXT_COMPACT_MESSAGE_MAX_CHARS", "单条截断字符上限"),
        ),
    ),
    (
        "limits",
        (
            _Entry("CHAT_RATE_LIMIT_PER_MINUTE", "对话限流（次/分钟）"),
            # 每轮对话开始前现读 settings，改完对新请求立刻生效，不需要重启。
            _Entry("USAGE_MONTHLY_TOKEN_BUDGET_PER_USER", "月度 token 预算（每用户）"),
            _Entry("AUTH_RATE_LIMIT_PER_MINUTE", "认证限流（次/分钟）"),
            _Entry("ACCOUNT_LOGIN_FAILURE_LIMIT_PER_HOUR", "账号登录失败上限（次/小时）"),
            _Entry("ATTACHMENT_RATE_LIMIT_PER_MINUTE", "上传限流（次/分钟）"),
            _Entry("ATTACHMENT_MAX_BYTES", "单个附件上限（字节）"),
            _Entry("ATTACHMENT_MAX_TEXT_BYTES", "单个文本附件上限（字节）"),
            _Entry("ATTACHMENT_MAX_PER_MESSAGE", "每条消息附件数"),
            _Entry("ATTACHMENT_MAX_PER_REQUEST", "单次请求附件数"),
            _Entry("ATTACHMENT_MAX_REQUEST_BYTES", "单次请求附件总字节"),
            _Entry("ATTACHMENT_MAX_TEXT_TOTAL_BYTES", "单次请求文本总字节"),
            _Entry("ATTACHMENT_MAX_TOTAL_BYTES_PER_USER", "每用户附件总字节"),
            _Entry("ATTACHMENT_MAX_FILES_PER_USER", "每用户附件条数"),
            _Entry("ATTACHMENT_ORPHAN_RETENTION_HOURS", "孤儿附件保留时长（小时）"),
            _Entry("MAX_REQUEST_BODY_BYTES", "请求体上限（字节）"),
        ),
    ),
    (
        "sandbox",
        (
            # 工具装配在 agent 装配期就完成了，关掉/打开沙箱要重新装配，所以必须重启。
            _Entry("SANDBOX_ENABLED", "启用沙箱", risk="caution", restart_required=True),
            _Entry("SANDBOX_CPU", "每机 vCPU"),
            _Entry("SANDBOX_MEMORY_MB", "每机内存（MB）"),
            _Entry("SANDBOX_IDLE_SECONDS", "空闲回收阈值（秒）"),
            _Entry("SANDBOX_HARD_TTL_SECONDS", "绝对存活上限（秒）"),
            _Entry("SANDBOX_HEARTBEAT_SECONDS", "心跳间隔（秒）"),
            _Entry("SANDBOX_MAX_PER_USER", "单用户机器数"),
            _Entry("SANDBOX_MAX_CONCURRENT", "全局并发上限"),
            _Entry("SANDBOX_EGRESS", "出站策略"),
            _Entry("SANDBOX_ARTIFACT_MAX_BYTES", "产物导出上限（字节）"),
        ),
    ),
    (
        "integrations",
        (
            _Entry("TAVILY_API_KEY", "Tavily 搜索密钥", kind="secret"),
            # MCP 声明不再只在启动时解析：本进程改值后由 system_config_service 后台自动重发现，
            # 任意进程也可调 POST /api/admin/mcp/rediscover 立即生效——故不标 restart_required。
            # 跨进程注意：刷新循环只把新值同步进 settings，工具集要在各进程手动触发或重启。
            _Entry("MCP_SERVERS", "MCP server 声明", kind="csv"),
            _Entry("MCP_TOOL_RISK_LEVELS", "MCP 工具风险等级", risk="caution", restart_required=True),
            _Entry("MCP_TOOL_TIMEOUT_SECONDS", "MCP 工具超时（秒）"),
        ),
    ),
    (
        "security",
        (
            _Entry("PERMISSION_CEILING", "权限上限", risk="caution"),
            _Entry("SESSION_LIFETIME_SECONDS", "登录态有效期（秒）", risk="caution"),
        ),
    ),
    (
        "observability",
        (
            # logging 的 handler 与级别在 `main.py` 里配一次；进程起来之后再改级别只能靠重启。
            _Entry("LOG_LEVEL", "日志级别", restart_required=True),
            _Entry("LOG_ACCESS", "访问日志", restart_required=True),
            _Entry("LOG_JSON", "JSON 日志", restart_required=True),
            # `/api/metrics` 的路由是**永远注册**的，开关在请求期判（`api/ops.py` 里关掉就回 404），
            # 所以它属于「改完立刻生效」。标 True 会让管理员为一次没有必要的重启付出代价，
            # 而这个端点是免登录的：关掉的动作必须马上成立。
            _Entry("METRICS_ENABLED", "指标端点", risk="caution"),
            # `/docs`、`/redoc`、`/openapi.json` 三条路由是在 `create_app()`（导入期）按 `docs_url=None`
            # 决定要不要挂的，进程起来之后再改这个值不会凭空长出路由。
            _Entry("ENABLE_API_DOCS", "API 文档", risk="caution", restart_required=True),
        ),
    ),
)

#: 注解 → kind，用精确类型查表。`bool` 虽然继承 `int`，但 `annotation is int` 对布尔字段是 False，
#: 所以这里不会把开关推成整数。
_KIND_BY_TYPE: dict[type, SettingKind] = {bool: "bool", int: "int", float: "float", str: "str"}

_TRUE_TEXTS = frozenset({"true", "1", "yes", "on"})
_FALSE_TEXTS = frozenset({"false", "0", "no", "off"})


def _resolve_field(key: str) -> str:
    """`ENV_KEY` → `Settings` 属性名，并确认它真的存在。

    两者是同一个东西：pydantic-settings 就是按「字段名大写」读环境变量的。所以这里推导而不是
    让表里再写一列（写两列就有写错的余地），推不出来就在导入期炸——而不是等管理员点了保存
    才发现某个 key 根本没有落到进程里。
    """
    field = key.lower()
    if field not in Settings.model_fields:
        raise SystemConfigError(
            f"系统配置注册表里的 {key} 在 Settings 上没有对应字段（推导出的属性名是 {field!r}）："
            "key 必须是大写形式的字段名。"
        )
    return field


def _unwrap_optional(annotation: Any) -> Any:
    """剥掉 `X | None`。可空与否在推导 `kind` 时是同一类值，只在「空串落成什么」上有区别。"""
    if get_origin(annotation) in (Union, types.UnionType):
        candidates = tuple(arg for arg in get_args(annotation) if arg is not type(None))
        if len(candidates) == 1:
            return candidates[0]
    return annotation


def _is_optional(field: str) -> bool:
    annotation = Settings.model_fields[field].annotation
    return annotation is not _unwrap_optional(annotation)


def _ordered_choices(field: str, declared: tuple[Any, ...]) -> tuple[str, ...]:
    """枚举取值，**默认值排第一**：后台下拉的第一项就是出厂值，管理员不必逐个去找。"""
    values = tuple(str(item) for item in declared)
    default = str(Settings.model_fields[field].default)
    if default not in values:
        return values
    return (default, *(item for item in values if item != default))


def _resolve_kind(key: str, field: str, declared: SettingKind | None) -> tuple[SettingKind, tuple[str, ...]]:
    """显式声明的 `kind` 优先，否则从注解推导；推导不出来就在导入期报错。"""
    if declared is not None:
        return declared, ()
    annotation = _unwrap_optional(Settings.model_fields[field].annotation)
    if get_origin(annotation) is Literal:
        return "enum", _ordered_choices(field, get_args(annotation))
    if not isinstance(annotation, type) or annotation not in _KIND_BY_TYPE:
        raise SystemConfigError(
            f"系统配置 {key} 的注解是 {annotation!r}，无法推导出配置形态；请在注册表里显式声明 kind（secret / csv）。"
        )
    return _KIND_BY_TYPE[annotation], ()


def _numeric_bounds(field: str) -> tuple[float | None, float | None, bool, bool]:
    """从 `Field(ge=/gt=/le=/lt=)` 取边界的**展示值**（后台的输入提示）与开闭区间。

    返回 `(minimum, maximum, minimum_exclusive, maximum_exclusive)`：开区间与闭区间在
    数值上都是「不小于 0」和「不小于 1」的差别，必须带出去，否则后台会提示可填 0、
    真正校验却按 `gt=0` 拒绝。
    """
    minimum: float | None = None
    maximum: float | None = None
    minimum_exclusive = False
    maximum_exclusive = False
    for constraint in Settings.model_fields[field].metadata:
        if (ge := getattr(constraint, "ge", None)) is not None:
            minimum = ge
        elif (gt := getattr(constraint, "gt", None)) is not None:
            minimum = gt
            minimum_exclusive = True
        if (le := getattr(constraint, "le", None)) is not None:
            maximum = le
        elif (lt := getattr(constraint, "lt", None)) is not None:
            maximum = lt
            maximum_exclusive = True
    return minimum, maximum, minimum_exclusive, maximum_exclusive


def _build_specs() -> dict[str, tuple[SettingSpec, ...]]:
    # 按 `GROUP_ORDER` 建桶而不是按 `_SPEC_TABLE`：展示顺序只有一个来源（GROUP_ORDER），
    # 后台遍历 `SPECS` 时不必再排序。
    built: dict[str, list[SettingSpec]] = {group: [] for group, _, _ in GROUP_ORDER}
    seen: dict[str, str] = {}

    for group, entries in _SPEC_TABLE:
        if group not in built:
            raise SystemConfigError(f"系统配置分组 {group!r} 不在 GROUP_ORDER 里：后台会漏掉整组。")
        for entry in entries:
            if entry.key in seen:
                raise SystemConfigError(
                    f"系统配置项 {entry.key} 重复注册（{seen[entry.key]} 与 {group}）："
                    "同一个 setting 只能有一个写入口，否则两个分组的改动会互相覆盖。"
                )
            seen[entry.key] = group
            field = _resolve_field(entry.key)
            kind, choices = _resolve_kind(entry.key, field, entry.kind)
            minimum, maximum, minimum_exclusive, maximum_exclusive = _numeric_bounds(field)
            built[group].append(
                SettingSpec(
                    key=entry.key,
                    field=field,
                    group=group,
                    label=entry.label,
                    kind=kind,
                    choices=choices,
                    minimum=minimum,
                    maximum=maximum,
                    minimum_exclusive=minimum_exclusive,
                    maximum_exclusive=maximum_exclusive,
                    risk=entry.risk,
                    restart_required=entry.restart_required,
                )
            )
    return {group: tuple(specs) for group, specs in built.items() if specs}


#: 按分组键索引的注册表（顺序与 `GROUP_ORDER` 一致，空分组不会出现）。
SPECS: dict[str, tuple[SettingSpec, ...]] = _build_specs()

#: 按环境变量名索引的注册表：读库时每一行都要查一次，列表查找在 40+ 项上是纯浪费。
SPEC_BY_KEY: dict[str, SettingSpec] = {spec.key: spec for specs in SPECS.values() for spec in specs}


def requires_superadmin(spec: SettingSpec) -> bool:
    """这一项是否只允许 superadmin 修改。

    唯一事实来源：写入口（`app/api/admin.py:_require_config_authority`）与后台目录的
    `superadmin_only` 字段都调这里，避免「后端 403、前端还显示可编辑」的两套口径。
    """
    return spec.group == "security" or spec.key in SUPERADMIN_ONLY_CONFIG_KEYS


def _number_text(value: int | float) -> str:
    """数字的展示形态：整数不带 `.0`，小数不留浮点尾巴。"""
    return f"{value:g}" if isinstance(value, float) else str(value)


def _enforce_numeric_bounds(spec: SettingSpec, value: float) -> None:
    """按 pydantic 的 `Field` 元数据校验边界（含开区间 gt/lt）。

    不复用 `spec.minimum/maximum`：那两个是**展示用**的近似值，开区间与闭区间在它们身上长得
    一样（`gt=0` 与 `ge=0` 都显示 0）。真正的判据只有一处——字段定义本身。
    """
    for constraint in Settings.model_fields[spec.field].metadata:
        if (ge := getattr(constraint, "ge", None)) is not None and value < ge:
            raise SystemConfigError(f"{spec.key} 不能小于 {_number_text(ge)}（收到 {_number_text(value)}）")
        if (gt := getattr(constraint, "gt", None)) is not None and value <= gt:
            raise SystemConfigError(f"{spec.key} 必须大于 {_number_text(gt)}（收到 {_number_text(value)}）")
        if (le := getattr(constraint, "le", None)) is not None and value > le:
            raise SystemConfigError(f"{spec.key} 不能大于 {_number_text(le)}（收到 {_number_text(value)}）")
        if (lt := getattr(constraint, "lt", None)) is not None and value >= lt:
            raise SystemConfigError(f"{spec.key} 必须小于 {_number_text(lt)}（收到 {_number_text(value)}）")


def _coerce_choice(spec: SettingSpec, text: str, raw_text: str) -> str:
    """枚举取值：大小写不敏感地归一化到注册表里的**规范写法**。

    手打 `Reject` 与从库里读到的 `reject` 是同一个意思，而下游是拿它做 `==` 比较的，
    所以放行的同时必须把值换回规范形态，不能让两种写法流进 `settings`。
    """
    if text in spec.choices:
        return text
    folded = text.casefold()
    for choice in spec.choices:
        if choice.casefold() == folded:
            return choice
    allowed = "、".join(spec.choices)
    raise SystemConfigError(f"{spec.key} 只能是 {allowed} 之一，收到 {raw_text!r}")


def coerce(spec: SettingSpec, raw_text: str) -> Any:
    """把库里的文本还原成 `Settings` 上该字段的类型。

    写入与读取共用这一条规则：保存时按它校验，启动加载时按它校验——两处各写一份的话，
    迟早出现「存得进去但用不了」的配置，而那种坏值只在重启时才暴露。
    失败一律抛 `SystemConfigError`（消息里点名是哪一项、为什么）。
    """
    text = (raw_text or "").strip()

    if spec.kind == "bool":
        lowered = text.lower()
        if lowered in _TRUE_TEXTS:
            return True
        if lowered in _FALSE_TEXTS:
            return False
        raise SystemConfigError(f"{spec.key} 只接受 true/false（也认 1/0、yes/no、on/off），收到 {raw_text!r}")

    if spec.kind == "int":
        try:
            number = int(text, 10)
        except ValueError as exc:
            raise SystemConfigError(f"{spec.key} 必须是整数，收到 {raw_text!r}") from exc
        _enforce_numeric_bounds(spec, number)
        if spec.key == "SANDBOX_IDLE_SECONDS":
            # 单字段 `Field(ge=60)` 拦不住这个值：回收循环与心跳 TTL 会在长命令跑到一半时
            # 把机器拆掉。`Settings` 的跨字段校验器只在启动构造时跑，在线写入必须在这里
            # 复用同一个下限，否则「后台能保存的值」不一定是「能启动的值」。
            floor = SANDBOX_EXEC_TIMEOUT_CEILING_SECONDS + SANDBOX_IDLE_OVER_EXEC_TIMEOUT_SECONDS
            if number < floor:
                raise SystemConfigError(
                    f"SANDBOX_IDLE_SECONDS 必须 ≥ {floor}：单条命令最长 "
                    f"{SANDBOX_EXEC_TIMEOUT_CEILING_SECONDS} 秒，活动时间只在命令结束时刷新，"
                    "更小的阈值会在长命令执行期间回收机器。"
                )
        return number

    if spec.kind == "float":
        try:
            number = float(text)
        except ValueError as exc:
            raise SystemConfigError(f"{spec.key} 必须是数字，收到 {raw_text!r}") from exc
        # `float("nan")` / `inf` 能通过 float() 却会让所有比较变成 False（于是「永不超限」）。
        if not math.isfinite(number):
            raise SystemConfigError(f"{spec.key} 必须是有限数字，收到 {raw_text!r}")
        _enforce_numeric_bounds(spec, number)
        return number

    if spec.kind == "enum":
        return _coerce_choice(spec, text, raw_text)

    if spec.kind == "secret":
        if not text:
            # 空密钥与「没配」在行为上等价，但库里的行还在——那会让界面上显示「已覆盖」而实际不可用。
            raise SystemConfigError(f"{spec.key} 不能是空值：要清除请用「恢复默认」。")
        # 两端空白一律去掉：粘贴时带上换行是最常见的错法，而带空白的 Authorization 只会 401，
        # 现象看起来像「key 填错了」。
        return text

    # str / csv：下游本来就按字符串解析这些字段，保持原文（去掉两端空白）最不容易出错。
    if not text and _is_optional(spec.field):
        # 可空字段的空串落成 None：下游一律按「有值/没值」分支（`if settings.fallback_model_name:`），
        # 而空串在那些分支里是另一个东西——它会被当成「配置了一个空名字」。
        return None
    return text


def mask_secret(value: str | None) -> str | None:
    """密钥的可展示提示串：`abcd…wxyz`。

    长度不足 `MASK_MIN_VISIBLE_LENGTH` 时一概打满 `*`：一把 10 位的密钥露出 8 位就只剩两位不知道，
    而「4 + … + 4」在更短的串上也认不出是哪一个。任何响应体里都不能出现明文，这里的返回值
    是唯一允许出境的形态。
    """
    if not value:
        return None
    if len(value) < MASK_MIN_VISIBLE_LENGTH:
        return "*" * 8
    return f"{value[:4]}…{value[-4:]}"
