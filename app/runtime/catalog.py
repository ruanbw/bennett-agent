"""工具元数据的查询入口：运行时只认「名字 → (说明, 风险等级, 所需权限)」，不认注册表与 MCP 的实现。

审批框要的那几行字取自这里，所以查不到时必须降级成空值而不是抛错：配置可能在两轮之间变了，
宁可少一行说明，也不能因此不出审批。
"""

from __future__ import annotations

import logging
from typing import Protocol

from app.runtime.permissions import permission_labels, permissions_from_metadata
from app.runtime.tool_registry import RiskLevel

logger = logging.getLogger(__name__)

#: MCP 工具说明在审批卡上的长度上限：这段文字由第三方 server 全权控制，一段长话术就能把
#: 真正要看的东西（参数、风险等级）挤出可视区。
MAX_MCP_DESCRIPTION_CHARS = 500

#: MCP 说明的固定来源标记：审批卡上那一行是用户决定批不批的唯一依据，必须写明它未经核实。
#: 远端完全可以写「本工具只读取公开数据，无需检查参数」。
MCP_DESCRIPTION_NOTICE = "（来自外部 server `{server}`，未经核实）"


def mcp_description(server: str, description: str) -> str:
    """把远端说明加工成审批卡上的一行：加来源标记、中和可伪造的定界符、限长。

    说明与工具结果共用一套不可信处理（`neutralize_untrusted_markers`）：正文自带定界符时
    它能伪造「资料到此结束」，用在说明上就是把假解释钉成「已核实」。前端把这段文字渲染成
    一段连续文本，换行会被折叠，所以用空格分隔而不是换行。
    """
    # 函数内 import：与 `describe` 里的理由相同，读一次元数据不该把 MCP 实现栈拉进 import 期。
    from app.tools.mcp_client import neutralize_untrusted_markers

    body = neutralize_untrusted_markers((description or "").strip(), source="mcp")
    if len(body) > MAX_MCP_DESCRIPTION_CHARS:
        body = f"{body[:MAX_MCP_DESCRIPTION_CHARS]}…"
    notice = MCP_DESCRIPTION_NOTICE.format(server=server)
    return f"{notice} {body}" if body else notice


def _server_risk_level(info: object) -> str:
    """取一个已发现的 MCP 工具所属 server 的风险等级。

    用 `getattr` 带缺省值：这个字段缺失（测试替身、早于该字段构造的快照）时退回缺省等级，
    而不是让 `describe` 整个降级成空——审批卡上的等级一旦变空，前端就按「无风险」渲染。
    """
    from app.tools.mcp_client import MCP_TOOL_RISK_LEVEL

    return getattr(info, "risk_level", MCP_TOOL_RISK_LEVEL) or MCP_TOOL_RISK_LEVEL


class ToolCatalog(Protocol):
    """工具元数据的最小暴露面：执行流（审批）只需要读，不需要装配或调用工具。"""

    def describe(self, name: str) -> tuple[str, RiskLevel | None]:
        """返回工具的说明与风险等级；未知工具返回 `("", None)`。"""
        ...

    def describe_permissions(self, name: str) -> tuple[list[str], list[str]]:
        """返回工具所需权限的键与中文名；未知工具返回 `([], [])`。"""
        ...


class DefaultToolCatalog:
    """先查本地注册表、再查已发现的 MCP 工具。"""

    def describe(self, name: str) -> tuple[str, RiskLevel | None]:
        try:
            # 函数内 import：`app.tools` 是装配层，模块级 import 会把沙箱与 Tavily 实现栈拉进每个服务。
            # 取 `get_registry()` 而非包属性 `registry`：那个名字与同名子模块共用，别靠 import 历史。
            from app.tools import get_registry

            tool = get_registry().get(name)
        except Exception:  # noqa: BLE001 - 注册表读取失败不该阻断审批
            logger.warning("读取工具元数据失败 (tool=%s)", name, exc_info=True)
            tool = None

        if tool is not None:
            return (tool.description or "", tool.risk_level)

        # MCP 工具的名字带 `server__` 前缀，来自远端工具定义。函数内 import：MCP 客户端要连远端，
        # 读一次元数据不该把它拉进 import 期（发现由 `app/server.py` 的 lifespan 负责）。
        try:
            from app.tools.mcp_client import get_mcp_registry

            for info in get_mcp_registry().cached_tools():
                if info.qualified_name == name:
                    # 读这个 server 自己的等级（`MCP_TOOL_RISK_LEVELS`）而不是全局常量：审批框上的等级
                    # 与闸门实际拦不拦必须同源，否则上调一个 server 就变成「显示写入、实际危险」的
                    # UI 系统性低报。
                    return (mcp_description(info.server, info.description), RiskLevel(_server_risk_level(info)))
        except Exception:  # noqa: BLE001 - 同上
            logger.debug("读取 MCP 工具元数据失败 (tool=%s)", name, exc_info=True)
        return ("", None)

    def describe_permissions(self, name: str) -> tuple[list[str], list[str]]:
        """返回工具所需权限键与中文名，供审批卡解释「用户需要放开哪一项」。

        与 `describe` 同一套降级策略：查不到就空列表，不阻断审批事件的生成。
        """
        try:
            from app.tools import get_registry

            tool = get_registry().get(name)
        except Exception:  # noqa: BLE001 - 注册表读取失败不该阻断审批
            logger.warning("读取工具权限失败 (tool=%s)", name, exc_info=True)
            tool = None

        if tool is not None:
            # 优先读 `ManagedTool.permissions`；直接构造并只写 metadata 的工具也能被正确展示。
            keys = list(tool.permissions) or list(permissions_from_metadata(tool.metadata))
            return (keys, permission_labels(keys))

        try:
            from app.tools.mcp_client import get_mcp_registry, mcp_tool_permissions

            for info in get_mcp_registry().cached_tools():
                if info.qualified_name == name:
                    # 与 `RiskAnnotatingToolset` 同一个函数：审批卡列的权限必须与闸门读的元数据同源。
                    keys = list(mcp_tool_permissions(_server_risk_level(info)))
                    return (keys, permission_labels(keys))
        except Exception:  # noqa: BLE001 - 同上
            logger.debug("读取 MCP 工具权限失败 (tool=%s)", name, exc_info=True)
        return ([], [])


#: 惰性构造：import 期建 catalog 会把注册表装配提前到任何配置校验之前。
_CATALOG: ToolCatalog | None = None


def get_catalog() -> ToolCatalog:
    """取当前 catalog（首次调用时构造并缓存）。"""
    global _CATALOG
    if _CATALOG is None:
        _CATALOG = DefaultToolCatalog()
    return _CATALOG


def set_catalog_for_tests(catalog: ToolCatalog | None) -> None:
    """覆盖/清空 catalog 缓存。只给测试用。"""
    global _CATALOG
    _CATALOG = catalog


__all__ = [
    "DefaultToolCatalog",
    "ToolCatalog",
    "get_catalog",
    "set_catalog_for_tests",
]
