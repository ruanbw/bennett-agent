"""沙箱的客户端契约：心跳、状态、产物、命令历史、活文件浏览与立即导出。

请求里只有 session_id 没有 lease_id：租约由服务端按登录态 user_id 解析，客户端拿不到可伪造的句柄。
同一用户的会话共用一台机器，`session_id` 只校验形状并在响应里回显，不参与查询（见 `app/api/sandbox.py`）。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

#: 与 `app/schemas/chat.py` 的定义必须逐字一致（`tests/test_sandbox_api.py` 会比对）：
#: 两边不一致的后果是「聊天能用但环境永远被回收」。分两份常量是为了各属其请求契约。
MAX_SESSION_ID_CHARS = 64
SESSION_ID_PATTERN = rf"^sess_[A-Za-z0-9_-]{{1,{MAX_SESSION_ID_CHARS - 5}}}$"


class SandboxHeartbeatRequest(BaseModel):
    """客户端心跳：只声明「我还在这个会话里」。"""

    session_id: str = Field(
        ...,
        max_length=MAX_SESSION_ID_CHARS,
        pattern=SESSION_ID_PATTERN,
        description="当前打开的会话标识（sess_<...>）",
    )


class SandboxStatusResponse(BaseModel):
    """当前会话的沙箱状态，给前端显示「正在开机 / 已回收」用。

    没有租约时端点返回 404 而不是空对象：`null` 与「查不到」在前端会被混成同一个意思。
    """

    state: str = Field(description="provisioning / ready / paused / destroying / destroyed / failed")
    expires_at: datetime | None = Field(default=None, description="绝对上限（硬 TTL）到点时间")
    artifact_uri: str | None = Field(
        default=None,
        description="回收后产物在对象存储里的键；没有产物或还没导出时为 null",
    )


class SandboxArtifact(BaseModel):
    """回收后导出的一份产物。"""

    name: str = Field(description="文件名（归档名或清单名）")
    size_bytes: int = Field(description="对象大小（字节）")
    download_url: str = Field(description="预签名下载直链（有时效，别缓存、别转发）")
    expires_at: datetime = Field(description="链接失效时间")


class SandboxArtifactsResponse(BaseModel):
    """「我的电脑」的产物清单：把 `artifact_uri` 翻成有时效的预签名直链（用户拿不到键本身）。

    产物在机器销毁前打包导出（见 `app/services/sandbox/artifacts.py`）。`state` 与 `lease_id`
    一起返回是为了区分三种空：从未有过机器、机器还在没产物、已销毁但导出失败。
    """

    session_id: str = Field(description="请求里带的会话标识（仅回显，不参与查询）")
    lease_id: str | None = Field(default=None, description="最近一条租约的 id；从未创建过为 null")
    state: str | None = Field(default=None, description="租约状态；从未创建过为 null")
    artifacts: list[SandboxArtifact] = Field(
        default_factory=list,
        description="已导出的产物；没有产物（还没销毁/导出失败/未配置对象存储）时为空数组",
    )


class SandboxCommandEntry(BaseModel):
    """一条沙箱命令审计（只读）。`output_head` 是落库的截断文本，不是原始输出。"""

    seq: int = Field(description="租约内的序号")
    command: str = Field(description="命令原文")
    exit_code: int | None = Field(default=None, description="退出码；没有拿到时为 null")
    duration_ms: int | None = Field(default=None, description="耗时（毫秒）；没有拿到时为 null")
    output_bytes: int | None = Field(default=None, description="输出字节数；没有拿到时为 null")
    output_head: str | None = Field(default=None, description="截断后的输出头；没有时为 null")
    truncated: bool = Field(default=False, description="本次输出是否发生截断")
    created_at: datetime = Field(description="命令执行时间")


class SandboxCommandsResponse(BaseModel):
    """当前用户全部租约的命令历史（分页）。

    `total` 是联表过滤后（`sandbox_lease.user_id == 当前用户`）的总数，`commands` 是
    `created_at DESC, id DESC` 顺序下的一页；前端靠它提示「还有更多」而不必再猜。
    """

    session_id: str = Field(description="请求里带的会话标识（仅回显，不参与查询）")
    commands: list[SandboxCommandEntry] = Field(
        default_factory=list,
        description="按时间倒序的一页命令；从未执行过时为空数组",
    )
    total: int = Field(description="该用户命令总数（分页提示用）")


class SandboxFileItem(BaseModel):
    """活机器上的一个文件（只读浏览列表里的一条）。`path` 相对工作目录，不含绝对前缀。"""

    path: str = Field(description="相对工作目录的路径")
    size_bytes: int = Field(description="文件大小（字节）")
    modified_at: datetime | None = Field(default=None, description="最后修改时间；拿不到时为 null")


class SandboxFilesResponse(BaseModel):
    """活机器文件列表（只读）。

    没有活动租约时返回 200 空列表而不是 404：面板会轮询这个端点，「还没启动」是最常态，
    做成错误会让每次轮询都变成一条错误日志（与 `/artifacts` 同口径）。
    `truncated` 为真表示列表被条数上限或采集上限截断过，不是一份完整目录。
    """

    session_id: str = Field(description="请求里带的会话标识（仅回显，不参与查询）")
    items: list[SandboxFileItem] = Field(
        default_factory=list,
        description="当前文件；没有活动租约、目录为空或枚举失败降级时为空数组",
    )
    truncated: bool = Field(default=False, description="列表是否被截断（不完整）")
