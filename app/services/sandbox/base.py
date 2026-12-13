"""沙箱 provider 契约（冻结接口）：换后端不该动业务代码。
`SandboxHandle.ref` 只在服务端流动、从不出现在工具签名里；失败必须用异常表达，否则工具层只能猜。
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

#: 输出截断阈值：一次 `npm install` 就能把一轮对话的 token 成本推高一个数量级。
#: 截断在渲染层做，这里只是阈值来源。
MAX_OUTPUT_HEAD_CHARS = 4_000
MAX_OUTPUT_TAIL_CHARS = 2_000

#: 单条命令默认超时。provider 必须自己保证到点终止：取消协程后容器里的进程还在跑，
#: 下一次 exec 会和它抢同一个 workspace。
DEFAULT_EXEC_TIMEOUT_S = 120

#: 活文件列表的条数上限。建议值若取 1000，会与 exec 采集上限撞车：OpenSandbox 实现每流
#: 只留头 32k + 尾 16k 字符（见 `opensandbox.CAPTURED_*`），一条 `大小\tmtime\t路径` 约数十字符，
#: 1000 条在长路径下必然被采集层丢掉中间段。取 500 留出余量；即便长路径仍触发采集截断，
#: provider 也必须靠 `ExecResult.output_truncated` 如实把 `truncated` 置真，不假装完整枚举。
MAX_FILE_LIST_ENTRIES = 500

#: 单条命令的超时上限。**必须小于 `chat_service.TOTAL_STREAM_BUDGET_SECONDS`（600s）**：
#: 一轮对话的预算是整轮共用的，比它更长的上限是不可达的假承诺——流式到点先抛
#: `StreamTimeoutError`，模型看到的是一句「生成超时」，而容器里的进程还在跑（没有
#: `sandbox_command` 行，下一次 exec 还要和它抢 workspace）。取 300：留出建机、模型上下行与
#: 其余步骤的余量，同时容得下 `npm install` / 跑一次测试这类真实耗时。
MAX_EXEC_TIMEOUT_S = 300


class SandboxError(RuntimeError):
    """沙箱操作的基类异常。工具层统一把它翻译成给模型看的中文文案。"""


class SandboxNotFound(SandboxError):
    """句柄不存在或已经回收；不要用它区分「不存在」与「不属于你」。
    对外文案必须一致，否则就成了存在性探测器。
    """


class SandboxCapacityError(SandboxError):
    """节点池/并发已满。工具层要回「当前资源已满，请稍后再试」，而不是假装成功。"""


class SandboxTimeout(SandboxError):
    """命令超时。与 `SandboxError` 分开是因为文案不同：要让它缩小范围/加 timeout，
    而不是以为环境坏了去重建沙箱。"""


class SandboxFileTooLarge(SandboxError):
    """`get_file` 超过调用方给的 `max_bytes`。是 `SandboxError` 的子类（既有按基类接的
    路径不受影响），单独成类是为了让 HTTP 层能把它映射成 413 而不是靠错误文案子串猜。
    `size_bytes` 是「至少」：provider 只取回了 `max_bytes + 1` 字节判超限，真实大小没量过。
    """

    def __init__(
        self,
        message: str,
        *,
        size_bytes: int | None = None,
        max_bytes: int | None = None,
    ) -> None:
        super().__init__(message)
        self.size_bytes = size_bytes
        self.max_bytes = max_bytes


@dataclass(frozen=True, slots=True)
class SandboxSpec:
    """创建一台沙箱所需的一切。
    `owner_tag` 必须写进 provider 元数据并比对：它防的是「库里的行和实际机器对不上」。
    """

    lease_id: str
    template: str
    template_version: str
    owner_tag: str
    cpu: float
    memory_mb: int
    #: 工作目录（沙箱内绝对路径）。provider 保证它存在且可写。
    workdir: str = "/home/sandbox/workspace"


@dataclass(frozen=True, slots=True)
class SandboxHandle:
    ref: str
    #: 从调用到可执行第一条命令的耗时（毫秒），用于观测冷启动，不参与业务判断。
    ready_ms: int


@dataclass(frozen=True, slots=True)
class ExecResult:
    """一条命令的执行结果。
    `stdout` / `stderr` 是 provider 采集到的文本；展示层还会再截断（`render_exec_result`）。
    采集本身有上限：一条 `yes` 不能把 API 进程的内存打满，见 `opensandbox._CappedStream`。
    """

    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    #: 采集前的总字节数。provider 截断后 `stdout` 只剩头尾，审计需要的是真实量级。
    stdout_bytes: int | None = None
    stderr_bytes: int | None = None
    #: provider 采集阶段是否丢掉了中间输出（不是展示层截断）。
    output_truncated: bool = False

    @property
    def output_bytes(self) -> int:
        stdout = self.stdout_bytes if self.stdout_bytes is not None else len(self.stdout.encode())
        stderr = self.stderr_bytes if self.stderr_bytes is not None else len(self.stderr.encode())
        return stdout + stderr


@dataclass(frozen=True, slots=True)
class SandboxFileEntry:
    """活机器上的一个文件：`path` 相对被枚举的目录（由调用方再拼成相对工作目录的路径）。"""

    path: str
    size_bytes: int
    modified_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SandboxFileList:
    """一次只读枚举的结果。`truncated` 为真表示「这不是完整清单」——条数触顶或 exec
    采集层丢了中间输出，两者都如实置真，调用方不该拿它当完整目录用。"""

    entries: tuple[SandboxFileEntry, ...] = ()
    truncated: bool = False


@runtime_checkable
class SandboxProvider(Protocol):
    """沙箱后端。实现必须幂等、并发安全，并自己保证资源不泄漏。"""

    #: 落库用（`sandbox_lease.provider`）。目前只有 `opensandbox` 一种实现，回收与操作一律用当前
    #: 配置的后端；多后端时再按这一列分派（旧租约要靠它找到该让谁回收）。
    name: str

    async def create(self, spec: SandboxSpec) -> SandboxHandle:
        """创建并等到可执行。失败抛 `SandboxCapacityError` / `SandboxError`。"""
        ...

    async def exec(
        self,
        ref: str,
        command: str,
        *,
        timeout_s: int = DEFAULT_EXEC_TIMEOUT_S,
        workdir: str | None = None,
        owner_tag: str | None = None,
    ) -> ExecResult:
        """在沙箱内跑一条 shell 命令。超时由 provider 在沙箱内部保证，返回 `timed_out=True` 而非抛错。
        `owner_tag` 非空时必须核对机器自己的标记，不一致抛 `SandboxNotFound`。
        """
        ...

    async def put_file(self, ref: str, path: str, data: bytes, *, owner_tag: str | None = None) -> None:
        """写入文件（父目录不存在时创建）。`owner_tag` 语义同 `exec`。"""
        ...

    async def get_file(self, ref: str, path: str, *, max_bytes: int, owner_tag: str | None = None) -> bytes:
        """读取文件。超过 `max_bytes` 抛 `SandboxFileTooLarge`（`SandboxError` 子类），
        不要静默截断——坏文件只会在下游炸。`owner_tag` 语义同 `exec`。"""
        ...

    async def list_files(
        self, ref: str, workdir: str, *, owner_tag: str | None = None
    ) -> SandboxFileList:
        """只读枚举 `workdir`（服务端拼出的绝对目录，不含用户原文）下的文件。
        返回项的 `path` 相对 `workdir`；条数上限 `MAX_FILE_LIST_ENTRIES`，超限或采集
        截断时 `truncated=True`。目录不存在/为空时返回空列表——调用方无需区分两者。
        `owner_tag` 语义同 `exec`。
        """
        ...

    async def destroy(self, ref: str, *, owner_tag: str | None = None) -> None:
        """销毁。幂等：已经不存在时正常返回，回收循环会重复调用。
        `owner_tag` 语义同 `exec`：不匹配时抛 `SandboxNotFound`，不要删别人的机器。
        """
        ...

    async def is_alive(self, ref: str) -> bool:
        """ref 是否仍然可用。用于回收前确认与「库里有、机器没了」的核对。"""
        ...


def owner_tag(user_id: uuid.UUID | str) -> str:
    """归属标记：`sha256(user_id)[:16]`。
    用哈希而非原始 uuid：容器 label / provider metadata 会出现在日志与 `docker inspect` 里。
    """
    return hashlib.sha256(str(user_id).encode()).hexdigest()[:16]


__all__ = [
    "DEFAULT_EXEC_TIMEOUT_S",
    "MAX_EXEC_TIMEOUT_S",
    "MAX_FILE_LIST_ENTRIES",
    "MAX_OUTPUT_HEAD_CHARS",
    "MAX_OUTPUT_TAIL_CHARS",
    "ExecResult",
    "SandboxCapacityError",
    "SandboxError",
    "SandboxFileEntry",
    "SandboxFileList",
    "SandboxFileTooLarge",
    "SandboxHandle",
    "SandboxNotFound",
    "SandboxProvider",
    "SandboxSpec",
    "SandboxTimeout",
    "owner_tag",
]
