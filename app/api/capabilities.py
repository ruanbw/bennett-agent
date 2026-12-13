"""运行时能力探针。

空对话页的起步建议必须跟当前装配结果一致：前端不该按 `.env` 猜——占位 Key 与可用 Key 在配置层面都是「非空」。
路由要求登录：能力清单暴露服务端装了哪些工具，属于部署信息。
"""

from fastapi import APIRouter, Depends

from app.config import settings
from app.runtime.permissions import (
    DEFAULT_PERMISSION_KEYS,
    PERMISSION_PRESETS,
    PERMISSION_SPECS,
    configured_ceiling,
)
from app.schemas.capabilities import (
    CapabilitiesResponse,
    McpServerStatus,
    PermissionOption,
    PermissionPresetOption,
)
from app.services.auth import current_active_user
from app.tools import build_tools
from app.tools.mcp_client import get_mcp_registry

router = APIRouter(prefix="/api", tags=["capabilities"])


def collect_capabilities() -> CapabilitiesResponse:
    """按实际装配结果生成能力清单（纯函数，便于单测）。

    MCP 读的是已缓存的发现结果（端点同步、发现要建连）：启动时 `app/server.py:_discover_mcp_tools`
    已 await 过一次；没发现过就是空列表，比让端点联网更可预期。
    """
    tools = [tool.name for tool in build_tools()]

    registry = get_mcp_registry()
    grouped: dict[str, list[str]] = {}
    for info in registry.cached_tools():
        grouped.setdefault(info.server, []).append(info.name)

    return CapabilitiesResponse(
        web_search="tavily_search" in tools,
        # 灰度开关的布尔位（设计 §4.1）：只报告开没开，不改变任何现有字段的口径。
        background_runs=settings.chat_background_runs_enabled,
        # 只报告灰度开关本身（与 background_runs 同口径）：前端一期不据此改变请求形状，
        # 只为二期「要不要等同步再发」留判据。
        server_history=settings.chat_server_history_enabled,
        # 关着时模型看不到这几个工具，前端也不该提「跑代码」；开了但没带 session_id 由工具自己拒绝，
        # 那是请求级问题，不该把部署能力报成不可用。
        sandbox=any(name.startswith("sandbox_") for name in tools),
        tools=tools,
        mcp_servers=[McpServerStatus(name=name, tools=names) for name, names in sorted(grouped.items())],
        mcp_error=registry.discovery_error,
        # 权限目录是静态产品契约，但只有服务端能保证「选择器里的键」与「闸门认的键」同源。
        permissions=[
            PermissionOption(
                key=spec.key.value,
                label=spec.label,
                description=spec.description,
                risk=spec.risk,
            )
            for spec in PERMISSION_SPECS
        ],
        permission_presets=[
            PermissionPresetOption(
                key=preset.key,
                label=preset.label,
                description=preset.description,
                permissions=list(preset.permissions),
            )
            for preset in PERMISSION_PRESETS
        ],
        default_permissions=list(DEFAULT_PERMISSION_KEYS),
        # 与 `default_permissions` 同一理由：选择器要能说出「这一档在本部署不可选」，
        # 而不是让用户勾完才发现工具仍在逐次询问。
        permission_ceiling=sorted(configured_ceiling()),
    )


@router.get(
    "/capabilities",
    response_model=CapabilitiesResponse,
    summary="获取当前运行时能力",
    dependencies=[Depends(current_active_user)],
)
async def get_capabilities() -> CapabilitiesResponse:
    return collect_capabilities()
