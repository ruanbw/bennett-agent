"""运行时能力探针的响应契约。

能力不能由前端读环境变量或按默认配置猜：服务端装配工具时会按 `enabled_checker`
动态裁剪，唯一权威是 `app/tools/build_tools()` 的结果，所以这里返回装配结果的快照而非配置项列表。
"""

from pydantic import BaseModel, Field


class McpServerStatus(BaseModel):
    """一个 MCP server 的运行时状态。"""

    name: str = Field(description="server 名（也是工具名前缀）")
    tools: list[str] = Field(default_factory=list, description="该 server 提供、且已装配的工具名（不含前缀）")


class PermissionOption(BaseModel):
    """输入框权限选择器的一项。"""

    key: str = Field(description="权限键（请求体 `permissions` 里的取值）")
    label: str = Field(description="中文名")
    description: str = Field(description="这项权限允许做什么、代价是什么")
    risk: str = Field(default="low", description="视觉分级：low / medium / high")


class PermissionPresetOption(BaseModel):
    """权限选择器的一档预设。"""

    key: str = Field(description="预设键：ask / standard / auto")
    label: str = Field(description="中文名")
    description: str = Field(description="这档预设的取舍")
    permissions: list[str] = Field(default_factory=list, description="预设包含的权限键")


class CapabilitiesResponse(BaseModel):
    """当前进程实际具备的能力。"""

    web_search: bool = Field(description="联网搜索工具（tavily_search）是否已装配")
    background_runs: bool = Field(
        default=False,
        description=(
            "后台 run（生成与 HTTP 解耦、可断开续看）是否开启。默认关（灰度）；关时前端走现有同步流路径，"
            "`/api/chat/runs*` 一律 404。本字段只透传设置值，前端不得据此改现有对话形状（设计 §4.1）。"
        ),
    )
    server_history: bool = Field(
        default=False,
        description=(
            "服务端历史重建（从 sync 副本按 seq 重建历史，见 `docs/features/chat.md`）是否开启。"
            "默认关（灰度）：关时前端发送的 `sync_head` 被忽略、历史走回放，老服务端不返回本字段。"
            "只透传设置值，供二期前端决定是否在发送前等同步完成；一期前端不据此改发送形状。"
        ),
    )
    sandbox: bool = Field(
        default=False,
        description=(
            "隔离执行环境（sandbox_exec / sandbox_write_file / sandbox_read_file / sandbox_reset）"
            "是否已装配。前端据此决定要不要提「让我帮你跑段代码/处理文件」这类起步建议——"
            "承诺一个装不出来的能力比不给建议更糟。"
        ),
    )
    tools: list[str] = Field(
        default_factory=list,
        description="本轮装配给 Agent 的工具名（按注册顺序）；供前端与排障共用",
    )
    mcp_servers: list[McpServerStatus] = Field(
        default_factory=list,
        description="已配置且连通的 MCP server 及其工具；连不上的不在这个列表里",
    )
    mcp_error: str | None = Field(
        default=None,
        description=(
            "MCP 配置了但没能连上的原因；全部连通或未配置时为 null。"
            "单独给出这个字段是为了让「配了但不通」可被界面解释——"
            "只让工具从列表里消失，用户会以为配置从来没生效。"
        ),
    )
    #: 权限目录：前端渲染选择器用，服务端是唯一事实来源（避免前端另写一份文案后漂移）。
    permissions: list[PermissionOption] = Field(default_factory=list)
    #: 预设档位；`custom` 由前端按任意勾选组合派生，不在服务端预设里。
    permission_presets: list[PermissionPresetOption] = Field(default_factory=list)
    #: 客户端没传 `permissions` 时服务端实际使用的默认授权。
    default_permissions: list[str] = Field(default_factory=list)
    #: 本部署允许授予的权限上限（`PERMISSION_CEILING`）。声明超出上限的键会被服务端当成未授予，
    #: 所以选择器应当把不在这个集合里的键标成不可选——否则用户勾了也白勾，只能靠工具反复弹审批猜出来。
    permission_ceiling: list[str] = Field(default_factory=list)
