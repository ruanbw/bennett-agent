"""工具注册中心：只锁生产装配真正用到的部分。

`build_tools()` → `is_enabled` → 挂进 Agent 是唯一的运行时路径；`ToolRegistry.get()`、
`list_tools()`、`ALL_TOOLS` 目前没有任何调用方（元数据是给将来的 HITL 审批预留的），
为它们写测试等于提前锁定一个尚未定型的契约，因此不测。
"""

import pytest

from app.tools import (
    RiskLevel,
    ToolCategory,
    ToolRegistry,
    clarification_tool,
    tavily_tool,
)


def test_managed_tool_metadata():
    """验证元数据（风险等级、分类、标签、超时）正确注入与存储。"""
    assert clarification_tool.category == ToolCategory.INTERACTION
    assert clarification_tool.risk_level == RiskLevel.INTERACTIVE
    assert "clarification" in clarification_tool.tags
    assert clarification_tool.metadata["category"] == "interaction"
    assert clarification_tool.metadata["risk_level"] == "interactive"

    assert tavily_tool.category == ToolCategory.SEARCH
    assert tavily_tool.risk_level == RiskLevel.READ_ONLY
    assert "search" in tavily_tool.tags
    assert tavily_tool.timeout is not None
    assert tavily_tool.timeout > 0


@pytest.mark.asyncio
async def test_managed_tool_callable_passthrough():
    """验证 ManagedTool 实例可直接作为函数调用（`__call__` 透传给底层实现）。"""
    res = await clarification_tool(
        None,
        question="请选择开发语言？",
        options=["Python", "TypeScript"],
    )
    assert "已向用户发起意图确认提问" in res


def test_registry_enabled_checker_resilience():
    """当 enabled_checker 抛出异常时，安全降级为未启用，不让系统崩溃。

    这是 `ManagedTool.is_enabled` 唯一的可失败分支，而 `is_enabled` 是生产装配
    （`build_tools`）唯一读取的元数据。
    """
    reg = ToolRegistry()

    def buggy_checker():
        raise RuntimeError("Config service unreachable")

    tool = reg.register(enabled_checker=buggy_checker)(lambda: "fail")
    assert not tool.is_enabled
    assert reg.build_tools() == []


def test_sandbox_file_tools_budget_for_machine_creation():
    """读写文件的外层超时必须与 `sandbox_exec` 同口径（含建机预算）。

    两个工具内部都会 `ensure_for_scope` → 建机，而冷启动拉镜像可能远超 60s。外层超时先触发时
    pydantic-ai 直接取消这次调用：取消打在 `create` 中间，机器可能已经建出来、租约却停在
    `provisioning`（`lease.py` 里最难回收的中间态），留下一台没人认领的孤儿机器。
    """
    from app.services.sandbox.base import MAX_EXEC_TIMEOUT_S
    from app.tools import (
        SANDBOX_TOOL_TIMEOUT_SECONDS,
        sandbox_exec_tool,
        sandbox_read_file_tool,
        sandbox_write_file_tool,
    )

    assert SANDBOX_TOOL_TIMEOUT_SECONDS > MAX_EXEC_TIMEOUT_S, "含建机预算必须大于单条命令的上限"
    for tool in (sandbox_write_file_tool, sandbox_read_file_tool):
        assert tool.timeout == SANDBOX_TOOL_TIMEOUT_SECONDS
        # 写死 60 的那一版就是这么来的：它只按「写一个文件很快」估，没算建机。
        assert tool.timeout != 60.0
        # 与 exec 同口径：同一台机器上的三种操作不该有三套超时。
        assert tool.timeout == sandbox_exec_tool.timeout


def test_registry_build_tools_filters_by_enabled_state():
    """`build_tools` 只挂启用的工具——这是 `agent_factory` 依赖的装配契约。"""
    reg = ToolRegistry()

    @reg.register(category=ToolCategory.SEARCH)
    def always_on() -> str:
        return "on"

    @reg.register(enabled_checker=lambda: False)
    def always_off() -> str:
        return "off"

    assert [tool.name for tool in reg.build_tools()] == ["always_on"]


def test_explicit_risk_and_permissions_win_over_conflicting_metadata():
    """闸门读 metadata、审批卡读属性；两者冲突时必须由显式参数统一。"""
    from app.runtime.tool_registry import PERMISSIONS_METADATA_KEY, ManagedTool

    tool = ManagedTool(
        lambda: "ok",
        risk_level=RiskLevel.DANGEROUS,
        permissions=("execute",),
        metadata={"risk_level": "read_only", PERMISSIONS_METADATA_KEY: []},
    )

    assert tool.risk_level == RiskLevel.DANGEROUS
    assert tool.metadata["risk_level"] == "dangerous"
    assert tool.metadata[PERMISSIONS_METADATA_KEY] == ["execute"]
