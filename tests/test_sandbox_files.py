"""活文件浏览/下载与立即导出：路径不逃出工作目录、列表截断如实标记、下载错误映射不漏 provider 细节。

零基础设施：provider、租约仓库与对象存储描述全用替身，直接调端点函数（与 `test_sandbox_api.py`
同模式）。路径穿越用例锁的是硬要求——任何新端点的 `path` 都不许逃出 `sandbox_workdir`。
"""

from __future__ import annotations

import asyncio
import shlex
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

import app.api.sandbox as sandbox_api
from app.api.sandbox import (
    MAX_DOWNLOAD_BYTES,
    sandbox_export_now,
    sandbox_file_download,
    sandbox_files,
)
from app.config import settings
from app.schemas.sandbox import SandboxArtifact
from app.services.sandbox.base import (
    MAX_FILE_LIST_ENTRIES,
    SandboxFileEntry,
    SandboxFileList,
    SandboxFileTooLarge,
    SandboxNotFound,
    owner_tag,
)
from app.services.sandbox.lease import LeaseView
from app.services.sandbox.opensandbox import OpenSandboxProvider, _parse_file_list

SESSION_ID = "sess_files00000001"
USER_ID = uuid.UUID(int=7)
WORKDIR = settings.sandbox_workdir.rstrip("/")


def _lease(*, provider_ref: str | None = "ref-1", artifact_uri: str | None = None) -> LeaseView:
    return LeaseView(
        id="sbx_files_lease",
        user_id=USER_ID,
        session_id=SESSION_ID,
        provider="fake",
        provider_ref=provider_ref,
        state="ready",
        artifact_uri=artifact_uri,
    )


class _FakeProvider:
    """只实现本批三个端点真正用到的动作；其余契约方法留空因为本文件根本不调它们。"""

    name = "fake"

    def __init__(self) -> None:
        self.list_calls: list[dict[str, Any]] = []
        self.read_calls: list[dict[str, Any]] = []
        self.list_result = SandboxFileList()
        self.list_error: Exception | None = None
        self.file_content = b"hello"
        self.read_error: Exception | None = None

    async def list_files(self, ref: str, workdir: str, *, owner_tag: str | None = None) -> SandboxFileList:
        self.list_calls.append({"ref": ref, "workdir": workdir, "owner_tag": owner_tag})
        if self.list_error is not None:
            raise self.list_error
        return self.list_result

    async def get_file(self, ref: str, path: str, *, max_bytes: int, owner_tag: str | None = None) -> bytes:
        self.read_calls.append({"ref": ref, "path": path, "max_bytes": max_bytes, "owner_tag": owner_tag})
        if self.read_error is not None:
            raise self.read_error
        return self.file_content


def _install(monkeypatch, *, lease: LeaseView | None, provider: _FakeProvider) -> None:
    monkeypatch.setattr(settings, "sandbox_enabled", True)

    async def fake_active_lease(session, *, user_id):  # noqa: ANN001, ANN202, ARG001
        assert user_id == USER_ID
        return lease

    monkeypatch.setattr(sandbox_api, "get_active_lease", fake_active_lease)
    monkeypatch.setattr(sandbox_api, "get_provider", lambda: provider)


def _user() -> Any:
    return SimpleNamespace(id=USER_ID)


# ---------------------------------------------------------------------
# provider 列表解析
# ---------------------------------------------------------------------
def test_parse_file_list_reads_size_mtime_and_relative_path():
    stdout = "123\t1767225600.5\tdata/report.csv\n0\t1767225601\ttop.txt\n"
    result = _parse_file_list(stdout, WORKDIR)
    assert result.truncated is False
    assert result.entries == (
        SandboxFileEntry(
            path="data/report.csv",
            size_bytes=123,
            modified_at=datetime.fromtimestamp(1767225600.5, tz=timezone.utc),
        ),
        SandboxFileEntry(
            path="top.txt",
            size_bytes=0,
            modified_at=datetime.fromtimestamp(1767225601, tz=timezone.utc),
        ),
    )


def test_parse_file_list_skips_bad_lines_and_paths_outside_root():
    stdout = (
        "\n".join(
            [
                "garbage line without tabs",
                "notanumber\t1.0\tbad-size.txt",
                "-5\t1.0\tnegative.txt",
                "10\t1.0\t" + WORKDIR + "/kept.txt",  # 绝对写法在根下时兼容剥前缀
                "10\t1.0\t/etc/passwd",  # 根外绝对路径：跳过
                "10\t1.0\t../escape.txt",  # 逃逸相对路径：跳过
                "10\tnot-a-time\tbad-time.txt",  # mtime 解析不了只丢时间，不丢条目
                "10\t1.0\t",  # 空路径
                "",  # 空行（采集截断拼接处最常见的形态）
            ]
        )
        + "\n"
    )
    result = _parse_file_list(stdout, WORKDIR)
    assert [entry.path for entry in result.entries] == ["kept.txt", "bad-time.txt"]
    assert result.entries[1].modified_at is None
    assert result.truncated is False


def test_parse_file_list_marks_truncated_over_the_limit_and_on_capture_truncation():
    lines = "".join(f"{i}\t1.0\tf{i}.txt\n" for i in range(6))
    over = _parse_file_list(lines, WORKDIR, limit=3)
    assert len(over.entries) == 3
    assert over.truncated is True

    captured = _parse_file_list("1\t1.0\ta.txt\n", WORKDIR, output_truncated=True)
    assert [entry.path for entry in captured.entries] == ["a.txt"]
    assert captured.truncated is True

    assert MAX_FILE_LIST_ENTRIES == 500


async def test_list_files_runs_a_fixed_find_with_quoted_workdir(monkeypatch):
    """命令由服务端拼死：固定 `find` 在给定目录、目录整段 `shlex.quote`、行数封顶，
    枚举目录不存在时 exec 的 chdir 不跟随它（命令里是绝对路径）。"""
    seen: dict[str, Any] = {}

    class _Commands:
        async def run(self, command: str, *, opts: Any = None, handlers: Any = None) -> Any:  # noqa: ANN401, ARG002
            seen["command"] = command
            await handlers.on_stdout(SimpleNamespace(text="42\t1767225600.0\tin.txt\n"))
            return SimpleNamespace(exit_code=0, error=None)

    class _Sandbox:
        commands = _Commands()

        async def get_info(self) -> Any:  # noqa: ANN401
            return SimpleNamespace(metadata={"owner": owner_tag(USER_ID)})

        async def close(self) -> None:
            return None

    class _Connecting:
        @staticmethod
        async def connect(ref: str, **kwargs: Any) -> Any:  # noqa: ANN401, ARG004
            return _Sandbox()

    monkeypatch.setattr("app.services.sandbox.opensandbox.Sandbox", _Connecting)
    provider = OpenSandboxProvider(base_url="http://sandbox.invalid")
    tricky = WORKDIR + "/sub dir'; rm -rf ~ #"
    result = await provider.list_files("ref-1", tricky, owner_tag=owner_tag(USER_ID))

    command = seen["command"]
    assert command.startswith("find ")
    assert "-type f" in command
    assert f"head -n {MAX_FILE_LIST_ENTRIES + 1}" in command
    # shlex.quote 把整段目录关进单引号，恶意分号/空格没有机会成为 shell 语法
    assert shlex.quote(tricky) in command
    assert result.entries[0].path == "in.txt"
    assert result.entries[0].size_bytes == 42

    with pytest.raises(Exception, match="绝对路径"):
        await provider.list_files("ref-1", "relative/dir")


# ---------------------------------------------------------------------
# 文件列表端点
# ---------------------------------------------------------------------
async def test_files_list_no_lease_returns_200_empty(monkeypatch):
    provider = _FakeProvider()
    _install(monkeypatch, lease=None, provider=provider)

    response = await sandbox_files(
        session_id=SESSION_ID,
        path="",
        user=_user(),
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert response.session_id == SESSION_ID
    assert response.items == []
    assert response.truncated is False
    assert provider.list_calls == []


async def test_files_list_prefixes_subpath_and_passes_absolute_target(monkeypatch):
    provider = _FakeProvider()
    provider.list_result = SandboxFileList(
        entries=(SandboxFileEntry(path="inner.txt", size_bytes=9),),
        truncated=True,
    )
    _install(monkeypatch, lease=_lease(), provider=provider)

    response = await sandbox_files(
        session_id=SESSION_ID,
        path="a/b",
        user=_user(),
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert provider.list_calls == [{"ref": "ref-1", "workdir": f"{WORKDIR}/a/b", "owner_tag": owner_tag(USER_ID)}]
    assert response.items[0].path == "a/b/inner.txt"
    assert response.items[0].size_bytes == 9
    assert response.truncated is True


async def test_files_list_provider_failure_degrades_to_empty(monkeypatch):
    provider = _FakeProvider()
    provider.list_error = RuntimeError("provider kaboom")
    _install(monkeypatch, lease=_lease(), provider=provider)

    response = await sandbox_files(
        session_id=SESSION_ID,
        path="",
        user=_user(),
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert response.items == []
    assert response.truncated is False


@pytest.mark.parametrize(
    "bad_path",
    ["../escape", "a/../../escape", "/etc/passwd", "//etc/passwd", "..", "a/../b"],
)
async def test_files_list_rejects_paths_escaping_workdir(monkeypatch, bad_path):
    provider = _FakeProvider()
    _install(monkeypatch, lease=_lease(), provider=provider)

    with pytest.raises(HTTPException) as excinfo:
        await sandbox_files(
            session_id=SESSION_ID,
            path=bad_path,
            user=_user(),
            session=SimpleNamespace(),  # type: ignore[arg-type]
        )

    assert excinfo.value.status_code == 400
    assert provider.list_calls == []


async def test_files_list_normalizes_dot_segments_but_keeps_dotted_names(monkeypatch):
    provider = _FakeProvider()
    _install(monkeypatch, lease=_lease(), provider=provider)

    await sandbox_files(
        session_id=SESSION_ID,
        path="./a/./b..txt/",
        user=_user(),
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert provider.list_calls[0]["workdir"] == f"{WORKDIR}/a/b..txt"


# ---------------------------------------------------------------------
# 下载端点
# ---------------------------------------------------------------------
async def test_file_download_success_headers_and_body(monkeypatch):
    provider = _FakeProvider()
    provider.file_content = b"payload-bytes"
    _install(monkeypatch, lease=_lease(), provider=provider)

    response = await sandbox_file_download(
        session_id=SESSION_ID,
        path="报告/report.txt",
        user=_user(),
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert response.body == b"payload-bytes"
    assert provider.read_calls == [
        {
            "ref": "ref-1",
            "path": f"{WORKDIR}/报告/report.txt",
            "max_bytes": MAX_DOWNLOAD_BYTES,
            "owner_tag": owner_tag(USER_ID),
        }
    ]
    assert response.headers["content-type"].startswith("text/plain")
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment; filename*=UTF-8''report.txt")
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_file_download_filename_is_sanitized_and_rfc5987_encoded(monkeypatch):
    provider = _FakeProvider()
    _install(monkeypatch, lease=_lease(), provider=provider)

    response = await sandbox_file_download(
        session_id=SESSION_ID,
        path='di"r/中文 文件.csv',
        user=_user(),
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    disposition = response.headers["content-disposition"]
    assert "\r" not in disposition and "\n" not in disposition
    assert "%E4%B8%AD" in disposition  # 中文按 RFC 5987 百分号编码，不裸奔进响应头
    assert disposition.startswith("attachment; filename*=UTF-8''")


async def test_file_download_too_large_is_413_with_actionable_detail(monkeypatch):
    provider = _FakeProvider()
    provider.read_error = SandboxFileTooLarge(
        "文件过大：至少 99999999 字节，超过上限 10485760 字节。",
        size_bytes=MAX_DOWNLOAD_BYTES + 1,
        max_bytes=MAX_DOWNLOAD_BYTES,
    )
    _install(monkeypatch, lease=_lease(), provider=provider)

    with pytest.raises(HTTPException) as excinfo:
        await sandbox_file_download(
            session_id=SESSION_ID,
            path="big.bin",
            user=_user(),
            session=SimpleNamespace(),  # type: ignore[arg-type]
        )

    assert excinfo.value.status_code == 413
    assert "10 MB" in excinfo.value.detail
    assert "缩小" in excinfo.value.detail and "打包" in excinfo.value.detail
    assert "对话" in excinfo.value.detail


async def test_file_download_not_found_is_404_without_provider_details(monkeypatch):
    provider = _FakeProvider()
    provider.read_error = SandboxNotFound("沙箱读取文件失败：ref=secret-ref-123 in /home/sandbox")
    _install(monkeypatch, lease=_lease(), provider=provider)

    with pytest.raises(HTTPException) as excinfo:
        await sandbox_file_download(
            session_id=SESSION_ID,
            path="missing.txt",
            user=_user(),
            session=SimpleNamespace(),  # type: ignore[arg-type]
        )

    assert excinfo.value.status_code == 404
    assert excinfo.value.detail == "文件不存在或已回收"
    assert "secret-ref" not in excinfo.value.detail


async def test_file_download_no_lease_is_404(monkeypatch):
    provider = _FakeProvider()
    _install(monkeypatch, lease=None, provider=provider)

    with pytest.raises(HTTPException) as excinfo:
        await sandbox_file_download(
            session_id=SESSION_ID,
            path="x.txt",
            user=_user(),
            session=SimpleNamespace(),  # type: ignore[arg-type]
        )

    assert excinfo.value.status_code == 404
    assert provider.read_calls == []


@pytest.mark.parametrize("bad_path", ["", ".", "../secret.txt", "/abs/path.txt", "a/../../b"])
async def test_file_download_rejects_bad_paths(monkeypatch, bad_path):
    provider = _FakeProvider()
    _install(monkeypatch, lease=_lease(), provider=provider)

    with pytest.raises(HTTPException) as excinfo:
        await sandbox_file_download(
            session_id=SESSION_ID,
            path=bad_path,
            user=_user(),
            session=SimpleNamespace(),  # type: ignore[arg-type]
        )

    assert excinfo.value.status_code == 400
    assert provider.read_calls == []


async def test_download_limit_constant_is_10mb():
    assert MAX_DOWNLOAD_BYTES == 10 * 1024 * 1024


# ---------------------------------------------------------------------
# 立即导出端点
# ---------------------------------------------------------------------
def _install_export(monkeypatch, *, lease: LeaseView | None, export, describe):
    monkeypatch.setattr(settings, "sandbox_enabled", True)

    async def fake_active_lease(session, *, user_id):  # noqa: ANN001, ANN202, ARG001
        return lease

    monkeypatch.setattr(sandbox_api, "get_active_lease", fake_active_lease)
    monkeypatch.setattr(sandbox_api, "export_workspace", export)
    monkeypatch.setattr(sandbox_api, "get_provider", lambda: _FakeProvider())
    monkeypatch.setattr(sandbox_api, "_describe_artifacts", describe)


async def test_export_now_no_lease_is_404(monkeypatch):
    async def _export(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise AssertionError("没有租约时不该导出")

    _install_export(monkeypatch, lease=None, export=_export, describe=lambda uri: [])
    with pytest.raises(HTTPException) as excinfo:
        await sandbox_export_now(
            session_id=SESSION_ID,
            user=_user(),
            session=SimpleNamespace(),  # type: ignore[arg-type]
        )
    assert excinfo.value.status_code == 404


async def test_export_now_disabled_is_404(monkeypatch):
    monkeypatch.setattr(settings, "sandbox_enabled", False)
    with pytest.raises(HTTPException) as excinfo:
        await sandbox_export_now(
            session_id=SESSION_ID,
            user=_user(),
            session=SimpleNamespace(),  # type: ignore[arg-type]
        )
    assert excinfo.value.status_code == 404
    assert excinfo.value.detail == "未启用执行环境"


async def test_export_now_success_stores_key_and_returns_artifacts(monkeypatch):
    lease = _lease()
    stored: list[tuple[str, str]] = []
    seen: dict[str, Any] = {}

    async def fake_export(provider, lease_view, *, workdir):  # noqa: ANN001, ANN202
        seen.update(lease_id=lease_view.id, workdir=workdir)
        return "sandbox/user/sbx_files_lease/workspace.tar.gz"

    async def fake_set(session, lease_id, artifact_uri):  # noqa: ANN001, ARG001
        stored.append((lease_id, artifact_uri))

    async def fake_describe(uri):  # noqa: ANN001, ANN202, ARG001
        return [
            SandboxArtifact(
                name="workspace.tar.gz",
                size_bytes=3,
                download_url="https://x/a",
                expires_at=datetime.now(timezone.utc),
            )
        ]

    _install_export(monkeypatch, lease=lease, export=fake_export, describe=fake_describe)
    monkeypatch.setattr(sandbox_api, "set_artifact_uri", fake_set)

    response = await sandbox_export_now(
        session_id=SESSION_ID,
        user=_user(),
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert seen == {"lease_id": lease.id, "workdir": settings.sandbox_workdir}
    assert stored == [(lease.id, "sandbox/user/sbx_files_lease/workspace.tar.gz")]
    assert response.session_id == SESSION_ID
    assert response.lease_id == lease.id
    assert response.state == "ready"
    assert response.artifacts[0].name == "workspace.tar.gz"


async def test_export_now_failure_degrades_to_current_artifacts_200(monkeypatch):
    lease = _lease(artifact_uri="sandbox/user/sbx_files_lease/manifest.txt")

    async def fake_export(provider, lease_view, *, workdir):  # noqa: ANN001, ANN202, ARG001
        raise RuntimeError("provider exploded: ref=secret")

    described: list[str] = []

    async def fake_describe(uri):  # noqa: ANN001, ANN202
        described.append(uri)
        return []

    _install_export(monkeypatch, lease=lease, export=fake_export, describe=fake_describe)

    response = await sandbox_export_now(
        session_id=SESSION_ID,
        user=_user(),
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert described == ["sandbox/user/sbx_files_lease/manifest.txt"]
    assert response.artifacts == []
    assert response.lease_id == lease.id


async def test_export_now_timeout_degrades_to_200(monkeypatch):
    lease = _lease()

    async def slow_export(provider, lease_view, *, workdir):  # noqa: ANN001, ANN202, ARG001
        await asyncio.sleep(30)
        return "never"

    async def fake_describe(uri):  # noqa: ANN001, ANN202, ARG001
        return []

    _install_export(monkeypatch, lease=lease, export=slow_export, describe=fake_describe)
    monkeypatch.setattr(sandbox_api, "REAP_OPERATION_TIMEOUT_SECONDS", 0.05)

    response = await sandbox_export_now(
        session_id=SESSION_ID,
        user=_user(),
        session=SimpleNamespace(),  # type: ignore[arg-type]
    )

    assert response.artifacts == []
    assert response.lease_id == lease.id
