"""权限目录与「风险等级 + 预授权」判定的行为锁。

这一层的关键性质：

1. **权限键是线上契约**：前端 localStorage、请求体、工具 metadata 三处共用同一组键，
   改名或漏声明都会让用户勾了权限却仍被逐次拦截；
2. **失败关闭**：未知权限、缺失元数据、未知风险等级都不能默认放行；
3. **预授权只覆盖对应能力**：授予 `read` 不能让写文件跳过审批。
"""

from __future__ import annotations

import pytest

from app.runtime.approval import requires_approval
from app.runtime.permissions import (
    DEFAULT_PERMISSION_KEYS,
    DEFAULT_PERMISSIONS,
    PERMISSION_BY_KEY,
    PERMISSION_PRESETS,
    PERMISSION_SPECS,
    AgentRunDeps,
    Permission,
    configured_ceiling,
    default_granted,
    missing_permissions,
    permission_labels,
    permissions_from_metadata,
    reset_ceiling_cache,
    resolve_granted_permissions,
    validate_permission_keys,
)
from app.runtime.tool_registry import RiskLevel


def test_permission_keys_are_the_stable_wire_contract():
    """键名一旦发出去就会存进浏览器、写进请求体；这组值不能悄悄变。"""
    assert {spec.key.value for spec in PERMISSION_SPECS} == {
        "read",
        "write",
        "execute",
        "network",
        "external",
        "manage",
        "dangerous",
    }
    assert len(PERMISSION_BY_KEY) == len(PERMISSION_SPECS)


def test_every_spec_has_user_facing_copy():
    """选择器直接渲染这些文案；空标签或空说明等于让用户盲选。"""
    for spec in PERMISSION_SPECS:
        assert spec.label.strip()
        assert spec.description.strip()
        assert spec.risk in {"low", "medium", "high"}


def test_default_permissions_are_read_only_and_network():
    """默认行为必须与加入权限功能前一致：只读 + 联网自动，写入/执行逐次问。"""
    assert frozenset(DEFAULT_PERMISSION_KEYS) == DEFAULT_PERMISSIONS
    assert {Permission.READ.value, Permission.NETWORK.value} == DEFAULT_PERMISSIONS


def test_presets_are_valid_and_auto_keeps_dangerous_asking():
    """预设只能引用目录里的权限；「自动执行」也绝不能顺手放行 dangerous。"""
    valid = set(PERMISSION_BY_KEY)
    for preset in PERMISSION_PRESETS:
        assert preset.permissions, f"预设 {preset.key} 为空"
        assert set(preset.permissions) <= valid

    auto = next(preset for preset in PERMISSION_PRESETS if preset.key == "auto")
    assert Permission.DANGEROUS.value not in auto.permissions
    # 重置执行环境会丢掉已装依赖与文件，不能藏在「自动执行」里
    assert Permission.MANAGE.value not in auto.permissions
    assert Permission.EXECUTE.value in auto.permissions


def test_validate_rejects_unknown_permission():
    """拼错的权限名要 422，而不是「界面显示已开、实际每次仍被拦」。"""
    with pytest.raises(ValueError, match="未知的权限"):
        validate_permission_keys(["read", "execut"])


def test_validate_dedupes_and_keeps_order():
    assert validate_permission_keys(["execute", "read", "execute"]) == ["execute", "read"]


def test_resolve_none_uses_default():
    assert resolve_granted_permissions(None) == DEFAULT_PERMISSIONS


def test_resolve_ignores_unknown_keys_fail_closed():
    """内部调用遇到旧键名不能 422，但未知键也绝不能变成授权。"""
    granted = resolve_granted_permissions(["read", "future_permission"])
    assert granted == {"read"}


def test_missing_permissions_reports_first_gaps_in_order():
    assert missing_permissions(("execute", "write", "execute"), ("read",)) == ("execute", "write")


def test_permission_labels_are_deduplicated_and_unknown_passthrough():
    assert permission_labels(["execute", "execute", "future"]) == ["执行命令", "future"]


def test_permissions_from_metadata_accepts_strings_and_enums():
    assert permissions_from_metadata({"permissions": ["write", Permission.EXECUTE]}) == ("write", "execute")
    assert permissions_from_metadata({"permissions": "read"}) == ("read",)
    assert permissions_from_metadata(None) == ()
    assert permissions_from_metadata({"permissions": 42}) == ()


@pytest.mark.parametrize(
    ("required", "granted", "expected"),
    [
        # 已授予对应权限：写入工具不再逐次询问
        (("execute",), {"execute"}, False),
        # 授予了别的权限：仍要询问
        (("write",), {"read", "network"}, True),
        # 只读工具也会被「用户关掉了联网」拦住（权限是用户显式选择）
        (("network",), {"read"}, True),
        # 没有权限要求但风险等级是写入：仍要询问
        ((), {"read", "write"}, True),
    ],
)
def test_requires_approval_combines_risk_and_permissions(required, granted, expected):
    assert (
        requires_approval(
            RiskLevel.SAFE_WRITE,
            required_permissions=required,
            granted_permissions=granted,
        )
        is expected
    )


def test_read_only_with_permission_granted_does_not_ask():
    assert (
        requires_approval(
            RiskLevel.READ_ONLY,
            required_permissions=("read",),
            granted_permissions=frozenset({"read"}),
        )
        is False
    )


def test_missing_risk_still_asks_even_when_permissions_granted():
    """权限不能覆盖「不知道风险等级」：未知即拦的默认值必须保留。"""
    assert (
        requires_approval(
            None,
            required_permissions=("execute",),
            granted_permissions=frozenset({"execute"}),
        )
        is True
    )


def test_every_builtin_tool_declares_known_permissions():
    """新增工具漏写 permissions 时红：否则它只能永远弹审批框，或者被误当成无权限要求。"""
    from app.runtime.permissions import PERMISSIONS_METADATA_KEY
    from app.tools import build_tools

    tools = build_tools()
    assert tools
    valid = set(PERMISSION_BY_KEY)
    for tool in tools:
        assert set(tool.permissions) <= valid, f"{tool.name} 声明了未知权限 {tool.permissions}"
        # 属性与 metadata 必须一致：闸门读 metadata，审批卡读 catalog（最终也读 metadata）。
        assert list((tool.metadata or {}).get(PERMISSIONS_METADATA_KEY, [])) == list(tool.permissions), (
            f"{tool.name} 的 permissions 属性与 metadata 不一致"
        )

    # 有副作用的工具必须至少声明一个权限，否则「预授权」对它们完全无效。
    for tool in tools:
        if tool.risk_level in {RiskLevel.SAFE_WRITE, RiskLevel.DANGEROUS}:
            assert tool.permissions, f"{tool.name} 是写入类工具但没有声明权限"


def test_capabilities_exposes_the_same_permission_catalog():
    """前端选择器从能力探针取目录；它必须与闸门读的目录同源。"""
    from app.api.capabilities import collect_capabilities

    capabilities = collect_capabilities()
    assert [option.key for option in capabilities.permissions] == [spec.key.value for spec in PERMISSION_SPECS]
    assert [preset.key for preset in capabilities.permission_presets] == [preset.key for preset in PERMISSION_PRESETS]
    assert capabilities.default_permissions == list(DEFAULT_PERMISSION_KEYS)


def _chat_request(**overrides):  # noqa: ANN003, ANN202
    """构造一个最小可用的 `ChatRequest`：把与用例无关的必填字段显式给 None。"""
    from app.schemas.chat import ChatMessage, ChatRequest

    return ChatRequest(
        messages=[ChatMessage(role="user", content="hi")],
        reasoning_effort=None,
        context_anchor=None,
        session_id=None,
        **overrides,
    )


def test_chat_request_rejects_unknown_permission():
    with pytest.raises(ValueError, match="未知的权限"):
        _chat_request(permissions=["execute", "shell"])


def test_chat_request_accepts_explicit_empty_permissions():
    """`[]` 与 `None` 语义不同：前者是「什么都不预先授权」。"""
    request = _chat_request(permissions=[])
    assert request.permissions == []


# ---------------------------------------------------------------------
# 权限上限（operator 层）
# ---------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _clear_ceiling_cache():
    """上限按配置缓存；每个用例前清一次，否则前一条的配置会粘到后面。"""
    reset_ceiling_cache()
    yield
    reset_ceiling_cache()


def test_default_ceiling_excludes_execute_manage_and_dangerous():
    """默认配置（不改任何东西）下，execute / manage / dangerous 都不在授予集合里。

    这是本机制的安全默认：一个被 XSS 的前端在 `POST /api/chat` 里声明
    `permissions:[read, write, execute, network, external, manage, dangerous]` 曾经能让
    `sandbox_exec` / `sandbox_reset` 零审批执行——一步关掉整个审批闸门。默认上限保留沙箱读写
    与联网，但把「跑命令」「重置执行环境」「不可恢复操作不再逐次询问」留给人显式放行。
    """
    from app.config import settings

    assert settings.permission_ceiling == "read,write,network,external", "默认值本身就是契约"

    ceiling = configured_ceiling()
    assert ceiling == {"read", "write", "network", "external"}
    for key in ("execute", "manage", "dangerous"):
        assert key not in ceiling, f"{key} 不该在默认上限里"
    assert not resolve_granted_permissions(["execute", "manage", "dangerous"]) & {
        "execute",
        "manage",
        "dangerous",
    }, "默认部署下客户端声明这三个键换不到任何东西"


def test_ceiling_empty_string_is_a_minimal_subset_not_everything(monkeypatch):
    """空串不是「全开」：配置缺失/误删时退到最小集合 read+network。

    旧行为（空 = 七个键全开）让「忘了配」与「配成全部放开」在代码里长得一模一样，
    而默认值不应该替人做「放开 execute/manage/dangerous」这个决定。
    """
    from app.config import settings

    monkeypatch.setattr(settings, "permission_ceiling", "")

    assert configured_ceiling() == frozenset(DEFAULT_PERMISSION_KEYS)
    assert configured_ceiling() == {"read", "network"}


def test_ceiling_all_whitespace_is_also_a_minimal_subset(monkeypatch):
    """全空白与空串同一条路径：写成一串空格不该被判成「全开」。"""
    from app.config import settings

    monkeypatch.setattr(settings, "permission_ceiling", "   ")

    assert configured_ceiling() == frozenset(DEFAULT_PERMISSION_KEYS)


def test_explicit_full_list_is_the_only_way_to_open_everything(monkeypatch):
    """要放开全部必须逐项写出来：这是 operator 的一次明确决定，不能由默认值代劳。"""
    from app.config import settings

    monkeypatch.setattr(settings, "permission_ceiling", "read,write,execute,network,external,manage,dangerous")

    assert configured_ceiling() == frozenset(PERMISSION_BY_KEY)
    # 全开还须 step-up grant：这一条验的是 ceiling 一侧，grant 显式给 True
    # （无 grant 时三键被剥的语义见 tests/test_step_up.py）。
    assert resolve_granted_permissions(["execute", "manage", "dangerous"], has_step_up_grant=True) == {
        "execute",
        "manage",
        "dangerous",
    }


def test_agent_run_deps_defaults_are_capped_by_the_ceiling(monkeypatch):
    """`AgentRunDeps()` 不带参数时也走同一套上限。

    不带 deps 的调用点（部分测试、evals、未来的内部调用）曾经拿到未经上限裁剪的
    `DEFAULT_PERMISSIONS`；两处各写一份默认值，上限一收紧就会出现「路由收紧了、兜底路径没紧」
    的缺口，而闸门只看 deps。
    """
    from app.config import settings

    monkeypatch.setattr(settings, "permission_ceiling", "read")
    reset_ceiling_cache()

    assert AgentRunDeps().permissions == frozenset({"read"})

    # 默认部署：默认授权是 read+network（都在默认上限内），但绝不是「全开」
    monkeypatch.setattr(settings, "permission_ceiling", "read,write,network,external")
    reset_ceiling_cache()
    deps = AgentRunDeps()
    assert deps.permissions == frozenset(DEFAULT_PERMISSION_KEYS)
    assert not deps.permissions & {"execute", "manage", "dangerous"}


def test_ceiling_drops_declared_permissions_outside_it(monkeypatch):
    """声明超出上限的部分等于没授予。

    这条是整条机制的目的：`permissions` 由客户端在请求体里声明，服务端不保存「谁批准过什么」，
    同一个源里的脚本与用户在服务端眼里是同一个 cookie——所以只能由一条用户改不动的策略兜底。
    """
    from app.config import settings

    monkeypatch.setattr(settings, "permission_ceiling", "read,network")

    granted = resolve_granted_permissions(["read", "write", "execute", "manage"])

    assert granted == {"read"}, "只有上限之内的那个键留下"


def test_ceiling_also_caps_the_default_set(monkeypatch):
    """不传 `permissions` 时用的是默认授权，它同样不能超出上限。"""
    from app.config import settings

    monkeypatch.setattr(settings, "permission_ceiling", "read")

    assert resolve_granted_permissions(None) == {"read"}
    assert default_granted() == {"read"}
    assert tuple(default_granted()) != DEFAULT_PERMISSION_KEYS, "默认集合本身不变，只是被上限裁过"


def test_unknown_ceiling_keys_are_ignored_and_do_not_open_anything(monkeypatch, caplog):
    """写错一个词只告警：既不能让启动失败，也不能静默当成「这一档不用检查」。"""
    from app.config import settings

    monkeypatch.setattr(settings, "permission_ceiling", "read,telepathy")

    with caplog.at_level("WARNING"):
        assert configured_ceiling() == {"read"}

    assert "telepathy" in caplog.text


def test_ceiling_blocks_preauthorization_of_dangerous_operations(monkeypatch):
    """端到端：上限里没有 `manage` 时，客户端自己声明它也换不来免审批。

    这是「通行证」那条留到最后的结构性缺口——`sandbox_reset` 是 SAFE_WRITE + MANAGE，
    闸门在「权限已全部授予」时直接放行，而权限是客户端声明的。上限一收，这条路就断了。
    """
    from app.config import settings

    monkeypatch.setattr(settings, "permission_ceiling", "read,write,execute,network,external")
    # grant 给 True 是刻意的：验的是「ceiling 没有 manage 时，即便有 grant 也被剥」，
    # 不是 step-up 那一侧（那一侧见 tests/test_step_up.py）。
    granted = resolve_granted_permissions(
        ["read", "write", "execute", "network", "external", "manage"], has_step_up_grant=True
    )

    assert requires_approval(
        RiskLevel.SAFE_WRITE,
        required_permissions=["manage"],
        granted_permissions=granted,
    ), "上限砍掉 manage 之后，重置执行环境必须仍然逐次询问"


def test_ceiling_includes_manage_when_it_is_granted(monkeypatch):
    """对照组：上限允许 `manage` 时行为与今天一致（预授权仍然生效）。"""
    from app.config import settings

    monkeypatch.setattr(settings, "permission_ceiling", "read,write,execute,network,external,manage")
    granted = resolve_granted_permissions(["manage"], has_step_up_grant=True)

    assert not requires_approval(
        RiskLevel.SAFE_WRITE,
        required_permissions=["manage"],
        granted_permissions=granted,
    )


def test_ceiling_follows_settings_without_a_restart(monkeypatch):
    """上限不能缓存在模块级变量里。

    系统配置支持在线修改；缓存会让管理员收紧 `PERMISSION_CEILING` 后，闸门仍按旧值放行，
    而界面显示「已保存、无需重启」。这里连续改两次配置，第二次必须立刻生效。
    """
    from app.config import settings as app_settings

    monkeypatch.setattr(app_settings, "permission_ceiling", "read")
    assert configured_ceiling() == frozenset({"read"})

    monkeypatch.setattr(app_settings, "permission_ceiling", "read,write")
    assert configured_ceiling() == frozenset({"read", "write"})
