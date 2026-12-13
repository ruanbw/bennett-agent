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
from app.api.sandbox import sandbox_artifacts, sandbox_commands, sandbox_status
from app.config import settings
from app.schemas import chat as chat_schemas
from app.schemas import sandbox as sandbox_schemas
from app.schemas.sandbox import SandboxCommandEntry, SandboxCommandsResponse
from app.services.sandbox.lease import CommandView, LeaseView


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


def _lease_view(
    *,
    lease_id: str,
    state: str = "ready",
    artifact_uri: str | None = None,
    hard_expires_at: datetime | None = None,
) -> LeaseView:
    """状态/产物端点只读这几个字段，其余给固定值。"""
    return LeaseView(
        id=lease_id,
        user_id=uuid.uuid4(),
        session_id="sess_status0001",
        provider="fake",
        provider_ref="fake-1",
        state=state,
        artifact_uri=artifact_uri,
        hard_expires_at=hard_expires_at,
    )


async def test_sandbox_status_keeps_a_live_lease_without_artifacts(monkeypatch):
    """刚建好、还没导出过的机器不是 404：`artifact_uri` 为空只表示「暂无产物」。"""
    fresh = _lease_view(lease_id="sbx_fresh", state="ready")
    looked_up: list[str] = []

    async def fake_latest(session, *, user_id):  # noqa: ANN001, ANN202
        return fresh

    async def fake_artifact(session, *, user_id):  # noqa: ANN001, ANN202
        looked_up.append("artifact")
        return None

    monkeypatch.setattr(settings, "sandbox_enabled", True)
    monkeypatch.setattr(sandbox_api, "get_latest_lease", fake_latest)
    monkeypatch.setattr(sandbox_api, "get_latest_artifact_lease", fake_artifact)

    response = await sandbox_status(
        session_id="sess_status0001",
        user=SimpleNamespace(id=fresh.user_id),  # type: ignore[arg-type]
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert looked_up == ["artifact"], "最新租约没有产物时才回查更早的带产物租约"
    assert response.state == "ready"
    assert response.expires_at is None
    assert response.artifact_uri is None


async def test_sandbox_status_reports_the_new_state_with_the_older_artifact_uri(monkeypatch):
    """回收后重建：状态看最新租约，产物键从旧的带产物租约补上。"""
    expires = datetime(2026, 10, 28, 10, 0, tzinfo=timezone.utc)
    newer = _lease_view(lease_id="sbx_new", state="provisioning", hard_expires_at=expires)
    older = _lease_view(
        lease_id="sbx_old",
        state="destroyed",
        artifact_uri="sbx-artifacts/user/sbx_old/workspace.tar.gz",
    )

    async def fake_latest(session, *, user_id):  # noqa: ANN001, ANN202
        return newer

    async def fake_artifact(session, *, user_id):  # noqa: ANN001, ANN202
        return older

    monkeypatch.setattr(settings, "sandbox_enabled", True)
    monkeypatch.setattr(sandbox_api, "get_latest_lease", fake_latest)
    monkeypatch.setattr(sandbox_api, "get_latest_artifact_lease", fake_artifact)

    response = await sandbox_status(
        session_id="sess_status0001",
        user=SimpleNamespace(id=newer.user_id),  # type: ignore[arg-type]
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert response.state == newer.state
    assert response.expires_at == expires
    assert response.artifact_uri == older.artifact_uri


async def test_sandbox_artifacts_uses_the_most_recent_lease_with_artifacts(monkeypatch):
    """最新租约是空机器时，清单仍取旧的带产物租约：桶里的文件不能失去下载入口。"""
    newer = _lease_view(lease_id="sbx_new", state="ready")
    older = _lease_view(
        lease_id="sbx_old",
        state="destroyed",
        artifact_uri="sbx-artifacts/user/sbx_old/workspace.tar.gz",
    )
    described: list[str] = []

    async def fake_latest(session, *, user_id):  # noqa: ANN001, ANN202
        return newer

    async def fake_artifact(session, *, user_id):  # noqa: ANN001, ANN202
        return older

    async def fake_describe(artifact_uri):  # noqa: ANN001, ANN202
        described.append(artifact_uri)
        return []

    monkeypatch.setattr(settings, "sandbox_enabled", True)
    monkeypatch.setattr(sandbox_api, "get_latest_lease", fake_latest)
    monkeypatch.setattr(sandbox_api, "get_latest_artifact_lease", fake_artifact)
    monkeypatch.setattr(sandbox_api, "_describe_artifacts", fake_describe)

    response = await sandbox_artifacts(
        session_id="sess_status0001",
        user=SimpleNamespace(id=newer.user_id),  # type: ignore[arg-type]
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert described == [older.artifact_uri]
    assert response.lease_id == older.id
    assert response.state == older.state
    assert response.artifacts == []


async def test_sandbox_artifacts_returns_empty_when_no_lease_has_artifacts(monkeypatch):
    """从未导出过产物：200 + 空清单，`lease_id` / `state` 都为 null（与「已销毁但导出失败」区分）。"""
    newer = _lease_view(lease_id="sbx_new", state="ready")

    async def fake_latest(session, *, user_id):  # noqa: ANN001, ANN202
        return newer

    async def fake_artifact(session, *, user_id):  # noqa: ANN001, ANN202
        return None

    async def fail_describe(artifact_uri):  # noqa: ANN001, ANN202
        raise AssertionError("没有产物键时不该探测对象存储")

    monkeypatch.setattr(settings, "sandbox_enabled", True)
    monkeypatch.setattr(sandbox_api, "get_latest_lease", fake_latest)
    monkeypatch.setattr(sandbox_api, "get_latest_artifact_lease", fake_artifact)
    monkeypatch.setattr(sandbox_api, "_describe_artifacts", fail_describe)

    response = await sandbox_artifacts(
        session_id="sess_status0001",
        user=SimpleNamespace(id=newer.user_id),  # type: ignore[arg-type]
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert response.session_id == "sess_status0001"
    assert response.lease_id is None
    assert response.state is None
    assert response.artifacts == []
