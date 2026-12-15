"""沙箱的客户端端点：心跳、状态、产物、命令历史、活文件浏览/下载与立即导出；租约一律由服务端按当前用户解析。

不给用户直接 exec 的接口：那会多一个必须与工具层同等严格、却只服务「自己敲命令」的授权面。
心跳写 Redis 而非数据库：每 30 秒刷一次时间戳的 UPDATE 是纯写放大，而键没了就等于心跳断了。
活文件只读：浏览与单文件下载不给任何写/删；整包导出走与回收相同的 `export_workspace` 路径。
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import User, get_async_session
from app.schemas.sandbox import (
    MAX_SESSION_ID_CHARS,
    SESSION_ID_PATTERN,
    SandboxArtifact,
    SandboxArtifactsResponse,
    SandboxCommandEntry,
    SandboxCommandsResponse,
    SandboxFileItem,
    SandboxFilesResponse,
    SandboxHeartbeatRequest,
    SandboxStatusResponse,
)
from app.services.attachments.validators import disposition_filename
from app.services.auth import current_active_user
from app.services.redis_client import get_redis
from app.services.sandbox import get_provider
from app.services.sandbox.artifacts import export_workspace
from app.services.sandbox.base import (
    SandboxError,
    SandboxFileTooLarge,
    SandboxNotFound,
    owner_tag,
)
from app.services.sandbox.lease import (
    get_active_lease,
    get_latest_artifact_lease,
    get_latest_lease,
    list_commands_for_user,
    set_artifact_uri,
    touch_heartbeat,
)
from app.services.sandbox.reaper import REAP_OPERATION_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/sandbox", tags=["sandbox"])

SESSION_ID_QUERY = Query(
    ...,
    max_length=MAX_SESSION_ID_CHARS,
    pattern=SESSION_ID_PATTERN,
    description="会话标识（sess_<...>）",
)

#: 活文件单次下载的字节上限。取 10 MB 而不是产物归档的 200 MB：这个端点是把整份文件
#: 经 HTTP 代理读进服务端内存再吐回去，200 MB 会让一次点击变成一次 OOM 尝试；
#: 10 MB 覆盖绝大多数「算出来的结果文件」，更大的先整包导出（`export-now`）拿归档。
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024

#: 活文件路径参数的最大长度。路径来自面板里服务端列出的条目，超长只可能是伪造或坏数据。
_MAX_PATH_CHARS = 1024


def _validated_relative_path(path: str | None) -> str | None:
    """校验并归一化相对工作目录的路径，合法返回归一化相对路径（根目录返回 `""`），不合法返回 None。

    与工具层 `_workspace_path` 同款规则、入口口径不同：工具层收的是工作目录下的**绝对**
    路径，这里收工作目录内的**相对**路径（绝对路径直接拒），两边都按路径段拒 `..`
    （`a..b.txt` 合法、子串匹配会误杀）。空段与 `.` 段被丢掉：它们不改变所指位置，
    留着只会让后续拼接多一种写法。NUL 字节拒掉——它进不了任何真实文件名，
    只会成为下游 C 字符串路径的截断点。
    """
    raw = (path or "").strip()
    if "\x00" in raw or raw.startswith("/"):
        return None
    segments = [segment for segment in raw.split("/") if segment not in ("", ".")]
    if ".." in segments:
        return None
    return "/".join(segments)


def _workspace_target(rel: str) -> str | None:
    """服务端拼 `workdir + "/" + rel` 得到绝对路径，再过一道同款段校验后返回；逃逸返回 None。

    拼完再验而不是只验入参：`settings.sandbox_workdir` 本身万一被配成带 `..` 的值，
    第一次校验看不见它，拼接后的绝对路径过段校验时才现形。`rel` 须已过
    `_validated_relative_path`。
    """
    workdir = settings.sandbox_workdir.rstrip("/")
    target = workdir if not rel else f"{workdir}/{rel}"
    if ".." in target.split("/"):
        return None
    if target != workdir and not target.startswith(f"{workdir}/"):
        return None
    return target


def _invalid_path_http() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="路径不可用：只允许执行环境工作目录内的相对路径，且不能包含「..」。未执行任何操作。",
    )


@router.post(
    "/heartbeat",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="沙箱心跳",
    description=(
        "会话页面可见且处于激活状态时每 30 秒调用一次；"
        "超过空闲阈值（默认 10 分钟）没有心跳且没有活动，机器会被自动回收。"
    ),
)
async def heartbeat(
    payload: SandboxHeartbeatRequest,
    user: User = Depends(current_active_user),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> Response:
    """刷新这台机器的「客户端还在」标记，永远返回 204。

    有无机器必须无法区分（存在性探测），心跳失败也不该在 UI 上冒错误——它只是续命。
    """
    if not settings.sandbox_enabled:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    lease = await get_active_lease(session, user_id=user.id)
    if lease is not None:
        try:
            await touch_heartbeat(get_redis(), lease.id)
        except Exception:  # noqa: BLE001 - Redis 抖动不该让心跳 500；下一轮再试
            logger.warning("沙箱心跳写入失败 (lease=%s)", lease.id, exc_info=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/status",
    response_model=SandboxStatusResponse,
    summary="会话的沙箱状态",
    responses={404: {"description": "该会话还没有过执行环境"}},
)
async def sandbox_status(
    session_id: str = SESSION_ID_QUERY,
    user: User = Depends(current_active_user),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> SandboxStatusResponse:
    """返回该用户最近一条租约（含已销毁的）的状态，让界面能说「已回收，产物在这里」。

    `state` / `expires_at` 只看最新租约：刚建好的机器还没导出过，`artifact_uri` 为空，
    按产物找会把活机器报成 404。产物键只有在最新租约自己没有时才回查更早的带产物租约
    （回收后重建，旧产物仍在桶里）；回查不到也只是 `artifact_uri=None`。
    `session_id` 只校验形状、不参与查询：机器按用户分；404 只表示「从来没有过环境」。
    """
    if not settings.sandbox_enabled:
        raise HTTPException(status_code=404, detail="未启用执行环境")

    lease = await get_latest_lease(session, user_id=user.id)
    if lease is None:
        raise HTTPException(status_code=404, detail="该会话还没有执行环境")

    artifact_uri = lease.artifact_uri
    if artifact_uri is None:
        # 产物键可能落在更早的租约上：最新租约是回收后重建的空机器。
        artifact_lease = await get_latest_artifact_lease(session, user_id=user.id)
        artifact_uri = artifact_lease.artifact_uri if artifact_lease is not None else None

    return SandboxStatusResponse(
        state=lease.state,
        expires_at=lease.hard_expires_at,
        artifact_uri=artifact_uri,
    )


#: 产物在对象键里的文件名，与 `artifacts.py` 导出时写的两个名字对应；写死成白名单是为了
#: 不要 `s3:ListBucket`（导出只需要 `s3:PutObject`）。
_ARTIFACT_FILENAMES: tuple[str, ...] = ("workspace.tar.gz", "manifest.txt")


@router.get(
    "/artifacts",
    response_model=SandboxArtifactsResponse,
    summary="「我的电脑」的产物清单（含下载直链）",
    responses={404: {"description": "未启用执行环境"}},
)
async def sandbox_artifacts(
    session_id: str = SESSION_ID_QUERY,
    user: User = Depends(current_active_user),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> SandboxArtifactsResponse:
    """把最近一条**带产物**的租约的 `artifact_uri` 翻成预签名直链。

    不能取最新租约：回收后只要再用一次沙箱，最新租约就是一条还没导出的新行，
    旧产物仍在桶里却会从清单里消失。永远 200：「还没销毁过所以没产物」是最常见的情形，
    做成 404 会让每次轮询都变成一条错误日志。`session_id` 同样只回显不寻址；
    对象存储未配置时降级成空列表而不是 503（产物本就尽力而为）。
    """
    if not settings.sandbox_enabled:
        raise HTTPException(status_code=404, detail="未启用执行环境")

    lease = await get_latest_artifact_lease(session, user_id=user.id)
    if lease is None:
        return SandboxArtifactsResponse(session_id=session_id)

    artifacts: list[SandboxArtifact] = []
    if lease.artifact_uri:
        artifacts = await _describe_artifacts(lease.artifact_uri)

    return SandboxArtifactsResponse(
        session_id=session_id,
        lease_id=lease.id,
        state=lease.state,
        artifacts=artifacts,
    )


@router.post(
    "/export-now",
    response_model=SandboxArtifactsResponse,
    summary="立即把当前执行环境打包导出（与回收导出同一路径）",
    responses={404: {"description": "未启用执行环境，或没有可导出的执行环境"}},
)
async def sandbox_export_now(
    session_id: str = SESSION_ID_QUERY,
    user: User = Depends(current_active_user),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> SandboxArtifactsResponse:
    """手动触发一次与回收完全相同的导出：打包上传后落键，再按 `/artifacts` 同形状返回。

    回收逻辑不受影响，`export-now` 只是提前在活机器上手动走同一条路径；导出幂等
    （对象键按租约确定，同键覆盖），且每次导出在沙箱内用独立的临时归档路径，并发调用
    不会互相写坏文件，不需要发明锁——客户端按钮禁用只是省一次重复打包。
    无活动租约（或租约还没拿到机器）时 404：
    与本文件其余端点同口径，但这里是用户主动点的动作而不是轮询，常态空不会刷日志。

    导出是尽力而为：provider/存储失败只记 warning 并返回当前已有产物清单（200），
    与 `/artifacts`「失败降级空列表」的既有语义一致，绝不 500。整次导出套
    `REAP_OPERATION_TIMEOUT_SECONDS` 的 `wait_for`：同一租约导出进行中再调一次，
    靠超时收敛而不是无限等（代价是与回收共用同一份预算口径，这是刻意的）。
    `session_id` 只校验形状、不参与查询：机器按用户分。
    """
    if not settings.sandbox_enabled:
        raise HTTPException(status_code=404, detail="未启用执行环境")

    lease = await get_active_lease(session, user_id=user.id)
    if lease is None or not lease.provider_ref:
        raise HTTPException(status_code=404, detail="没有可导出的执行环境")

    artifact_uri = lease.artifact_uri
    try:
        provider = get_provider()
        exported = await asyncio.wait_for(
            export_workspace(provider, lease, workdir=settings.sandbox_workdir),
            timeout=REAP_OPERATION_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - 导出尽力而为，见 docstring；CancelledError 是 BaseException 照样穿出
        logger.warning("沙箱立即导出失败，返回已有产物 (lease=%s)", lease.id, exc_info=True)
        exported = None

    if exported:
        artifact_uri = exported
        try:
            await set_artifact_uri(session, lease.id, exported)
        except Exception:  # noqa: BLE001 - 落键失败不该把一次成功的导出说成失败，清单仍按内存里的键返回
            logger.warning("沙箱立即导出：产物键落库失败 (lease=%s)", lease.id, exc_info=True)

    artifacts = await _describe_artifacts(artifact_uri) if artifact_uri else []
    return SandboxArtifactsResponse(
        session_id=session_id,
        lease_id=lease.id,
        state=lease.state,
        artifacts=artifacts,
    )


@router.get(
    "/commands",
    response_model=SandboxCommandsResponse,
    summary="当前用户的沙箱命令历史（只读、分页）",
    responses={404: {"description": "未启用执行环境"}},
)
async def sandbox_commands(
    session_id: str = SESSION_ID_QUERY,
    limit: int = Query(50, ge=1, le=200, description="每页条数"),
    offset: int = Query(0, ge=0, description="跳过的条数"),
    user: User = Depends(current_active_user),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> SandboxCommandsResponse:
    """返回当前用户全部租约的命令历史（时间倒序），仅供「我的电脑」面板展示。

    `session_id` 只校验形状、不参与查询：机器按用户分，归属靠联表
    `sandbox_lease.user_id == 当前用户`（命令表没有用户列）。这里是面板打开/刷新时调的
    只读查询，不加限流器；沙箱未启用时与其他端点一致返回 404。
    """
    if not settings.sandbox_enabled:
        raise HTTPException(status_code=404, detail="未启用执行环境")

    commands, total = await list_commands_for_user(session, user_id=user.id, limit=limit, offset=offset)
    return SandboxCommandsResponse(
        session_id=session_id,
        commands=[
            SandboxCommandEntry(
                seq=command.seq,
                command=command.command,
                exit_code=command.exit_code,
                duration_ms=command.duration_ms,
                output_bytes=command.output_bytes,
                output_head=command.output_head,
                truncated=command.truncated,
                created_at=command.created_at,
            )
            for command in commands
        ],
        total=total,
    )


@router.get(
    "/files",
    response_model=SandboxFilesResponse,
    summary="当前执行环境的文件列表（只读）",
    responses={404: {"description": "未启用执行环境"}},
)
async def sandbox_files(
    session_id: str = SESSION_ID_QUERY,
    path: str = Query("", max_length=_MAX_PATH_CHARS, description="工作目录内的相对子路径；空/不传表示根目录"),
    user: User = Depends(current_active_user),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> SandboxFilesResponse:
    """只读枚举活机器上 `path` 子目录（默认工作目录根）下的文件，路径相对工作目录返回。

    无活动租约返回 200 空列表（与 `/artifacts` 同口径）：面板会轮询这个端点，
    「还没启动」是最常态，做成 404 会让每轮采样都变成一条错误日志。沙箱未启用时
    与其余端点一致 404。枚举失败（provider 抖动、目录不存在）同样降级成空列表，
    只记 warning——这块是面板的一个区块，不该拖垮状态与产物。
    `path` 收相对路径、服务端拼绝对路径后过段校验（见 `_validated_relative_path` /
    `_workspace_target`）；校验在查租约之前做，逃逸路径连 provider 的门都不进。
    """
    if not settings.sandbox_enabled:
        raise HTTPException(status_code=404, detail="未启用执行环境")

    rel = _validated_relative_path(path)
    target = _workspace_target(rel) if rel is not None else None
    if target is None:
        raise _invalid_path_http()

    lease = await get_active_lease(session, user_id=user.id)
    if lease is None or not lease.provider_ref:
        return SandboxFilesResponse(session_id=session_id)

    try:
        result = await get_provider().list_files(
            lease.provider_ref,
            target,
            owner_tag=owner_tag(user.id),
        )
    except Exception:  # noqa: BLE001 - 枚举失败降级空列表，见 docstring；CancelledError 照样穿出
        logger.warning("沙箱文件列表失败 (lease=%s)", lease.id, exc_info=True)
        return SandboxFilesResponse(session_id=session_id)

    items: list[SandboxFileItem] = []
    for entry in result.entries:
        # provider 返回的是相对被枚举目录的路径；防御性再验一遍段，替身或新后端
        # 把逃逸路径带进来时在这里丢掉，而不是拼进给用户的相对路径里。
        entry_path = entry.path
        if not entry_path or entry_path.startswith("/") or ".." in entry_path.split("/"):
            continue
        items.append(
            SandboxFileItem(
                path=f"{rel}/{entry_path}" if rel else entry_path,
                size_bytes=entry.size_bytes,
                modified_at=entry.modified_at,
            )
        )
    return SandboxFilesResponse(session_id=session_id, items=items, truncated=result.truncated)


@router.get(
    "/files/download",
    summary="下载当前执行环境里的单个文件（只读）",
    responses={
        400: {"description": "路径不可用"},
        404: {"description": "未启用执行环境、没有活动租约或文件不存在"},
        413: {"description": "文件超过单次下载上限"},
        502: {"description": "执行环境暂时不可用"},
    },
)
async def sandbox_file_download(
    session_id: str = SESSION_ID_QUERY,
    path: str = Query(..., max_length=_MAX_PATH_CHARS, description="工作目录内的相对文件路径（必填）"),
    user: User = Depends(current_active_user),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> Response:
    """经 provider `get_file` 下载单个活文件，整份进内存（上限 `MAX_DOWNLOAD_BYTES`）。

    只读：本端点不提供任何写/删。错误映射对用户可执行、不透 provider 细节：
    不存在/无机器 → 404「文件不存在或已回收」；超限 → 413 并提示先在对话里让模型
    缩小或打包；其余 provider 失败 → 502「执行环境暂时不可用」。文件名经
    `disposition_filename` 清洗后按 RFC 5987 编码进 `Content-Disposition`。
    """
    if not settings.sandbox_enabled:
        raise HTTPException(status_code=404, detail="未启用执行环境")

    rel = _validated_relative_path(path)
    if not rel:
        raise _invalid_path_http()
    target = _workspace_target(rel)
    if target is None:
        raise _invalid_path_http()

    lease = await get_active_lease(session, user_id=user.id)
    if lease is None or not lease.provider_ref:
        raise HTTPException(status_code=404, detail="文件不存在或已回收")

    try:
        data = await get_provider().get_file(
            lease.provider_ref,
            target,
            max_bytes=MAX_DOWNLOAD_BYTES,
            owner_tag=owner_tag(user.id),
        )
    except SandboxFileTooLarge as exc:
        size_text = f"至少 {exc.size_bytes:,} 字节，" if exc.size_bytes is not None else ""
        raise HTTPException(
            status_code=413,
            detail=(
                f"文件过大（{size_text}上限 {MAX_DOWNLOAD_BYTES:,} 字节，约 10 MB）。"
                "请先在对话里让模型把文件缩小或打包（例如压缩、拆分或只保留需要的部分），再重新下载。"
            ),
        ) from exc
    except SandboxNotFound as exc:
        raise HTTPException(status_code=404, detail="文件不存在或已回收") from exc
    except SandboxError as exc:
        logger.warning("沙箱文件下载失败 (lease=%s): %s", lease.id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="执行环境暂时不可用，请稍后再试。",
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 未预期失败同样不把 provider 细节漏给用户；CancelledError 照样穿出
        logger.warning("沙箱文件下载出现未预期异常 (lease=%s)", lease.id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="执行环境暂时不可用，请稍后再试。",
        ) from exc

    filename = disposition_filename(rel.rsplit("/", 1)[-1])
    encoded_name = quote(filename, safe="")
    guessed_type, _ = mimetypes.guess_type(filename)
    return Response(
        content=data,
        media_type=guessed_type or "application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
            "Content-Length": str(len(data)),
            "X-Content-Type-Options": "nosniff",
        },
    )


async def _describe_artifacts(artifact_uri: str) -> list[SandboxArtifact]:
    """`artifact_uri` 只是一个键（归档或清单），这里同目录按白名单探测，扩成 1~2 条清单项。

    两次导出（`sandbox_reset` 后重建）可能各留一个；探测比再存一张产物表便宜，也不用迁移。
    """
    from app.services.storage import ObjectStoreError, get_object_store

    # `get_object_store()` 只构造实例、不碰凭据；缺配置的异常要到 `stat_size` 里才抛，
    # 由下面的 `ObjectStoreError` 分支接住（`StorageNotConfigured` 是它的子类）。
    store = get_object_store()

    prefix = artifact_uri.rsplit("/", 1)[0]
    expires_in = settings.s3_presign_expiry_seconds
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=expires_in)

    found: list[SandboxArtifact] = []
    for name in _ARTIFACT_FILENAMES:
        key = f"{prefix}/{name}"
        try:
            size = await store.stat_size(key)
            if size is None:
                continue
            url = await store.presigned_get_url(key, expires_in)
        except ObjectStoreError as exc:
            # 单个键探测失败不影响另一条：产物是尽力而为的能力，不该让清单整体 500
            logger.warning("沙箱产物：读取失败 (key=%s)：%s", key, exc)
            continue
        found.append(SandboxArtifact(name=name, size_bytes=size, download_url=url, expires_at=expires_at))

    return found
