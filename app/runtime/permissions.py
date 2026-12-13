"""权限（capability）目录：用户预先允许 Agent 做什么，以及工具需要哪些权限。

权限与 `RiskLevel` 正交，不能互相替代：

- `RiskLevel` 回答「这次调用有多不可逆」，用于 UI 提示与兜底拦截；
- `Permission` 回答「用户是否已经预先授权这一类能力」，用于把「每次点批准」变成一次选择。

工具声明 `permissions`（例如 `sandbox_exec` 需要 `execute`），客户端在每条消息里带上当前
会话的授权集合。审批闸门只在「工具所需权限未被全部授予」时拦下调用——这就是「在输入框
选择权限，Agent 执行时按需申请」的服务端落点。

权限名是稳定的线上契约：前端存进 localStorage、请求体原样回传，不能随意改名。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)


class Permission(str, Enum):
    """可授予的能力类别。值即线上键名（前端 localStorage 与请求体共用）。"""

    READ = "read"
    """读取数据：读取文件、联网检索等只读操作。"""

    WRITE = "write"
    """写入文件：创建、修改或删除隔离环境中的文件。"""

    EXECUTE = "execute"
    """执行命令：运行 shell、脚本、安装依赖。"""

    NETWORK = "network"
    """联网访问：搜索引擎、网页抓取与外部网络接口。"""

    EXTERNAL = "external"
    """外部工具：MCP 第三方 server 提供的工具。"""

    MANAGE = "manage"
    """环境管理：重置或销毁隔离执行环境。"""

    DANGEROUS = "dangerous"
    """高风险操作：不可恢复、默认永远逐次询问的调用。"""


@dataclass(frozen=True)
class PermissionSpec:
    """一个权限的展示信息。前端直接渲染，不在客户端另写一份文案。"""

    key: Permission
    label: str
    description: str
    #: 仅用于选择器的视觉分级：`low` / `medium` / `high`。真正的执行闸门是 RiskLevel。
    risk: str = "low"


#: 权限目录的唯一事实来源。增删权限必须同步 `tool_registry` 的工具声明与前端测试。
PERMISSION_SPECS: tuple[PermissionSpec, ...] = (
    PermissionSpec(
        key=Permission.READ,
        label="读取数据",
        description="读取工作区文件、搜索结果等只读内容，不会修改任何东西",
        risk="low",
    ),
    PermissionSpec(
        key=Permission.WRITE,
        label="写入文件",
        description="创建、修改或删除隔离环境中的文件，删除后无法恢复",
        risk="medium",
    ),
    PermissionSpec(
        key=Permission.EXECUTE,
        label="执行命令",
        description="在隔离环境中运行 shell 命令、脚本或安装依赖；命令本身可以产生任意副作用",
        risk="medium",
    ),
    PermissionSpec(
        key=Permission.NETWORK,
        label="联网访问",
        description="访问互联网、调用搜索引擎或外部网络接口",
        risk="low",
    ),
    PermissionSpec(
        key=Permission.EXTERNAL,
        label="外部工具",
        description="调用 MCP 第三方工具；行为与数据流向由外部 server 决定",
        risk="medium",
    ),
    PermissionSpec(
        key=Permission.MANAGE,
        label="环境管理",
        description="重置或销毁隔离执行环境；已安装的依赖与工作区文件都会丢失",
        risk="high",
    ),
    PermissionSpec(
        key=Permission.DANGEROUS,
        label="高风险操作",
        description="不可恢复的破坏性操作；开启后此类调用不再逐次询问，请只在隔离环境中使用",
        risk="high",
    ),
)

PERMISSION_BY_KEY: dict[str, PermissionSpec] = {spec.key.value: spec for spec in PERMISSION_SPECS}
PERMISSION_LABELS: dict[str, str] = {spec.key.value: spec.label for spec in PERMISSION_SPECS}

#: 未显式传权限时的默认授权：只读 + 联网，与加入权限前的行为一致。
#: 写入、执行、外部工具、环境管理与高风险操作默认都需要逐次批准。
DEFAULT_PERMISSION_KEYS: tuple[str, ...] = (Permission.READ.value, Permission.NETWORK.value)
DEFAULT_PERMISSIONS: frozenset[str] = frozenset(DEFAULT_PERMISSION_KEYS)

#: 需要 step-up 再认证（近期重新输过密码）才可预授权的高权限键。
#:
#: 其余键（`read` / `write` / `network` / `external`）只受 `PERMISSION_CEILING` 约束。
#: 这三个键的共同点是「一次声明之后、同一会话里不再逐次询问的副作用最大」：跑任意命令、
#: 销毁执行环境、不可恢复的高风险操作。grant 只决定它们能不能被保留，仍须再与上限求交。
STEP_UP_PERMISSION_KEYS: frozenset[str] = frozenset(
    {
        Permission.EXECUTE.value,
        Permission.MANAGE.value,
        Permission.DANGEROUS.value,
    }
)


@dataclass(frozen=True)
class PermissionPreset:
    """输入框权限选择器的一档预设。

    `auto` 刻意不包含 `manage` 与 `dangerous`：即便用户选择「自动执行」，重置执行环境与
    高风险操作也应逐次确认。要连它们一起放行，只能进入自定义并单独勾选（前端会给出红色警示）。
    """

    key: str
    label: str
    description: str
    permissions: tuple[str, ...]


#: 预设顺序即前端菜单顺序。`custom` 不是服务端预设：它由任意勾选组合派生。
PERMISSION_PRESETS: tuple[PermissionPreset, ...] = (
    PermissionPreset(
        key="ask",
        label="每次询问",
        description="只读与联网自动执行；写入、执行命令、外部工具逐次询问",
        permissions=DEFAULT_PERMISSION_KEYS,
    ),
    PermissionPreset(
        key="standard",
        label="标准",
        description="读取、写入与联网自动执行；执行命令与外部工具逐次询问",
        permissions=(Permission.READ.value, Permission.WRITE.value, Permission.NETWORK.value),
    ),
    PermissionPreset(
        key="auto",
        label="自动执行",
        description="除环境管理与高风险操作外全部自动执行；首次使用建议先看一遍工具轨迹",
        permissions=(
            Permission.READ.value,
            Permission.WRITE.value,
            Permission.EXECUTE.value,
            Permission.NETWORK.value,
            Permission.EXTERNAL.value,
        ),
    ),
)

PRESET_BY_KEY: dict[str, PermissionPreset] = {preset.key: preset for preset in PERMISSION_PRESETS}

#: 工具元数据里存所需权限的键（`ManagedTool` 构造时写入，MCP 注解层也会补）。
PERMISSIONS_METADATA_KEY = "permissions"


def permission_label(key: str) -> str:
    """取权限的中文名；未知键原样返回，保证 UI 不会出现空白徽标。"""
    spec = PERMISSION_BY_KEY.get(key)
    return spec.label if spec is not None else key


def permission_labels(keys: Iterable[str]) -> list[str]:
    """按传入顺序把权限键翻成中文名（去重）。"""
    seen: set[str] = set()
    labels: list[str] = []
    for key in keys:
        if key in seen:
            continue
        seen.add(key)
        labels.append(permission_label(key))
    return labels


def validate_permission_keys(values: Sequence[str]) -> list[str]:
    """校验并归一化请求里的权限键（去重保序）。

    未知键直接拒绝而不是静默忽略：拼错的权限名会让用户以为已授权、实际每次都被拦下，
    这种「界面显示已开、行为仍询问」的错位比 422 难排查得多。
    """
    normalized: list[str] = []
    seen: set[str] = set()
    unknown: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        if value not in PERMISSION_BY_KEY:
            unknown.append(value)
            continue
        normalized.append(value)
    if unknown:
        allowed = "、".join(spec.key.value for spec in PERMISSION_SPECS)
        raise ValueError(f"未知的权限 {unknown[0]!r}；可选权限：{allowed}")
    return normalized


def reset_ceiling_cache() -> None:
    """兼容入口：上限已不再缓存。

    曾经把解析结果冻在模块级变量里，理由是「配置在进程内不变」。系统配置支持在线修改后
    这个前提不成立了：管理员收紧上限、`settings` 已经变了，闸门仍按旧值放行，且界面显示
    「已保存、无需重启」。一次 7 项的 split 不值得用这种失败方式换。
    """


def configured_ceiling() -> frozenset[str]:
    """本部署允许授予的权限上限（`PERMISSION_CEILING`）。

    这条策略补的是一个结构性缺口：`permissions` 由客户端在请求体里声明，而服务端不保存
    「谁批准过什么」。同一个源里的脚本（XSS）与用户在服务端眼里是同一个 cookie，所以
    「用户意图」没法由客户端证明——能兜底的只有一条**用户改不动的策略**。

    空值不等于「全部允许」：配置缺失、被误删、或只写了一串空白时，退到最小集合
    `DEFAULT_PERMISSION_KEYS`（read + network），而不是把七个键全开。理由很直接——旧的
    「留空 = 全开」让任何客户端只要在 `POST /api/chat` 里声明
    `permissions:[..., "manage", "dangerous"]` 就能让 `sandbox_reset` / `sandbox_exec`
    零审批执行，一个被 XSS 的前端一步就关掉了整个审批闸门。要放开全部必须**显式逐项列出**
    七个键：这条策略的价值在于「必须是人的一次明确决定」，默认值不能替人做决定。

    上限之内，高权限键（`execute` / `manage` / `dangerous`）仍须 step-up 再认证：
    `resolve_granted_permissions` 只在当前用户持有有效 grant 时才保留这三键，
    且 grant 不能突破本上限。上限把「无界」变成「有界」，step-up 再把「有界内默认信任
    客户端」收紧到「近期真的重新认证过」。

    未知键忽略并告警而不是抛错：写错一个词不该让服务启动不了，但也不能静默当成
    「这一档不用检查」——那正好是失败开口的方向。
    """
    # 函数内 import：这个模块被闸门与路由共享，而 `app.config` 会在导入期做大量校验；
    # 推迟到第一次真正取上限时，导入链就少一环（同 `app/runtime/catalog.py` 的写法）。
    from app.config import settings

    raw = (getattr(settings, "permission_ceiling", "") or "").strip()
    if not raw:
        # 空串 / 全空白：配置缺失或写坏了，按最小权限走（不是「全开」）。
        return DEFAULT_PERMISSIONS

    ceiling: set[str] = set()
    unknown: list[str] = []
    for item in raw.split(","):
        key = item.strip()
        if not key:
            continue
        if key not in PERMISSION_BY_KEY:
            unknown.append(key)
            continue
        ceiling.add(key)
    if unknown:
        logger.warning("PERMISSION_CEILING 含未知权限，已忽略: %s", ", ".join(sorted(unknown)))
    return frozenset(ceiling)


def default_granted() -> frozenset[str]:
    """未显式声明时的默认授权，同样受上限约束。

    `AgentRunDeps` 的 `default_factory` 与请求路径上的「未传 `permissions`」都读这一份：
    两处若各写一遍，上限一收紧就会出现「请求路径收紧了、兜底路径没紧」的缺口。
    """
    return DEFAULT_PERMISSIONS & configured_ceiling()


def resolve_granted_permissions(
    values: Iterable[str] | None,
    has_step_up_grant: bool = False,
) -> frozenset[str]:
    """把请求里的权限列表解析成授权集合，并与本部署的权限上限求交。

    `None` 表示客户端未指定，使用默认集合（同样受上限约束）。

    `has_step_up_grant` 是纯函数参数：它由调用方在 async 上下文里先查 Redis grant
    （见 `app/services/step_up.py` 与 `app/services/chat_service.py:stream_chat_events`，
    每轮开始判定一次，在途的流不回溯）后传入，这样求交本身保持同步纯函数、可直接单测。
    默认 `False`（失败关闭）：直接调用本函数的路径忘了查 grant 时，高权限键会被剥掉，
    而不是静默保留。无 grant（或 Redis 不可用被外层判为无 grant）时，
    `STEP_UP_PERMISSION_KEYS` 三键按「未授予」处理，与超出上限的既有语义完全一致：
    剥掉、工具退回逐次审批、不报错。其余键不经 step-up。

    与上限求交而不是直接采信：客户端能声明的权限是有界的，声明超出上限的部分等于没授予，
    对应的工具会退回「逐次询问」——界面上那句「已开启」只在这个范围内成立。
    grant 不能突破上限：ceiling 里没有的高权限键，即便持有 grant 也一样被剥掉。
    """
    ceiling = configured_ceiling()
    if values is None:
        granted = default_granted()
        # 默认集合目前只有 read + network，但同样过 step-up 这一刀：
        # 以后默认集合若加入高权限键，未认证的默认路径也不会静默放行。
        if has_step_up_grant:
            return granted
        return frozenset(key for key in granted if key not in STEP_UP_PERMISSION_KEYS)
    granted_set: set[str] = set()
    for value in values:
        if value not in PERMISSION_BY_KEY or value not in ceiling:
            continue
        if value in STEP_UP_PERMISSION_KEYS and not has_step_up_grant:
            continue
        granted_set.add(value)
    return frozenset(granted_set)


def permissions_from_metadata(metadata: Mapping[str, Any] | None) -> tuple[str, ...]:
    """从工具 metadata 读所需权限；缺失或形状不对时返回空元组。

    空元组不等于「不需要审批」：风险等级仍会参与判定（见 `app/runtime/approval.py`）。
    未知权限键保留原样，审批闸门会把它当作「永远未授予」，从而失败关闭。
    """
    if not metadata:
        return ()
    raw = metadata.get(PERMISSIONS_METADATA_KEY)
    if isinstance(raw, Permission):
        return (raw.value,)
    if isinstance(raw, str):
        return (raw,)
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return ()
    result: list[str] = []
    for value in raw:
        if isinstance(value, Permission):
            result.append(value.value)
        elif isinstance(value, str) and value:
            result.append(value)
    return tuple(dict.fromkeys(result))


def missing_permissions(required: Iterable[str], granted: Iterable[str]) -> tuple[str, ...]:
    """返回尚未授予的权限（保持 required 的顺序，便于提示第一个缺口）。"""
    granted_set = set(granted)
    return tuple(key for key in dict.fromkeys(required) if key not in granted_set)


@dataclass(frozen=True)
class AgentRunDeps:
    """一轮对话的运行时依赖：当前会话的授权集合。

    放在 deps 而不是 ContextVar：pydantic-ai 的 `RunContext.deps` 是显式传参，测试与
    并发请求都不会共享隐式状态；审批闸门通过 `ctx.deps.permissions` 读取。
    """

    # 默认值走 `default_granted()` 而不是直接给 `DEFAULT_PERMISSIONS`：不带 deps 的调用点
    # （部分测试、evals、未来的内部调用）也必须是「请求路径那套上限裁过的集合」。两处各写一遍
    # 的话，上限一收紧就会出现「路由收紧了、兜底路径没紧」的缺口——而闸门只看 deps。
    permissions: frozenset[str] = field(default_factory=default_granted)


__all__ = [
    "AgentRunDeps",
    "DEFAULT_PERMISSIONS",
    "DEFAULT_PERMISSION_KEYS",
    "STEP_UP_PERMISSION_KEYS",
    "PERMISSIONS_METADATA_KEY",
    "PERMISSION_BY_KEY",
    "PERMISSION_LABELS",
    "PERMISSION_PRESETS",
    "PERMISSION_SPECS",
    "PRESET_BY_KEY",
    "Permission",
    "PermissionPreset",
    "PermissionSpec",
    "missing_permissions",
    "permission_label",
    "permission_labels",
    "permissions_from_metadata",
    "resolve_granted_permissions",
    "validate_permission_keys",
]
