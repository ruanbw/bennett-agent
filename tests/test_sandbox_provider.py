"""provider 契约的三条硬边界：容量判定不看错误文案、单次执行上限必须小于整轮预算、
读文件只能下载有上限的字节数。

零基础设施：SDK 的 `Sandbox.create` / `Sandbox.connect` 换成替身，一个请求都不发。这三条都是
「改错也照样跑、只有出事故时才看得见」的边界（池满被说成暂时不可用、整轮先中止、API 进程 OOM），
所以用断言钉住而不是靠注释。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from opensandbox.exceptions import SandboxApiException, SandboxRateLimitException

from app.services.chat_service import TOTAL_STREAM_BUDGET_SECONDS
from app.services.sandbox import MAX_EXEC_TIMEOUT_S
from app.services.sandbox import opensandbox as provider_module
from app.services.sandbox.base import SandboxCapacityError, SandboxError, SandboxSpec
from app.services.sandbox.opensandbox import OpenSandboxProvider
from app.tools import SANDBOX_TOOL_TIMEOUT_SECONDS

SPEC = SandboxSpec(
    lease_id="sbx_00000000000000000000000000000000",
    template="bennett-sandbox",
    template_version="test",
    owner_tag="deadbeefdeadbeef",
    cpu=1.0,
    memory_mb=512,
)

#: 不连任何真实服务：`_config()` 只把这个地址塞进 `ConnectionConfig`，而 `create` 已被替身接管。
SERVER_URL = "http://sandbox.invalid"


def _fail_create_with(monkeypatch, error: Exception) -> None:
    """让 `Sandbox.create` 抛指定异常（建机路径上唯一有分支的地方就是它）。"""

    class _FailingSandbox:
        @staticmethod
        async def create(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401, ARG005
            raise error

    monkeypatch.setattr(provider_module, "Sandbox", _FailingSandbox)


async def _create(monkeypatch, error: Exception) -> None:
    _fail_create_with(monkeypatch, error)
    await OpenSandboxProvider(base_url=SERVER_URL).create(SPEC)


# ---------------------------------------------------------------------
# ① 容量不足按结构化字段判，不靠文案
# ---------------------------------------------------------------------
async def test_rate_limit_exception_is_reported_as_capacity(monkeypatch):
    """SDK 对 429 抛 `SandboxRateLimitException`：类型本身就是「池满」的证据。"""
    with pytest.raises(SandboxCapacityError):
        await _create(monkeypatch, SandboxRateLimitException("too many requests"))


async def test_429_status_is_capacity_even_without_the_rate_limit_type(monkeypatch):
    """只看类型不够：SDK 的不同版本/网关可能只给 `status_code=429`。"""
    with pytest.raises(SandboxCapacityError):
        await _create(monkeypatch, SandboxApiException("server said no", status_code=429))


async def test_capacity_wording_is_still_recognized(monkeypatch):
    """兜底子串：部分网关把「no capacity」包成 500 + 纯文本 body，那时只剩文案可看。"""
    with pytest.raises(SandboxCapacityError):
        await _create(monkeypatch, SandboxApiException("create failed: no capacity left", status_code=500))


async def test_other_create_failures_are_not_reported_as_capacity(monkeypatch):
    """非容量失败必须保持「执行环境暂时不可用」：说成池满会让模型以为等一等就好。"""
    with pytest.raises(SandboxError) as exc_info:
        await _create(monkeypatch, SandboxApiException("image pull failed", status_code=500))

    assert not isinstance(exc_info.value, SandboxCapacityError)


# ---------------------------------------------------------------------
# ② 单次执行上限 < 整轮预算
# ---------------------------------------------------------------------
def test_exec_timeout_stays_below_the_round_budget():
    """一轮对话总共只有 `TOTAL_STREAM_BUDGET_SECONDS`，比它更长的「上限」是不可达的假承诺。

    超预算时流式先抛 `StreamTimeoutError`，模型看到的是一句「生成超时」，工具里的中文建议
    一句都到不了，而容器里的进程还在跑。
    """
    assert MAX_EXEC_TIMEOUT_S < TOTAL_STREAM_BUDGET_SECONDS
    # 外层防线要大于内部上限（否则内部文案不可达），同时也在整轮预算之内（否则整轮先中止）。
    assert MAX_EXEC_TIMEOUT_S < SANDBOX_TOOL_TIMEOUT_SECONDS < TOTAL_STREAM_BUDGET_SECONDS


# ---------------------------------------------------------------------
# ③ get_file 只下载 max_bytes+1 字节
# ---------------------------------------------------------------------
OWNER = "deadbeefdeadbeef"
REF = "sbx_00000000000000000000000000000001"
REMOTE_PATH = "/home/sandbox/workspace/big.bin"


class _FakeFilesystem:
    """按 `Range: bytes=0-N` 只回 N+1 字节：真实 execd 的区间两端都含，行为要一致，
    否则「多取 1 字节判超限」的推理在替身上验证不了。"""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    async def read_bytes(self, path: str, *, range_header: str | None = None) -> bytes:
        self.calls.append({"path": path, "range_header": range_header})
        if range_header is None:
            # 没有 Range 时返回全量——旧实现的路径。测试里出现它说明又退回了「先全量下载」。
            return self.payload
        end = int(range_header.removeprefix("bytes=0-"))
        return self.payload[: end + 1]


class _FakeSandbox:
    """只实现 `get_file` 真正用到的那几个方法；归属校验读 `get_info().metadata["owner"]`。"""

    def __init__(self, payload: bytes) -> None:
        self.files = _FakeFilesystem(payload)
        self.closed = False

    async def get_info(self) -> Any:  # noqa: ANN401 - SDK 模型，只用到 metadata
        return SimpleNamespace(metadata={"owner": OWNER})

    async def close(self) -> None:
        self.closed = True


def _install_fake_sandbox(monkeypatch, sandbox: _FakeSandbox) -> None:
    class _ConnectingSandbox:
        @staticmethod
        async def connect(ref: str, **kwargs: Any) -> Any:  # noqa: ANN401, ARG004
            return sandbox

    monkeypatch.setattr(provider_module, "Sandbox", _ConnectingSandbox)


async def test_get_file_downloads_only_the_first_max_bytes_plus_one(monkeypatch):
    """下载量必须由我们控制，而不是由沙箱里的文件大小控制。

    旧实现先 `read_bytes(path)` 全量下载再比长度：模型只要在沙箱里生成一个 2GB 文件，
    一次 `sandbox_read_file` 就能把 API 进程读成 OOM。多取 1 字节是为了区分
    「刚好等于上限」（合法）与「确实超限」。
    """
    sandbox = _FakeSandbox(b"x" * 4_096)
    _install_fake_sandbox(monkeypatch, sandbox)

    with pytest.raises(SandboxError) as exc_info:
        await OpenSandboxProvider(base_url=SERVER_URL).get_file(REF, REMOTE_PATH, max_bytes=10, owner_tag=OWNER)

    assert sandbox.files.calls == [{"path": REMOTE_PATH, "range_header": "bytes=0-10"}]
    # 超限仍然是「报错而不是截断」：半截 JSON / 二进制会让模型在坏文件上继续推理。
    message = str(exc_info.value)
    assert "文件过大" in message and "上限 10 字节" in message
    assert sandbox.closed is True


async def test_get_file_returns_the_whole_file_when_it_fits(monkeypatch):
    """刚好等于上限的文件是合法的：`bytes=0-N` 回 N+1 字节，len(raw) > max_bytes 才判超限。"""
    payload = b"0123456789"
    sandbox = _FakeSandbox(payload)
    _install_fake_sandbox(monkeypatch, sandbox)

    raw = await OpenSandboxProvider(base_url=SERVER_URL).get_file(REF, REMOTE_PATH, max_bytes=10, owner_tag=OWNER)

    assert raw == payload
    assert sandbox.files.calls == [{"path": REMOTE_PATH, "range_header": "bytes=0-10"}]


# ---------------------------------------------------------------------
# ④ 命令输出在采集层封顶，不依赖渲染层事后截断
# ---------------------------------------------------------------------
class _FakeCommands:
    """按真实 SDK 的 handler 形状回放分片；记录 `skip_accumulation` 是否被设置。"""

    def __init__(self, chunks: list[str]) -> None:
        self.chunks = chunks
        self.handlers: Any = None

    async def run(self, command: str, *, opts: Any = None, handlers: Any = None) -> Any:  # noqa: ANN401, ARG002
        self.handlers = handlers
        for chunk in self.chunks:
            await handlers.on_stdout(SimpleNamespace(text=chunk))
        return SimpleNamespace(exit_code=0, error=None, logs=SimpleNamespace(stdout=[], stderr=[]))


class _ExecSandbox:
    def __init__(self, chunks: list[str]) -> None:
        self.commands = _FakeCommands(chunks)
        self.closed = False

    async def get_info(self) -> Any:  # noqa: ANN401
        return SimpleNamespace(metadata={"owner": OWNER})

    async def close(self) -> None:
        self.closed = True


async def test_exec_caps_output_and_disables_sdk_accumulation(monkeypatch):
    """一条 `yes` 不能把 API 进程读成 OOM。

    SDK 默认把每个分片 append 进 `execution.logs`；只在渲染层截断等于先花掉几百 MB 再扔。
    这里断言采集层传了 `skip_accumulation=True`，且 20 万分片只留头 32k + 尾 16k。
    """
    sandbox = _ExecSandbox(["a" * 10_000] * 20)
    _install_fake_sandbox(monkeypatch, sandbox)  # type: ignore[arg-type]

    result = await OpenSandboxProvider(base_url=SERVER_URL).exec(REF, "yes", timeout_s=1, owner_tag=OWNER)

    assert sandbox.commands.handlers.skip_accumulation is True
    assert len(result.stdout) == provider_module.CAPTURED_HEAD_CHARS + provider_module.CAPTURED_TAIL_CHARS
    assert result.stdout_bytes == 200_000
    assert result.output_truncated is True
    # 审计拿到的是真实字节数，不是截断后的 48KB。
    assert result.output_bytes == 200_000
    assert sandbox.closed is True


async def test_exec_keeps_everything_up_to_the_head_and_tail_capacity(monkeypatch):
    """32k~48k 之间只是超过头容量，并没有丢内容；尾部必须拼回去。"""
    sandbox = _ExecSandbox(["a" * 30_000, "b" * 10_000])
    _install_fake_sandbox(monkeypatch, sandbox)  # type: ignore[arg-type]

    result = await OpenSandboxProvider(base_url=SERVER_URL).exec(REF, "cat", timeout_s=1, owner_tag=OWNER)

    assert result.stdout == "a" * 30_000 + "b" * 10_000
    assert result.output_truncated is False
    assert result.stdout_bytes == 40_000


async def test_exec_keeps_small_output_byte_for_byte(monkeypatch):
    sandbox = _ExecSandbox(["hello\n", "world\n"])
    _install_fake_sandbox(monkeypatch, sandbox)  # type: ignore[arg-type]

    result = await OpenSandboxProvider(base_url=SERVER_URL).exec(REF, "printf", timeout_s=1, owner_tag=OWNER)

    assert result.stdout == "hello\nworld\n"
    assert result.output_truncated is False
    assert result.stdout_bytes == len(b"hello\nworld\n")
