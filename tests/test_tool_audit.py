"""工具审计：哈希/键名隐私契约、best-effort 落库、中央接线与管理端查询。

零基础设施：落库用假 session 捕获插入行；接线用假模型驱动真实 pydantic-ai 管线
（与 `tests/test_approval.py` 同一套 `_build_agent` 模式），能力链与生产装配一致
（闸门 → 审计 → 隔离）。这里锁的是「每次调用恰好记一行、来源与结果不错位、
参数只有哈希与键名」——错位不会报错，只会让审计表悄悄说谎。
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any, cast

import httpx
import pytest
from pydantic_ai import Agent, DeferredToolRequests, Tool
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel

from app import server
from app.api import tool_audit as tool_audit_api
from app.config import settings
from app.db import ToolAudit
from app.runtime.audit import ToolAuditCapability
from app.runtime.permissions import AgentRunDeps, reset_ceiling_cache
from app.runtime.scopes import (
    cache_scope,
    resolve_audit_identity,
    sandbox_scope,
    tool_audit_scope,
)
from app.services import tool_audit as tool_audit_service
from app.services.agent_factory import build_agent
from app.services.approval_flow import record_denied_tool_audits
from app.services.chat_service import build_resume_results_for
from app.services.tool_audit import extract_arg_keys, hash_tool_args, record_tool_audit
from app.tools.approval import ApprovalGate
from app.tools.guard import ToolErrorIsolation
from app.tools.registry import RiskLevel

USER_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def _open_permission_ceiling(monkeypatch):
    """放开权限上限：本文件测的是接线与落库，不是上限（与 test_approval 同理由）。"""
    monkeypatch.setattr(
        settings,
        "permission_ceiling",
        "read,write,execute,network,external,manage,dangerous",
    )
    reset_ceiling_cache()
    yield
    reset_ceiling_cache()


# ---------------------------------------------------------------------
# 哈希与键名（纯函数）：隐私契约的本体
# ---------------------------------------------------------------------
def test_hash_is_key_order_independent():
    """键序不同、空白不同但语义相同的入参必须同哈希——回放的 JSON 文本与 dict 形态是同一次调用。"""
    assert hash_tool_args({"b": 2, "a": 1}) == hash_tool_args({"a": 1, "b": 2})
    assert hash_tool_args('{"b": 2, "a": 1}') == hash_tool_args({"a": 1, "b": 2})
    # 嵌套对象同样排序：sort_keys 是递归的。
    assert hash_tool_args({"x": {"b": 1, "a": 2}}) == hash_tool_args({"x": {"a": 2, "b": 1}})


def test_hash_changes_when_any_value_changes():
    """任一值不同就该不同哈希：审计要能分辨「同一工具、两份参数」。"""
    assert hash_tool_args({"command": "ls"}) != hash_tool_args({"command": "rm -rf /"})
    assert hash_tool_args({"n": 1}) != hash_tool_args({"n": "1"})


def test_arg_keys_carry_names_only_never_values():
    """键名列表只出名字：值（可能是用户数据）一个字都不能漏进去。"""
    args = {"command": "SECRET-CMD", "timeout_s": 30}
    keys = extract_arg_keys(args)

    assert keys == ["command", "timeout_s"]
    assert "SECRET-CMD" not in repr(keys)
    assert "30" not in repr(keys)


def test_non_json_args_fall_back_to_raw_text_hash():
    """解析失败用原始文本哈希（不是 canonical 编码）：原文逐字节进 sha256。"""
    raw = "not json at all {"

    assert hash_tool_args(raw) == hashlib.sha256(raw.encode("utf-8")).hexdigest()
    assert extract_arg_keys(raw) == []


def test_empty_args_and_none_agree():
    """无参工具的 `{}` 与 `None`（历史里可能缺失）是同一次调用。"""
    assert hash_tool_args(None) == hash_tool_args({})
    assert extract_arg_keys(None) == []
    assert len(hash_tool_args({})) == 64


# ---------------------------------------------------------------------
# 落库 best-effort（假 session）
# ---------------------------------------------------------------------
class _CaptureSession:
    """只实现 record_tool_audit 用到的 add/commit，捕获插入行。"""

    def __init__(self, *, fail_commit: bool = False) -> None:
        self.added: list[ToolAudit] = []
        self.commits = 0
        self._fail_commit = fail_commit

    def add(self, row: ToolAudit) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        if self._fail_commit:
            raise RuntimeError("db down")
        self.commits += 1


class _SessionContext:
    def __init__(self, session: _CaptureSession) -> None:
        self._session = session

    async def __aenter__(self) -> _CaptureSession:
        return self._session

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


def _factory_for(session: _CaptureSession):
    return lambda: _SessionContext(session)


async def test_record_tool_audit_maps_fields_and_keeps_only_hash_and_keys():
    """字段映射 + 隐私：行里只有哈希与键名，参数原值（SECRET）任何列都不能出现。"""
    session = _CaptureSession()
    args = {"command": "SECRET-CMD", "path": "/home/sandbox/workspace/a.txt"}

    await record_tool_audit(
        USER_ID,
        "sess_audit-1",
        "sandbox_exec",
        risk_level="safe_write",
        approval_source="preauthorized",
        args=args,
        result_status="success",
        duration_ms=42,
        session_factory=_factory_for(session),
    )

    assert session.commits == 1
    assert len(session.added) == 1
    row = session.added[0]
    assert row.user_id == USER_ID
    assert row.conversation_id == "sess_audit-1"
    assert row.tool_name == "sandbox_exec"
    assert row.risk_level == "safe_write"
    assert row.approval_source == "preauthorized"
    assert row.result_status == "success"
    assert row.duration_ms == 42
    assert row.args_hash == hash_tool_args(args)
    assert row.arg_keys == ["command", "path"]
    rendered = " ".join(str(getattr(row, field)) for field in vars(row))
    assert "SECRET-CMD" not in rendered
    assert "/home/sandbox/workspace/a.txt" not in rendered


async def test_record_tool_audit_without_user_skips_without_opening_session():
    """无身份直接跳过、连 session 都不开：不为无身份调用编假用户。"""

    def must_not_open():
        raise AssertionError("不应为无身份调用开 session")

    await record_tool_audit(
        None,
        "sess_x",
        "tavily_search",
        approval_source="preauthorized",
        args={"query": "hi"},
        result_status="success",
        session_factory=must_not_open,
    )


async def test_record_tool_audit_swallows_open_and_commit_failures():
    """开 session 与 commit 失败都吞：已完成的执行不能因为审计失败而失败。"""

    def boom_factory():
        raise RuntimeError("connection refused")

    await record_tool_audit(
        USER_ID,
        None,
        "tavily_search",
        approval_source="preauthorized",
        args={},
        result_status="success",
        session_factory=boom_factory,
    )

    failing = _CaptureSession(fail_commit=True)
    await record_tool_audit(
        USER_ID,
        None,
        "tavily_search",
        approval_source="preauthorized",
        args={},
        result_status="error",
        session_factory=_factory_for(failing),
    )
    assert len(failing.added) == 1  # 试过插入（失败点在 commit），异常被吞


async def _cancel() -> None:
    raise asyncio.CancelledError


async def test_record_tool_audit_does_not_swallow_cancellation():
    """取消是例外：CancelledError 必须原样上抛，否则取消语义被吞掉。"""
    session = _CaptureSession()
    session.commit = _cancel  # type: ignore[method-assign]

    with pytest.raises(asyncio.CancelledError):
        await record_tool_audit(
            USER_ID,
            None,
            "tavily_search",
            approval_source="preauthorized",
            args={},
            result_status="success",
            session_factory=_factory_for(session),
        )


async def test_record_tool_audit_rejects_mismatched_source_result_pair():
    """来源×结果组合不合法（如 denied+success）在落库前挡下：CHECK 是兜底，这里先挡写错的调用方。"""

    def must_not_open():
        raise AssertionError("组合不合法时不应开 session")

    await record_tool_audit(
        USER_ID,
        None,
        "sandbox_exec",
        approval_source="denied",
        args={},
        result_status="success",
        session_factory=must_not_open,
    )


def test_resolve_audit_identity_fallback_chain():
    """身份解析优先级：审计作用域 > 沙箱作用域（双全时）> 缓存作用域（只有用户时）。"""
    assert resolve_audit_identity() == (None, None)

    with cache_scope(str(USER_ID)):
        assert resolve_audit_identity() == (USER_ID, None)
        with sandbox_scope(USER_ID, "sess_sb-1"):
            assert resolve_audit_identity() == (USER_ID, "sess_sb-1")
            with tool_audit_scope(USER_ID, "sess_audit-9"):
                assert resolve_audit_identity() == (USER_ID, "sess_audit-9")
            # 审计作用域对会话没要求：只给用户时 conversation 为空而不是回退到沙箱会话。
            with tool_audit_scope(USER_ID, None):
                assert resolve_audit_identity() == (USER_ID, None)


# ---------------------------------------------------------------------
# 接线：假模型驱动真实管线（闸门 → 审计 → 隔离，与生产装配同序）
# ---------------------------------------------------------------------
def _capture_records(monkeypatch) -> list[dict[str, Any]]:
    """把服务层落库函数换成捕获器：runtime 的延迟导入取到的就是这一份。

    捕获的是 record_tool_audit 的入参（哈希在服务层内才算）——这里验的是「谁在何处
    以什么来源/结果调用了落库」，哈希本身由上面的纯函数用例锁住。
    """
    captured: list[dict[str, Any]] = []

    async def fake_record(user_id, conversation_id, tool_name, **kwargs):  # noqa: ANN001, ANN202
        captured.append({"user_id": user_id, "conversation_id": conversation_id, "tool_name": tool_name, **kwargs})

    monkeypatch.setattr(tool_audit_service, "record_tool_audit", fake_record)
    return captured


def _agent_with_tool(
    tool: Any,
    *,
    tool_name: str | None = None,
    toolsets: list[Any] | None = None,
) -> Agent:
    """装配与生产同序的能力链 + 假模型：先发起一次工具调用，看到结果后收尾。"""
    name = tool_name or tool.name

    def model_fn(messages, info):  # noqa: ANN001, ANN202 - pydantic-ai 模型函数签名
        for message in messages:
            for part in message.parts:
                if isinstance(part, ToolReturnPart):
                    return ModelResponse(parts=[TextPart(f"已完成：{part.content}")])
        return ModelResponse(parts=[ToolCallPart(name, _CALL_ARGS[name], tool_call_id="call-fixed")])

    return Agent(
        FunctionModel(model_fn),
        deps_type=AgentRunDeps,
        tools=[tool] if toolsets is None else [],
        toolsets=toolsets or [],
        capabilities=[ApprovalGate(), ToolAuditCapability(), ToolErrorIsolation()],
        output_type=[str, DeferredToolRequests],
    )


_CALL_ARGS: dict[str, dict[str, Any]] = {}


def test_build_agent_installs_audit_between_gate_and_isolation():
    """生产装配必须挂上审计层且顺序正确：外侧才能看到隔离层改写后的终态。

    框架自带 capability（ToolSearch 等）会排在前面，所以只钉三者的相对顺序。
    """
    agent = build_agent("openai/gpt-4o")
    types = [type(cap) for cap in agent.root_capability.capabilities]

    assert ApprovalGate in types and ToolAuditCapability in types and ToolErrorIsolation in types
    assert types.index(ApprovalGate) < types.index(ToolAuditCapability) < types.index(ToolErrorIsolation)


EXECUTED: list[dict[str, Any]] = []


async def _write_tool(thing_id: int) -> str:
    """删除一条记录（不可撤销）。

    Args:
        thing_id: 记录 id
    """
    EXECUTED.append({"thing_id": thing_id})
    return f"deleted {thing_id}"


def _dangerous_tool() -> Tool:
    return Tool(
        _write_tool,
        name="write_tool",
        metadata={"risk_level": "dangerous", "permissions": []},
    )


@pytest.fixture(autouse=True)
def _reset_executed():
    EXECUTED.clear()
    _CALL_ARGS.clear()
    yield
    EXECUTED.clear()
    _CALL_ARGS.clear()


async def test_deferred_call_records_one_deferred_row_and_never_executes(monkeypatch):
    """需审批：闸门暂缓时记一行 deferred，本轮不执行、不记成功行。"""
    _CALL_ARGS["write_tool"] = {"thing_id": 7}
    captured = _capture_records(monkeypatch)
    agent = _agent_with_tool(_dangerous_tool())

    with tool_audit_scope(USER_ID, "sess_audit-2"):
        result = await agent.run("删掉 7", deps=AgentRunDeps())

    assert isinstance(result.output, DeferredToolRequests)
    assert EXECUTED == []
    assert [(r["approval_source"], r["result_status"]) for r in captured] == [("deferred", "deferred")]
    assert captured[0]["tool_name"] == "write_tool"
    assert captured[0]["risk_level"] == "dangerous"
    assert captured[0]["duration_ms"] is None
    assert captured[0]["user_id"] == USER_ID
    assert captured[0]["conversation_id"] == "sess_audit-2"


async def test_resume_approval_records_one_approved_success_row(monkeypatch):
    """续跑批准：真执行时由执行包装点记一行 approved+success（不在消费处另记）。

    一次调用全程两行：首轮 deferred、续跑 approved/success——两个时刻各一行，
    同一次执行不双记。
    """
    _CALL_ARGS["write_tool"] = {"thing_id": 7}
    captured = _capture_records(monkeypatch)
    agent = _agent_with_tool(_dangerous_tool())

    with tool_audit_scope(USER_ID, "sess_audit-3"):
        first = await agent.run("删掉 7", deps=AgentRunDeps())
        assert isinstance(first.output, DeferredToolRequests)
        history = first.all_messages()
        second = await agent.run(
            deps=AgentRunDeps(),
            message_history=history,
            deferred_tool_results=build_resume_results_for({"call-fixed": True}, history),
        )

    assert isinstance(second.output, str)
    assert EXECUTED == [{"thing_id": 7}]
    assert [(r["approval_source"], r["result_status"]) for r in captured] == [
        ("deferred", "deferred"),
        ("approved", "success"),
    ]
    assert captured[1]["args"] == {"thing_id": 7}
    assert isinstance(captured[1]["duration_ms"], int) and captured[1]["duration_ms"] >= 0


async def test_execution_failure_records_error_row(monkeypatch):
    """工具抛普通异常：隔离层降级成失败结果，审计记 preauthorized+error（恰好一行）。"""

    async def boom() -> str:
        """必失败的只读工具。"""
        raise RuntimeError("boom")

    _CALL_ARGS["boom_tool"] = {}
    captured = _capture_records(monkeypatch)
    tool = Tool(boom, name="boom_tool", metadata={"risk_level": "read_only", "permissions": []})
    agent = _agent_with_tool(tool)

    with tool_audit_scope(USER_ID, "sess_audit-4"):
        result = await agent.run("go", deps=AgentRunDeps())

    assert isinstance(result.output, str)
    assert [(r["approval_source"], r["result_status"]) for r in captured] == [("preauthorized", "error")]
    assert captured[0]["args"] == {}
    assert "RuntimeError" not in repr(captured)  # 异常类型/原文不进审计落库入参


async def test_sandbox_write_file_is_audited_through_the_central_wrap(monkeypatch):
    """沙箱工具走同一中央包装：真实注册的 `sandbox_write_file` 被调用一次、记一行 preauthorized。

    provider 与租约层换替身（与 test_sandbox_tools 同手法）；审计捕获器同时证明
    内容原文没有出现在任何落库入参里（只有 args 整体交给服务层哈希）。
    """
    from app.services import sandbox as sandbox_service
    from app.services.sandbox import lease_service
    from app.tools import get_registry
    from tests.test_sandbox_tools import WORKDIR, FakeLeaseService, FakeProvider

    events: list[str] = []
    provider = FakeProvider(events=events)
    sandbox_service.set_provider_for_tests(provider)
    fake_leases = FakeLeaseService(events=events)
    for name in (
        "ensure_for_scope",
        "touch",
        "record_command",
        "claim_for_reset",
        "mark_failed",
        "mark_vanished",
        "finish_reset",
    ):
        monkeypatch.setattr(lease_service, name, getattr(fake_leases, name))

    path = f"{WORKDIR}/audit-probe.txt"
    _CALL_ARGS["sandbox_write_file"] = {"path": path, "content": "SECRET-BODY"}
    captured = _capture_records(monkeypatch)
    tool = get_registry().get("sandbox_write_file")
    assert tool is not None
    agent = _agent_with_tool(tool)

    try:
        with (
            sandbox_scope(USER_ID, "sess_audit-sbx"),
            tool_audit_scope(USER_ID, "sess_audit-sbx"),
        ):
            result = await agent.run("写文件", deps=AgentRunDeps(permissions=frozenset({"write"})))
    finally:
        sandbox_service.set_provider_for_tests(None)

    assert isinstance(result.output, str)
    assert provider.writes and provider.writes[0]["path"] == path
    assert [(r["approval_source"], r["result_status"]) for r in captured] == [("preauthorized", "success")]
    row = captured[0]
    assert row["tool_name"] == "sandbox_write_file"
    assert row["risk_level"] == "safe_write"
    assert row["args"] == {"path": path, "content": "SECRET-BODY"}  # 交给服务层、只在内存里
    # 服务层最终只落这两个键名对应的哈希（见落库映射用例对 SECRET 原值的断言）。


async def test_mcp_toolset_tool_is_audited_through_the_same_wrap(monkeypatch):
    """MCP 工具经 toolset 调用走同一执行钩子：审计与内置工具同源，不需要单独补记。

    用进程内真 MCP server（与 test_mcp_client 同手法）包一层风险注解层，模型发起一次
    带前缀的调用；权限预授予 `external` 时应是 preauthorized+success 一行。
    """
    from pydantic_ai.mcp import MCPToolset

    from app.tools.mcp_client import RiskAnnotatingToolset, _exposed_prefix
    from tests.test_mcp_client import make_mcp_server

    server_mcp = make_mcp_server("demo")
    exposed = RiskAnnotatingToolset(
        MCPToolset(server_mcp, id="demo").prefixed(_exposed_prefix("demo")),
        server="demo",
        risk_level="safe_write",
    )
    _CALL_ARGS["demo__echo"] = {"text": "hello-audit"}
    captured = _capture_records(monkeypatch)
    agent = _agent_with_tool(None, tool_name="demo__echo", toolsets=[exposed])

    with tool_audit_scope(USER_ID, "sess_audit-mcp"):
        result = await agent.run("echo", deps=AgentRunDeps(permissions=frozenset({"external"})))

    assert isinstance(result.output, str)
    assert "echo:hello-audit" in result.output or "已完成" in result.output
    assert [(r["tool_name"], r["approval_source"], r["result_status"]) for r in captured] == [
        ("demo__echo", "preauthorized", "success")
    ]
    assert captured[0]["risk_level"] == "safe_write"
    assert captured[0]["args"] == {"text": "hello-audit"}


# ---------------------------------------------------------------------
# 续跑拒绝（决定消费处）
# ---------------------------------------------------------------------
class _DenyCatalog:
    def describe(self, name: str):
        levels = {"sandbox_exec": RiskLevel.SAFE_WRITE, "tavily_search": RiskLevel.READ_ONLY}
        return (f"{name} 说明", levels.get(name))

    def describe_permissions(self, name: str):
        return ([], [])


def _pending_history() -> list:
    return [
        ModelRequest(parts=[UserPromptPart(content="执行")]),
        ModelResponse(
            parts=[
                ToolCallPart("sandbox_exec", {"command": "SECRET-CMD"}, tool_call_id="c1"),
                ToolCallPart("tavily_search", {"query": "查新闻"}, tool_call_id="c2"),
            ]
        ),
    ]


async def test_denied_decisions_record_denied_rows_and_approved_ones_do_not():
    """消费处逐条落 denied：显式拒绝与缺失决定（=拒绝）各一行，批准的不在这里记。"""
    session = _CaptureSession()

    recorded = await record_denied_tool_audits(
        {"c1": False},  # c2 缺失 → 按拒绝（与 build_resume_results_for 同口径）
        _pending_history(),
        user_id=USER_ID,
        conversation_id="sess_audit-deny",
        catalog=_DenyCatalog(),
        session_factory=_factory_for(session),
    )

    assert recorded == 2
    assert [(row.tool_name, row.approval_source, row.result_status) for row in session.added] == [
        ("sandbox_exec", "denied", "denied"),
        ("tavily_search", "denied", "denied"),
    ]
    denied_exec, denied_search = session.added
    assert denied_exec.risk_level == "safe_write"
    assert denied_exec.duration_ms is None
    assert denied_exec.arg_keys == ["command"]
    assert denied_exec.args_hash == hash_tool_args({"command": "SECRET-CMD"})
    assert "SECRET-CMD" not in denied_exec.args_hash
    assert denied_search.conversation_id == "sess_audit-deny"

    approved_session = _CaptureSession()
    recorded_approved_mix = await record_denied_tool_audits(
        {"c1": True, "c2": False},
        _pending_history(),
        user_id=USER_ID,
        conversation_id="sess_audit-deny",
        catalog=_DenyCatalog(),
        session_factory=_factory_for(approved_session),
    )

    assert recorded_approved_mix == 1
    assert [row.tool_name for row in approved_session.added] == ["tavily_search"]


# ---------------------------------------------------------------------
# 管理端查询：过滤、分页形状与守卫
# ---------------------------------------------------------------------
class _FakeScalars:
    def __init__(self, rows: list[ToolAudit]) -> None:
        self._rows = rows

    def all(self) -> list[ToolAudit]:
        return self._rows


class _FakeListSession:
    """按序回放 count 行数与列表行，并记录语句（断言过滤形状用）。"""

    def __init__(self, *, total: int, rows: list[ToolAudit]) -> None:
        self._total = total
        self._rows = rows
        self.statements: list[Any] = []

    async def scalar(self, statement: Any) -> int:
        self.statements.append(statement)
        return self._total

    async def scalars(self, statement: Any) -> _FakeScalars:
        self.statements.append(statement)
        return _FakeScalars(self._rows)


def _audit_row(tool_name: str = "sandbox_exec", **overrides: Any) -> ToolAudit:
    row = ToolAudit(
        user_id=USER_ID,
        conversation_id="sess_audit-q",
        tool_name=tool_name,
        risk_level="safe_write",
        approval_source="preauthorized",
        args_hash=hash_tool_args({"command": "ls"}),
        arg_keys=["command"],
        result_status="success",
        duration_ms=3,
    )
    row.id = overrides.pop("id", 1)
    for key, value in overrides.items():
        setattr(row, key, value)
    if not hasattr(row, "created_at") or row.created_at is None:
        row.created_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    return row


async def test_list_tool_audits_applies_filters_and_shapes_page():
    """过滤参数真进语句、响应是 items+total+limit+offset，且行上只有哈希与键名。"""
    session = _FakeListSession(total=7, rows=[_audit_row()])
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = datetime(2027, 1, 1, tzinfo=timezone.utc)

    page = await tool_audit_api.list_tool_audits(
        user_id=USER_ID,
        tool_name="sandbox_exec",
        approval_source="denied",
        created_from=start,
        created_to=end,
        limit=5,
        offset=10,
        session=cast(Any, session),
    )

    assert page.total == 7
    assert page.limit == 5
    assert page.offset == 10
    assert len(page.items) == 1
    item = page.items[0]
    assert item.tool_name == "sandbox_exec"
    assert item.arg_keys == ["command"]
    assert item.args_hash == hash_tool_args({"command": "ls"})
    assert len(session.statements) == 2
    for statement in session.statements:
        params = statement.compile().params
        sql = str(statement.compile()).lower()
        assert "tool_audit" in sql
        assert USER_ID in params.values()
        assert "sandbox_exec" in params.values()
        assert "denied" in params.values()
        assert start in params.values() and end in params.values()


async def test_list_tool_audits_without_filters_queries_all():
    """不带过滤时不加多余条件：管理端默认翻全量（最新在前由排序保证）。"""
    session = _FakeListSession(total=0, rows=[])

    page = await tool_audit_api.list_tool_audits(
        user_id=None,
        tool_name=None,
        approval_source=None,
        created_from=None,
        created_to=None,
        limit=50,
        offset=0,
        session=cast(Any, session),
    )

    assert page.total == 0
    assert page.items == []
    assert page.limit == 50 and page.offset == 0


def _dependant_calls(dependant: Any) -> list[Any]:
    calls = [dep.call for dep in dependant.dependencies]
    for dep in dependant.dependencies:
        calls.extend(_dependant_calls(dep))
    return calls


def test_tool_audit_route_carries_admin_guard():
    """守卫必须真的挂在路由上：删掉依赖时直接调用处理函数的用例仍全绿，只有这层能发现。"""
    from app.services.auth import current_admin
    from tests.test_server import _iter_effective_routes

    calls_by_path = {
        route.path: _dependant_calls(route.dependant)
        for route in _iter_effective_routes(server.app.routes)
        if getattr(route, "path", None) == "/api/admin/tool-audit"
    }

    assert current_admin in calls_by_path["/api/admin/tool-audit"]


async def test_tool_audit_endpoint_requires_login_anonymously():
    """匿名访问必须 401（与其它 admin 端点同一闸门），普通用户端没有这个入口。"""
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/admin/tool-audit")
        assert response.status_code == 401
