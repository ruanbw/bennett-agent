"""后台 run 接口：发起（202）、快照、续看跟随、审批续跑（设计 `docs/design/background-runs.md` §4）。

全部端点只在灰度开关 `chat_background_runs_enabled` 开启时存在，关时一律 404、不影响对话主路
（§4.1）。鉴权与对话入口同口径：登录 cookie + `(id, user_id)` 双查归属，不属于与不存在统一
404（§9，参照附件下载口径）。取消端点（二期，§4.3）与对话入口共用账号限流桶。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sse_starlette.event import ServerSentEvent

from app.api.chat import (
    SSE_HEADERS,
    ChatEventSourceResponse,
    InflightSlotReleaser,
    enforce_chat_rate_limit,
    enforce_monthly_token_budget,
    resolve_request_model,
    validate_reasoning_effort,
)
from app.config import settings
from app.db import User
from app.db.models.chat_run import CHAT_RUN_TERMINAL_STATES
from app.schemas.chat import ChatRequest
from app.services import chat_run_service as runs
from app.services.auth import current_active_user
from app.services.redis_client import warn_throttled

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chat/runs", tags=["chat"])


def _require_enabled() -> None:
    """灰度开关关时新端点整体不存在（404 而不是 403：客户端能力探针说了关，就不该再试这些路径）。"""
    if not settings.chat_background_runs_enabled:
        raise HTTPException(status_code=404, detail="后台运行未开启")


class RunSnapshotResponse(BaseModel):
    """run 快照：状态面端点的统一响应（设计 §4 快照行）。绝不含事件正文与审批回执。"""

    run_id: str
    state: str
    segment_no: int
    last_seq: int
    error_code: str | None
    deadline_at: datetime
    cancel_requested: bool
    conversation_id: str | None
    model: str | None
    client_message_id: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None


def _to_response(snapshot: runs.RunSnapshot) -> RunSnapshotResponse:
    return RunSnapshotResponse(
        run_id=snapshot.run_id,
        state=snapshot.state,
        segment_no=snapshot.segment_no,
        last_seq=snapshot.last_seq,
        error_code=snapshot.error_code,
        deadline_at=snapshot.deadline_at,
        cancel_requested=snapshot.cancel_requested,
        conversation_id=snapshot.conversation_id,
        model=snapshot.model,
        client_message_id=snapshot.client_message_id,
        created_at=snapshot.created_at,
        updated_at=snapshot.updated_at,
        finished_at=snapshot.finished_at,
    )


def _active_conflict_http(exc: runs.ActiveRunConflictError) -> HTTPException:
    """409 附在途 run 的预计剩余秒数当 Retry-After（设计 §5.1），文案带上它的 id 便于客户端定位。"""
    retry_after = 5
    detail = "当前已有进行中的后台任务，请等它结束后再发起"
    if exc.active is not None:
        retry_after = max(1, int((exc.active.deadline_at - datetime.now(timezone.utc)).total_seconds()))
        detail = f"当前已有进行中的后台任务（{exc.active.run_id}），请等它结束后再发起"
    return HTTPException(status_code=409, detail=detail, headers={"Retry-After": str(retry_after)})


async def _get_owned_or_404(run_id: str, user_id) -> runs.RunSnapshot:  # noqa: ANN001 - uuid.UUID
    try:
        return await runs.get_owned_run(run_id, user_id)
    except runs.RunNotFoundError:
        raise HTTPException(status_code=404, detail="后台任务不存在") from None


@router.post(
    "",
    response_model=RunSnapshotResponse,
    status_code=202,
    summary="发起后台 run（202 + 快照）",
    dependencies=[Depends(current_active_user), Depends(enforce_chat_rate_limit)],
)
async def create_run(
    request: ChatRequest,
    user: User = Depends(current_active_user),  # noqa: B008
):
    """发起 run：body 是现行 `ChatRequest` 全量，行为与 `/api/chat` 同校验同前置检查（设计 §4.1）。

    与 `/api/chat` 灰度路径共用同一套建行 + detached 任务逻辑；区别只是这里不流式——
    客户端拿 `run_id` 后自己开 events 端点跟随。审批续跑不走这里（会 422），走 approvals 端点。
    """
    _require_enabled()
    if request.is_resuming_approval:
        raise HTTPException(
            status_code=422,
            detail="审批续跑请调用 POST /api/chat/runs/{run_id}/approvals，不要用发起端点",
        )
    await enforce_monthly_token_budget(user)
    snapshot = await resolve_request_model(request.model, role=user.role)
    validate_reasoning_effort(snapshot, request.reasoning_effort)
    try:
        created = await runs.create_and_start_segment(user_id=user.id, snapshot=snapshot, request=request)
    except runs.ActiveRunConflictError as exc:
        raise _active_conflict_http(exc) from None
    except runs.RunStateConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"后台任务当前状态为 {exc.current.state}，无法启动",  # noqa: B904
        ) from None
    return _to_response(created)


async def _list_active(user: User, conversation_id: str | None) -> list[RunSnapshotResponse]:
    _require_enabled()
    snapshots = await runs.list_active_runs(user.id, conversation_id=conversation_id)
    return [_to_response(s) for s in snapshots]


@router.get(
    "/active",
    response_model=list[RunSnapshotResponse],
    summary="我的在途 run 列表",
    dependencies=[Depends(current_active_user)],
)
async def list_active_runs_sparse(
    conversation_id: str | None = Query(default=None, description="只看某个会话的在途 run"),
    user: User = Depends(current_active_user),  # noqa: B008
):
    """刷新恢复入口的发现面（设计 §7.2）：回自己的 queued/running/waiting_approval/paused。"""
    return await _list_active(user, conversation_id)


@router.get(
    "",
    response_model=list[RunSnapshotResponse],
    summary="我的在途 run 列表（state=active）",
    dependencies=[Depends(current_active_user)],
)
async def list_runs(
    state: str | None = Query(default=None, description="只支持 active（在途），不传时同 active"),
    conversation_id: str | None = Query(default=None, description="只看某个会话的在途 run"),
    user: User = Depends(current_active_user),  # noqa: B008
):
    """设计 §4 的列表形状 `GET /api/chat/runs?state=active`。只定义了 active 这一种过滤，
    传别的值直接 422 而不是静默当全部——调用方写错过滤词时，沉默比报错更难查。"""
    _require_enabled()
    if state is not None and state != "active":
        raise HTTPException(status_code=422, detail=f"不支持的 state 过滤：{state}，只支持 active")
    return await _list_active(user, conversation_id)


@router.get(
    "/{run_id}",
    response_model=RunSnapshotResponse,
    summary="run 快照",
    dependencies=[Depends(current_active_user)],
)
async def get_run(
    run_id: str,
    user: User = Depends(current_active_user),  # noqa: B008
):
    """状态查询：`(id, user_id)` 双查，不属于与不存在统一 404（设计 §9）。"""
    _require_enabled()
    return _to_response(await _get_owned_or_404(run_id, user.id))


@router.post(
    "/{run_id}/approvals",
    response_model=RunSnapshotResponse,
    status_code=202,
    summary="递交审批决定并续跑（202 + 快照）",
    dependencies=[Depends(current_active_user), Depends(enforce_chat_rate_limit)],
)
async def resume_run_approval(
    run_id: str,
    request: ChatRequest,
    user: User = Depends(current_active_user),  # noqa: B008
):
    """审批决定并起新 segment（设计 §4.4）：先条件迁移 `waiting_approval → running` 抢生产者，
    抢不到回 409 附当前状态；随后段内由既有 `stream_chat_events` 做完全同一套回执验签与组装。
    历史仍由客户端在请求里回放，服务端在分段边界不另存历史。

    与设计的偏差（一期裁决，见服务层 `resume_approval_segment` 的 docstring）：验签失败不同步
    回 422——一次性消费使同步预验无法与段内权威验签共存，改由 executor 在段内识别后把 run 转回
    `waiting_approval`（`error_code=approval_expired`），客户端从快照就能看到。
    """
    _require_enabled()
    current = await _get_owned_or_404(run_id, user.id)
    if not request.is_resuming_approval:
        raise HTTPException(status_code=422, detail="缺少可续跑的审批决定（approvals 不能为空）")
    snapshot = await resolve_request_model(request.model or current.model, role=user.role)
    validate_reasoning_effort(snapshot, request.reasoning_effort)
    try:
        resumed = await runs.resume_approval_segment(
            run_id=run_id,
            user_id=user.id,
            snapshot=snapshot,
            request=request,
        )
    except runs.RunStateConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"后台任务当前状态为 {exc.current.state}，无法续跑审批",
            headers={},
        ) from None
    return _to_response(resumed)


@router.post(
    "/{run_id}/cancel",
    response_model=RunSnapshotResponse,
    status_code=202,
    summary="请求取消后台 run（202 + 快照）",
    dependencies=[Depends(current_active_user), Depends(enforce_chat_rate_limit)],
)
async def cancel_run(
    run_id: str,
    user: User = Depends(current_active_user),  # noqa: B008
):
    """请求取消（设计 §4.3）：202 立即回快照，不等工具停完。

    快照就是受理语义本身：`running` 时状态不变、`cancel_requested=true` 表示取消已受理、
    run 将在执行器下一个分片检查点收尾成 `cancelled`；`waiting_approval`/`paused`/`queued`
    无活任务、直接落 `cancelled` 终态；已终态幂等回当前快照不报错（停止键连点不炸）。
    分片间正在跑的单条工具调用（如沙箱里最长 300s 的命令）不会被立即掐断——响应不承诺立即
    停工具，只承诺意图已落 DB 权威列且执行器探到后必定收尾。取消不删事件日志：续看在
    `cancelled` 后回放完日志即结束。与 approvals 并发时以 CAS 定序（谁先把行推离前态谁赢），
    取消后到达的续跑由 approvals 端点回 409。
    """
    _require_enabled()
    try:
        snapshot = await runs.request_cancel(run_id, user.id)
    except runs.RunNotFoundError:
        raise HTTPException(status_code=404, detail="后台任务不存在") from None
    return _to_response(snapshot)


@router.get(
    "/{run_id}/events",
    summary="run 事件续看（SSE：先回放存量再跟随）",
    dependencies=[Depends(current_active_user)],
)
async def follow_run_events(
    run_id: str,
    after_seq: int = Query(
        default=0,
        ge=0,
        description="客户端已见的最大 seq（0 = 什么都没见过，全量回放）",
    ),
    user: User = Depends(current_active_user),  # noqa: B008
):
    """SSE 跟随端点（设计 §4.2）：游标是 `after_seq`=已见最大 seq，不是下一条。

    先回放 List 中 seq 大于游标的存量，再以 250ms 轮询 List 长度续看新事件（一期不做 pub/sub
    唤醒，§10 Q8）；追到段尾且 run 已离开 `running`（终态，或停在 `waiting_approval`/`paused`
    等待决定）即结束本条连接——等待态不是终点，决定续跑后客户端用新游标重连即可，seq 在
    run 内跨 segment 连续递增、不因分段重置。每帧带 `id: <seq>`，客户端在重连时用已见最大
    seq 当游标即可「不重不丢」（重复投递由客户端按 `seq <= last_seen` 丢弃，设计 §4.2）。

    游标过期回 410 + `code=run_events_expired`：游标大于当前 List 长度（日志已被保留期淘汰
    或 run 刚被清理）、或 List 已空而运行态行上 `last_seq` 大于 0。客户端对 410 的动作是放弃
    事件回放，改读快照 + sync 拉终态消息，不要重试同一个游标。
    """
    _require_enabled()
    snapshot = await _get_owned_or_404(run_id, user.id)
    try:
        length = await runs.events_length(run_id)
    except Exception:  # noqa: BLE001 - 事件面读不到就503，不要假装空流（设计 §6.4 失败关闭）
        warn_throttled("chat_run_event_store", f"run {run_id} 续看读取 List 长度失败")
        raise HTTPException(status_code=503, detail="事件日志暂不可用，请稍后重试") from None
    expired = after_seq > length or (
        length == 0 and snapshot.last_seq > 0 and snapshot.state in CHAT_RUN_TERMINAL_STATES
    )
    if expired:
        return JSONResponse(
            status_code=410,
            content={
                "code": "run_events_expired",
                "detail": "事件日志已过期，请读取后台任务快照与同步消息",
                "run_id": run_id,
                "state": snapshot.state,
            },
        )
    try:
        acquired = await runs.acquire_follower(run_id)
    except Exception:  # noqa: BLE001
        warn_throttled("chat_run_event_store", f"run {run_id} 续看计数失败")
        raise HTTPException(status_code=503, detail="事件日志暂不可用，请稍后重试") from None
    if not acquired:
        raise HTTPException(
            status_code=429,
            detail=f"观看连接过多（上限 {settings.chat_background_run_max_followers} 条），请关掉多余的观看页",
            headers={"Retry-After": "5"},
        )

    # 名额是在返回响应之前占下的：客户端若在首个 `__anext__` 之前断开，生成器的 finally
    # 一次都不会跑，名额要等计数键 TTL 过期才回来。归还挂到响应对象的 finally 上兜底。
    capacity = AsyncExitStack()

    async def _release_follower() -> None:
        try:
            await runs.release_follower(run_id)
        except Exception:  # noqa: BLE001 - 归还失败靠计数键 TTL 兜底，不该把断开变成报错
            warn_throttled("chat_run_event_store", f"run {run_id} 续看名额归还失败")

    capacity.push_async_callback(_release_follower)
    releaser = InflightSlotReleaser(capacity)

    async def follow_generator():
        cursor = after_seq
        # 读到终态后必须再读一次 List：`read_events_after` 与 `get_owned_run` 之间有两次
        # await，executor 恰好在这段窗口里 append 终态事件（done / 审批卡）并迁移状态时，
        # 上面那批是空的，直接 return 会把这条事件永久丢掉——客户端拿到没有 done 的流，
        # 或看不到审批卡，且不触发 410（设计要求「不重不丢」，§4.2）。停止条件改为
        # 「终态 + 再来一轮仍为空」：中间有新事件就继续冲，冲空之后才收尾。
        drained_after_final_state = False
        try:
            while True:
                try:
                    batch = await runs.read_events_after(run_id, cursor)
                except Exception:  # noqa: BLE001 - 跟随中途 Redis 挂：断流让客户端按游标重连
                    warn_throttled("chat_run_event_store", f"run {run_id} 续看读取失败，断开跟随")
                    return
                for seq, payload in batch:
                    yield ServerSentEvent(data=payload, id=str(seq))
                    cursor = seq
                if batch:
                    drained_after_final_state = False
                    continue  # 存量没冲完就不睡：先把 backlog 读干净再进入轮询
                if drained_after_final_state:
                    return
                try:
                    current = await runs.get_owned_run(run_id, user.id)
                except runs.RunNotFoundError:
                    return
                if current.state in CHAT_RUN_TERMINAL_STATES or current.state in (
                    "waiting_approval",
                    "paused",
                ):
                    # 不立刻 return：先回上面把窗口里可能刚落下的事件读干净。
                    drained_after_final_state = True
                    continue
                # 进程内滞留面：executor 所在进程已死而行卡在 running 时，这里会一直等到客户端
                # 断开——启动清扫（`sweep_orphaned_runs_on_startup`）按 worker 存活键判死，但只在
                # 下次启动时跑；常驻判死循环仍是后续演进（设计 §5.5）。
                await asyncio.sleep(runs.FOLLOW_POLL_INTERVAL_SECONDS)
        finally:
            # 与响应的 finally 重复调用是安全的（幂等），常见路径仍就近归还。
            await releaser.release()

    return ChatEventSourceResponse(
        follow_generator(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
        capacity=releaser,
    )
