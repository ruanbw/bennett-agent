"""OpenSandbox 后端：本地 Docker 与生产 K8s/Firecracker 共用同一 API 与实现。

两个实测坑：命令不能传 `uid/gid`（会让 exit_code 变 None、stdout 为空）；超时的表现是
exit_code==-1 + CommandExecError 而非抛异常，必须翻成 `timed_out=True`。
"""

from __future__ import annotations

import contextlib
import shlex
import time
from datetime import datetime, timezone
from typing import Any

from opensandbox import Sandbox
from opensandbox.config import ConnectionConfig
from opensandbox.exceptions import SandboxError as OpenSandboxErrorCode
from opensandbox.exceptions import SandboxException as OpenSandboxError
from opensandbox.exceptions import SandboxRateLimitException
from opensandbox.models.execd import ExecutionHandlers, RunCommandOpts

from app.config import settings
from app.services.sandbox.base import (
    MAX_EXEC_TIMEOUT_S,
    MAX_FILE_LIST_ENTRIES,
    ExecResult,
    SandboxCapacityError,
    SandboxError,
    SandboxFileEntry,
    SandboxFileList,
    SandboxFileTooLarge,
    SandboxHandle,
    SandboxNotFound,
    SandboxSpec,
)

#: 退出码：SDK 用它表示「命令被服务端杀掉」（超时）。
KILLED_EXIT_CODE = -1

#: 沙箱内 execd 的工作目录由服务端与镜像共同决定，这里只兜底。
DEFAULT_WORKDIR = "/home/sandbox/workspace"

#: 服务端「没容量」的状态码：429 是显式限流，507（Insufficient Storage）是节点池/磁盘配额打满。
_CAPACITY_STATUS_CODES = frozenset({429, 507})

#: 单条命令每个流最多保留的字符数：头 32k + 尾 16k。
#: 渲染只展示 4k+2k，留出余量是为了审计文本与「中间省略」计数仍然可信。
CAPTURED_HEAD_CHARS = 32_000
CAPTURED_TAIL_CHARS = 16_000


class _CappedStream:
    """按字符数保留头尾，避免命令输出在 API 进程里无界累积。

    背景：OpenSandbox SDK 默认把每个 stdout/stderr 分片 append 进 `execution.logs`，
    只有传 `ExecutionHandlers(skip_accumulation=True)` 才跳过。一条 `yes` 在 120 秒内
    可以产出数百 MB，先 `"".join` 再交给渲染层截断，OOM 的是整个服务进程。
    这里在事件回调里直接丢弃超出部分，内存上限与 `timeout_s` 无关。
    """

    __slots__ = ("_head", "_head_chars", "_tail", "total_bytes", "total_chars")

    def __init__(self) -> None:
        self._head: list[str] = []
        self._head_chars = 0
        self._tail = ""
        self.total_chars = 0
        self.total_bytes = 0

    def feed(self, text: str) -> None:
        if not text:
            return
        self.total_chars += len(text)
        # 与 token 估算同口径：孤代理字符不能让统计本身抛异常。
        self.total_bytes += len(text.encode("utf-8", "surrogatepass"))

        remaining = CAPTURED_HEAD_CHARS - self._head_chars
        if remaining > 0:
            head = text[:remaining]
            self._head.append(head)
            self._head_chars += len(head)
            text = text[remaining:]
        if text:
            # 只留最后 CAPTURED_TAIL_CHARS 个字符：关键信息常在末尾（报错末行、结论）。
            self._tail = (self._tail + text)[-CAPTURED_TAIL_CHARS:]

    @property
    def trimmed(self) -> bool:
        """是否真的丢了中间内容。头尾容量之内即使超过头容量也没有信息损失。"""
        return self.total_chars > CAPTURED_HEAD_CHARS + CAPTURED_TAIL_CHARS

    def text(self) -> str:
        # 头满了之后的所有内容都在 `_tail`（超过容量时只留最后 16k）。
        # 不能只在 `trimmed` 时拼 tail：总量落在 32k~48k 之间时中间没有丢，但 tail 是剩余部分。
        return "".join(self._head) + self._tail


def _is_capacity_error(exc: OpenSandboxError) -> bool:
    """这次建机失败是不是「节点池满了」。

    先看结构化字段：SDK 对 429 抛 `SandboxRateLimitException`（`status_code=429`、
    `error.code=RATE_LIMIT`），这类判定不随服务端文案变。按子串判会把「池满」降级成「环境暂时
    不可用」：模型据此去换路径重试，而运维也分不清是池真的满了还是我们判错了。

    子串匹配留作最后的兜底：部分网关把「no capacity」包成 500 + 纯文本 body，那时只剩文案可看。
    兜底不能删——它误判的代价只是把一次普通失败说成「资源已满」（两句文案的下一步都是稍后再试），
    而漏判会让模型拿着「暂时不可用」去无限重试。
    """
    if isinstance(exc, SandboxRateLimitException):
        return True
    if getattr(exc, "status_code", None) in _CAPACITY_STATUS_CODES:
        return True
    if getattr(getattr(exc, "error", None), "code", None) == OpenSandboxErrorCode.RATE_LIMIT:
        return True
    message = str(exc).lower()
    return "rate" in message or "limit" in message or "quota" in message or "capacity" in message


def _memory_spec(memory_mb: int) -> str:
    """把 MB 转成 OpenSandbox 的资源写法（`Gi` / `Mi`）。

    整除 1024 用 `Gi`：配置里本来写的是 4096 这种整数，渲染成 `4Gi` 更接近运维读法。
    """
    if memory_mb % 1024 == 0:
        return f"{memory_mb // 1024}Gi"
    return f"{memory_mb}Mi"


def _parse_file_list(
    stdout: str,
    root: str,
    *,
    output_truncated: bool = False,
    limit: int = MAX_FILE_LIST_ENTRIES,
) -> SandboxFileList:
    """把 `find -printf '%s\\t%T@\\t%P\\n'` 的输出解析成相对 `root` 的条目（纯函数）。

    坏行跳过而不是整批失败：采集层截断时头尾拼接处会出现半截行，输出里混进一行没解析
    对不该让其余文件一起消失。`%P` 给的是相对起始目录的路径；兼容绝对路径写法（老命令/
    替身喂数时根目录拼成绝对路径），但绝对路径不在 `root` 下一律跳过——枚举结果不许把
    工作目录外的路径带出去。`output_truncated`（exec 采集层丢过中间输出）原样透传成
    `truncated`：那时返回的只是头+尾两段，声称完整就是撒谎。
    """
    root_clean = root.rstrip("/")
    entries: list[SandboxFileEntry] = []
    truncated = output_truncated
    for line in (stdout or "").splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        size_text, mtime_text, raw_path = parts
        try:
            size = int(size_text.strip())
        except ValueError:
            continue
        if size < 0:
            continue
        path = raw_path.strip()
        if path.startswith("./"):
            path = path[2:]
        if path.startswith("/"):
            prefix = f"{root_clean}/"
            if not path.startswith(prefix):
                continue
            path = path[len(prefix) :]
        if not path or ".." in path.split("/"):
            continue
        modified_at: datetime | None = None
        try:
            modified_at = datetime.fromtimestamp(float(mtime_text.strip()), tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            modified_at = None
        if len(entries) >= limit:
            truncated = True
            continue
        entries.append(SandboxFileEntry(path=path, size_bytes=size, modified_at=modified_at))
    return SandboxFileList(entries=tuple(entries), truncated=truncated)


class OpenSandboxProvider:
    """`SandboxProvider` 的 OpenSandbox 实现。"""

    name = "opensandbox"

    def __init__(self, base_url: str | None = None, api_key: str | None = None) -> None:
        self._base_url = (base_url or settings.sandbox_server_url or "").strip()
        self._api_key = api_key or settings.sandbox_server_api_key or None

    def _config(self) -> ConnectionConfig:
        """每次新建：`ConnectionConfig` 持有 httpx transport，跨事件循环复用会坏。

        SDK 要求 async transport 只在单个 event loop 内用；生产只有一个循环，但测试会换循环。
        """
        if not self._base_url:
            raise SandboxError("未配置 SANDBOX_SERVER_URL：沙箱服务地址为空。")
        return ConnectionConfig(domain=self._base_url, protocol="http", api_key=self._api_key)

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    @staticmethod
    def _wrap(exc: OpenSandboxError, action: str) -> SandboxError:
        """把 SDK 异常翻成契约里的三类之一。

        只保留类名与状态码，不带 traceback/响应体：它们可能含沙箱内部路径，最终会进入模型上下文。
        """
        status = getattr(exc, "status_code", None)
        message = str(exc)
        if status == 404 or "not found" in message.lower():
            return SandboxNotFound(f"沙箱{action}失败：机器不存在或已回收。")
        return SandboxError(f"沙箱{action}失败（{type(exc).__name__}，status={status}）。")

    async def _connect(self, ref: str, owner_tag: str | None) -> Sandbox:
        """连接并核对归属；拿不到机器与归属不符都返回 `SandboxNotFound`。

        两者故意不区分：对外文案必须一致，否则就成了「这个 id 存在吗」的探测器。
        """
        try:
            sandbox = await Sandbox.connect(ref, connection_config=self._config(), skip_health_check=True)
        except OpenSandboxError as exc:
            raise self._wrap(exc, "连接") from exc

        if owner_tag is not None:
            try:
                info = await sandbox.get_info()
            except OpenSandboxError as exc:
                await self._close_quietly(sandbox)
                raise self._wrap(exc, "读取元数据") from exc
            actual = (getattr(info, "metadata", None) or {}).get("owner")
            if actual != owner_tag:
                await self._close_quietly(sandbox)
                raise SandboxNotFound("沙箱连接失败：机器不存在或已回收。")
        return sandbox

    @staticmethod
    async def _close_quietly(sandbox: Sandbox) -> None:
        # 关闭失败不影响结果：连接本来就该丢，SDK 会自己回收 transport。
        with contextlib.suppress(Exception):
            await sandbox.close()

    # ------------------------------------------------------------------
    # 契约
    # ------------------------------------------------------------------
    async def create(self, spec: SandboxSpec) -> SandboxHandle:
        started = time.monotonic()
        image = f"{spec.template}:{spec.template_version}"
        try:
            sandbox = await Sandbox.create(
                image,
                connection_config=self._config(),
                # 归属写在服务端持久化的 metadata 里，供之后每次操作核对。
                metadata={"lease": spec.lease_id, "owner": spec.owner_tag},
                resource={"cpu": f"{spec.cpu:g}", "memory": _memory_spec(spec.memory_mb)},
                # 服务端侧的硬上限：控制面崩了也不会留下永久机器（与租约的 hard_ttl 同源）。
                timeout=_seconds(settings.sandbox_hard_ttl_seconds),
            )
        except OpenSandboxError as exc:
            if _is_capacity_error(exc):
                raise SandboxCapacityError("沙箱服务资源已满，请稍后再试。") from exc
            raise self._wrap(exc, "创建") from exc

        ready_ms = int((time.monotonic() - started) * 1000)
        await self._close_quietly(sandbox)
        return SandboxHandle(ref=sandbox.id, ready_ms=ready_ms)

    async def exec(
        self,
        ref: str,
        command: str,
        *,
        timeout_s: int = 120,
        workdir: str | None = None,
        owner_tag: str | None = None,
    ) -> ExecResult:
        effective = max(1, min(int(timeout_s), MAX_EXEC_TIMEOUT_S))
        sandbox = await self._connect(ref, owner_tag)
        started = time.monotonic()
        stdout_stream = _CappedStream()
        stderr_stream = _CappedStream()

        async def on_stdout(message: Any) -> None:  # noqa: ANN401 - SDK 的 OutputMessage
            stdout_stream.feed(getattr(message, "text", "") or "")

        async def on_stderr(message: Any) -> None:  # noqa: ANN401
            stderr_stream.feed(getattr(message, "text", "") or "")

        handlers = ExecutionHandlers(
            on_stdout=on_stdout,
            on_stderr=on_stderr,
            # 关键：不让 SDK 再把分片累积进 execution.logs。内存上限由 _CappedStream 兜住。
            skip_accumulation=True,
        )
        try:
            execution = await sandbox.commands.run(
                command,
                opts=RunCommandOpts(
                    working_directory=workdir or DEFAULT_WORKDIR,
                    timeout=_seconds(effective),
                ),
                handlers=handlers,
            )
        except OpenSandboxError as exc:
            raise self._wrap(exc, "执行") from exc
        finally:
            await self._close_quietly(sandbox)

        duration_ms = int((time.monotonic() - started) * 1000)
        stdout = stdout_stream.text()
        stderr = stderr_stream.text()
        exit_code = execution.exit_code
        timed_out = exit_code == KILLED_EXIT_CODE
        if timed_out and not stderr:
            # 被杀掉的命令通常没有 stderr；补一句，避免模型以为「什么都没有发生」。
            stderr = "命令被服务端终止（超时）。"
        if exit_code is None and execution.error is not None:
            # 既没有退出码也没有被标记为 kill：这是执行侧的失败，不是「命令返回非零」。
            raise SandboxError(f"沙箱执行失败：{execution.error.name}")
        return ExecResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=duration_ms,
            timed_out=timed_out,
            stdout_bytes=stdout_stream.total_bytes,
            stderr_bytes=stderr_stream.total_bytes,
            output_truncated=stdout_stream.trimmed or stderr_stream.trimmed,
        )

    async def put_file(self, ref: str, path: str, data: bytes, *, owner_tag: str | None = None) -> None:
        sandbox = await self._connect(ref, owner_tag)
        try:
            await sandbox.files.write_file(path, data)
        except OpenSandboxError as exc:
            raise self._wrap(exc, "写入文件") from exc
        finally:
            await self._close_quietly(sandbox)

    async def get_file(self, ref: str, path: str, *, max_bytes: int, owner_tag: str | None = None) -> bytes:
        sandbox = await self._connect(ref, owner_tag)
        # 必须走二进制接口：契约返回 bytes，而产物导出要读的是 `.tar.gz`。用
        # `read_file(encoding="utf-8")` 会抛 UnicodeDecodeError（非 SDK 异常，会冒到调用方）。
        # 只取前 max_bytes+1 字节：先全量 `read_bytes(path)` 再判长度，等于把「模型在沙箱里
        # 生成一个 2GB 文件」变成一次 API 进程的 OOM——沙箱是模型能任意写盘的地方，文件大小
        # 不由我们控制，所以下载量必须由我们控制。
        # `Range` 的区间两端都含，`bytes=0-N` 回 N+1 字节，所以「多取 1 字节」正好能区分
        # 「刚好等于上限」（合法，全部读回）与「确实超限」。
        try:
            raw = await sandbox.files.read_bytes(path, range_header=f"bytes=0-{max_bytes}")
        except OpenSandboxError as exc:
            raise self._wrap(exc, "读取文件") from exc
        finally:
            await self._close_quietly(sandbox)

        if len(raw) > max_bytes:
            # 不静默截断：截断的 JSON / 二进制会让模型在一个坏文件上继续推理。
            # 文案写「至少」：真实大小从没下载过，len(raw) 只是我们取回的那 max_bytes+1 字节。
            # 专用子类让 HTTP 层能映射 413（基类路径照常把它当作普通沙箱失败）。
            raise SandboxFileTooLarge(
                f"文件过大：至少 {len(raw)} 字节，超过上限 {max_bytes} 字节。",
                size_bytes=len(raw),
                max_bytes=max_bytes,
            )
        return raw

    async def list_files(
        self, ref: str, workdir: str, *, owner_tag: str | None = None
    ) -> SandboxFileList:
        """在 `workdir` 下只读枚举文件，走既有 exec 通道、命令由服务端拼死。

        路径注入面堵法：目录只能是绝对路径（调用方传 `settings.sandbox_workdir` 拼出的
        目录，相对路径直接拒），拼命令时 `shlex.quote` 整段目录，剥离 shell 元字符的
        解释空间；`find` 的其余参数写死，只多了 `head` 封顶行数。目录不存在/为空时
        `find` 的 stderr 被丢掉、stdout 为空，按契约返回空列表（不区分两者）。
        exec 的工作目录不跟随被枚举目录：`find` 用绝对路径，目录不存在时也不会让
        execd 的 chdir 先一步失败、把「空目录」说成「环境坏了」。
        """
        if not workdir.startswith("/"):
            raise SandboxError("列文件失败：工作目录必须是绝对路径。")
        command = (
            f"find {shlex.quote(workdir)} -type f -printf '%s\\t%T@\\t%P\\n' "
            f"2>/dev/null | head -n {MAX_FILE_LIST_ENTRIES + 1}"
        )
        result = await self.exec(ref, command, timeout_s=30, owner_tag=owner_tag)
        # `_parse_file_list` 里超限行数也会把 truncated 置真；采集截断/超时同理。
        return _parse_file_list(
            result.stdout,
            workdir,
            output_truncated=result.output_truncated or result.timed_out,
        )

    async def destroy(self, ref: str, *, owner_tag: str | None = None) -> None:
        """幂等：机器已经不在时正常返回（回收循环会重复调用）。"""
        try:
            sandbox = await self._connect(ref, owner_tag)
        except SandboxNotFound:
            return
        try:
            await sandbox.destroy()
        except OpenSandboxError as exc:
            wrapped = self._wrap(exc, "销毁")
            if isinstance(wrapped, SandboxNotFound):
                return
            raise wrapped from exc
        finally:
            await self._close_quietly(sandbox)

    async def is_alive(self, ref: str) -> bool:
        """「还能用吗」而不是「记录还在吗」：连接（含 endpoint 解析）失败即视为不可用。"""
        try:
            sandbox = await self._connect(ref, owner_tag=None)
        except SandboxError:
            return False
        await self._close_quietly(sandbox)
        return True


def _seconds(value: int | float) -> Any:  # noqa: ANN401 - 返回 timedelta，参数是秒
    from datetime import timedelta

    return timedelta(seconds=float(value))
