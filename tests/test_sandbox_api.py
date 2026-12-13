"""沙箱客户端契约：两份 `SESSION_ID_PATTERN` 必须逐字一致。

`app/schemas/chat.py` 与 `app/schemas/sandbox.py` 各持一份常量（各属其请求契约，不共用模块），
分叉的后果是「聊天能用、环境永远不续命」：聊天收下 `sess_xxx`，心跳与状态查询却 422，
前端拿不到状态就只能一直显示「正在开机」，而机器早已被空闲回收。
"""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import app.api.sandbox as sandbox_api
from app.api.sandbox import sandbox_commands
from app.config import settings
from app.schemas import chat as chat_schemas
from app.schemas import sandbox as sandbox_schemas
from app.schemas.sandbox import SandboxCommandEntry, SandboxCommandsResponse
from app.services.sandbox.lease import CommandView


def test_session_id_pattern_is_identical_to_the_chat_contract():
    assert sandbox_schemas.MAX_SESSION_ID_CHARS == chat_schemas.MAX_SESSION_ID_CHARS
    assert sandbox_schemas.SESSION_ID_PATTERN == chat_schemas.SESSION_ID_PATTERN


def test_sandbox_commands_pagination_bounds_match_the_panel_contract():
    """limit 默认 50、上限 200，offset 不为负：与现有端点惯例一致，面板一页足够。"""
    # 直接调函数（绕过 FastAPI 注入）时用签名上的 Query 默认值钉边界。
    import inspect

    signature = inspect.signature(sandbox_commands)
    limit = signature.parameters["limit"].default
    offset = signature.parameters["offset"].default

    assert limit.default == 50
    assert [item.ge for item in limit.metadata if hasattr(item, "ge")] == [1]
    assert [item.le for item in limit.metadata if hasattr(item, "le")] == [200]
    assert offset.default == 0
    assert [item.ge for item in offset.metadata if hasattr(item, "ge")] == [0]


async def test_sandbox_commands_maps_repo_rows_and_filters_by_current_user(monkeypatch):
    """端点只把当前登录用户的 id 传给仓储，并把 CommandView 整形进响应模型。"""
    user_id = uuid.uuid4()
    created = datetime(2026, 10, 28, 10, 0, tzinfo=timezone.utc)
    seen: dict[str, object] = {}

    async def fake_list(session, *, user_id, limit, offset):  # noqa: ANN001, ANN202
        seen.update(session=session, user_id=user_id, limit=limit, offset=offset)
        return (
            [
                CommandView(
                    seq=2,
                    command="pwd",
                    exit_code=None,
                    duration_ms=42,
                    output_bytes=7,
                    output_head="/home/sandbox/workspace",
                    truncated=False,
                    created_at=created,
                )
            ],
            9,
        )

    monkeypatch.setattr(settings, "sandbox_enabled", True)
    monkeypatch.setattr(sandbox_api, "list_commands_for_user", fake_list)

    response = await sandbox_commands(
        session_id="sess_commands0001",
        limit=20,
        offset=5,
        user=SimpleNamespace(id=user_id),  # type: ignore[arg-type]
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert seen["user_id"] == user_id
    assert seen["limit"] == 20
    assert seen["offset"] == 5
    assert response.session_id == "sess_commands0001"
    assert response.total == 9
    assert response.commands == [
        SandboxCommandEntry(
            seq=2,
            command="pwd",
            exit_code=None,
            duration_ms=42,
            output_bytes=7,
            output_head="/home/sandbox/workspace",
            truncated=False,
            created_at=created,
        )
    ]
    # 响应模型只暴露任务列出的八个字段，不把 lease_id 等服务端句柄带出去。
    assert set(response.commands[0].model_dump()) == {
        "seq",
        "command",
        "exit_code",
        "duration_ms",
        "output_bytes",
        "output_head",
        "truncated",
        "created_at",
    }
    assert isinstance(response, SandboxCommandsResponse)


async def test_sandbox_commands_returns_404_when_sandbox_disabled(monkeypatch):
    """未启用沙箱时与其他端点一致：404「未启用执行环境」，且不查库。"""
    monkeypatch.setattr(settings, "sandbox_enabled", False)

    async def fail_list(*args, **kwargs):  # noqa: ANN001, ANN202
        raise AssertionError("沙箱禁用时不该查命令历史")

    monkeypatch.setattr(sandbox_api, "list_commands_for_user", fail_list)

    with pytest.raises(HTTPException) as excinfo:
        await sandbox_commands(
            session_id="sess_commands0001",
            limit=50,
            offset=0,
            user=SimpleNamespace(id=uuid.uuid4()),  # type: ignore[arg-type]
            session=SimpleNamespace(),  # type: ignore[arg-type]
        )

    assert excinfo.value.status_code == 404
    assert excinfo.value.detail == "未启用执行环境"
