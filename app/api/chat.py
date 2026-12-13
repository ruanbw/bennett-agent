"""HTTP 接口层：`ChatEvent` 在这里序列化成 SSE 帧，是唯一的序列化点。
所有端点都要求登录（它们消耗上游额度或暴露模型清单），认证接口在 `app/api/auth.py`。
"""

from contextlib import AsyncExitStack
from datetime import datetime, timezone
from typing import Any

import anyio
from fastapi import APIRouter, Depends, HTTPException
from sse_starlette.event import ServerSentEvent
from sse_starlette.sse import EventSourceResponse

from app.api.rate_limit import inflight_stream_slot, make_limiter, too_many
from app.config import settings
from app.db import User, async_session_maker
from app.roles import ROLE_USER, Role
from app.schemas.chat import (
    ChatRequest,
    ModelListResponse,
    TitleGenerateRequest,
    TitleGenerateResponse,
)
from app.schemas.events import ChatEvent
from app.schemas.suggestions import StartSuggestionsRequest, StartSuggestionsResponse
from app.services import chat_run_service
from app.services.agent_factory import normalize_reasoning_effort
from app.services.auth import current_active_user
from app.services.chat_service import generate_start_suggestions, generate_title_from_prompt, stream_chat_events
from app.services.model_service import ChatModelSnapshot, fetch_available_models, resolve_chat_model
from app.services.usage_ledger import get_month_spend, month_range

router = APIRouter(prefix="/api", tags=["chat"])

#: `X-Accel-Buffering: no` 关掉中间层缓冲，否则流式输出会被反向代理攒成一整块；
#: `no-store` 沿用库默认（`no-cache` 允许缓存先存下来复用）；`Connection` 在这里删不掉，见 `ChatEventSourceResponse`。
SSE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Accel-Buffering": "no",
}

#: 后台 run 灰度路径下本轮 run 的标识回传头：前端从响应头取 `run_id` 存进会话状态，
#: 刷新/重连时用它调续看端点（设计 §7）。老路径没有这个头，前端按缺席处理即可。
CHAT_RUN_ID_HEADER = "X-Chat-Run-Id"

#: 单次 ASGI send 超时：半开连接下 `await send` 会无限阻塞（库默认不设超时），一直占着上游额度。
SSE_SEND_TIMEOUT_SECONDS = 30.0

#: 对话限流桶：按账号计数，与认证端点的 IP 桶分开。
_limiter: object | None = None


class InflightSlotReleaser:
    """响应级资源的释放器：在途流名额、本进程观看队列、续看 follower 计数都走这里。

    名字是历史遗留（最早只为在途名额而写），实现只认一个 `AsyncExitStack`：调用方把要归还的
    资源按同步/异步回调登记进去即可。响应生命周期与生成器 `finally` 都会调，必须幂等。

    为什么不能只靠生成器：客户端如果在首个 `__anext__` 之前断开，body iterator 一次都没启动，
    `aclose()` 对未启动的异步生成器是空操作、GC 也不会去跑它的 `finally`，返回响应之前占下的资源
    再也回不来——名额 TTL 内攒满就永久 429、队列会被 `_fanout` 一直填、follower 计数占满后
    同样的观看请求只能 429。所以真正的兜底挂在响应对象上。
    """

    __slots__ = ("_released", "_stack")

    def __init__(self, stack: AsyncExitStack) -> None:
        self._stack = stack
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    async def release(self) -> None:
        """归还资源；重复调用是空操作（多还一次就是替别的流 DECR）。"""
        if self._released:
            return
        # 先置位再 await：两者之间没有检查点，并发走到这里也只会有一个真正执行 aclose。
        self._released = True
        # 客户端断开时本次任务已被取消，普通 await 会在下一个检查点再次被取消、归还就丢了；
        # 屏蔽取消范围只为把计数还回去（与 `inflight_stream_slot` 收尾同一理由）。
        with anyio.CancelScope(shield=True):
            await self._stack.aclose()


class ChatEventSourceResponse(EventSourceResponse):
    """剥掉 sse-starlette 强制写入的 `Connection: keep-alive`（HTTP/2 禁止该标头，网关会重置流）。
    库在合并 headers 之后仍无条件写入（3.5.0 sse.py:317），只能从 `raw_headers` 删；改 `SSE_HEADERS` 拦不住。

    另外把响应作用域的资源释放挂到**响应对象**的生命周期上（`__call__` 的 finally）：
    `capacity` 收的就是 `InflightSlotReleaser`（在途名额、观看队列、follower 计数同一套机制）。
    生成器的 finally 只在「迭代已经开始」时才保证执行，而这些资源是在返回响应之前就占下的。
    """

    def __init__(self, *args: Any, capacity: InflightSlotReleaser | None = None, **kwargs: Any) -> None:  # noqa: ANN401
        # 所有 SSE 响应都拿到半开连接兜底，避免调用点漏传。
        kwargs.setdefault("send_timeout", SSE_SEND_TIMEOUT_SECONDS)
        super().__init__(*args, **kwargs)
        self._capacity = capacity

        self.raw_headers = [(name, value) for name, value in self.raw_headers if name.lower() != b"connection"]
        # `Response.headers` 缓存了持有旧列表的 MutableHeaders，丢掉缓存才会按新 raw_headers 重建。
        self.__dict__.pop("_headers", None)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        try:
            await super().__call__(scope, receive, send)
        finally:
            # 无论是正常收尾、生成器抛错，还是「一个事件都没发出去」就被取消，都从这里兜住。
            if self._capacity is not None:
                await self._capacity.release()


def get_chat_limiter():  # noqa: ANN201
    """取对话限流器；配额/后端变化时重建（让测试改 settings 后立即生效）。"""
    global _limiter
    _limiter = make_limiter(_limiter, max(settings.chat_rate_limit_per_minute, 1))
    return _limiter


async def enforce_chat_rate_limit(user: User = Depends(current_active_user)) -> None:  # noqa: B008
    """对话接口的限流依赖：按账号计数（IP 在代理后只剩代理地址，配额会退化成全站，NAT 用户还会互相挤占）。
    IP 维度留给认证端点（见 `app/api/rate_limit.py`）；本函数声明了 `current_active_user`，配额为 0 提前
    return 时登录要求依然成立。
    """
    if settings.chat_rate_limit_per_minute <= 0:
        return

    # 键必须带维度前缀：Redis 后端只按 `{prefix}:ratelimit:{key}` 拼键，三个限流桶
    # （对话 / 同步 / 改密）都用 `user:{id}` 时会共用同一个 ZSET，互相顶掉配额。
    allowed, retry_after = await get_chat_limiter().acheck(f"chat:user:{user.id}")
    if not allowed:
        # 限流器不是全局单例，too_many 自己拿不到配额，不显式传就不会发 X-RateLimit-Limit。
        raise too_many(retry_after, limit=get_chat_limiter().limit)


async def enforce_monthly_token_budget(
    user: User,
    *,
    session_factory=None,  # noqa: ANN001 - async_session_maker 或其替身，须返回异步上下文管理器
) -> None:
    """月度 token 预算：当月已用达到预算就拒绝本轮（429），在解析模型之前拦下。

    只挂在用户对话入口（`chat_stream` 首行，限流依赖之后）：

    - 预算为 0（默认）直接返回：不开 session、不查账本，未启用预算时本检查零开销、
      行为与之前一致。查账本用一条短命自有 session，查完即关，绝不能用请求级 session
      挂着整个 SSE 流（那会把连接池的一条连接占到流结束）；
    - `superadmin` 豁免：运营账号要始终能进对话排查问题，被自己的预算锁在门外是最难受的
      故障形态。按 `role` 解析等级（唯一权限判据），不读派生的 `is_superuser`——
      与 `current_admin` 同理，镜像漏同步一次就会误拦超管；
    - 已知取舍：在飞的一轮可能把当月用量冲过预算，这里只保证「下一轮开始前」生效，
      不做流中途掐断（与限流的定位一致）；标题生成、起步建议等内部模型调用不在拦截
      范围，只拦用户对话入口。查账本失败直接上抛：紧接着的模型解析同样要读库，
      库不可用时它也会失败，不会多挡一条本来能走的路。

    拒绝走 `HTTPException` 而不是 SSE `error` 事件：本检查在响应头发出之前，与同端点
    前置拒绝（`resolve_request_model` 的 400/503）同一形状；流开始后状态码已定，
    超限就只能变成 200 + 断流。
    """
    budget = settings.usage_monthly_token_budget_per_user
    if budget <= 0:
        return
    if Role.parse(getattr(user, "role", None)) >= Role.SUPERADMIN:
        return
    start, end, _label = month_range(None)
    factory = session_factory if session_factory is not None else async_session_maker
    async with factory() as session:
        spend = await get_month_spend(session, user.id, start, end)
    if spend >= budget:
        raise HTTPException(
            status_code=429,
            detail=f"本月 token 用量已达上限（预算 {budget}），请联系管理员调整额度或下月再试。",
        )


def to_sse_frame(event: ChatEvent) -> ServerSentEvent:
    """把聊天事件编码成 SSE 帧：`ServerSentEvent` 负责加 `data: ` 前缀与结尾空行。
    前端按 `\\r?\\n\\r?\\n` 分帧即可，帧转换只在这里发生一次。
    """
    return ServerSentEvent(data=event.model_dump_json())


async def resolve_request_model(model: str | None, *, role: str = ROLE_USER) -> ChatModelSnapshot:
    """解析本轮实际使用的模型：白名单 + 目标 + 窗口上限，一次读库。
    不传 model 取后台默认；一个启用模型都没有时返回 503 而不回退 `MODEL_NAME`（否则停用全部模型看起来像没生效）；
    显式 model 必须在 `known_ids` 里（`model` 只是转发给上游的字符串，不校验就能用服务端 key 调任意模型）。

    `role` 是当前登录用户角色，默认最小权限 `user`（无上下文的内部调用走这里时受限模型不可见）。
    显式请求的模型存在但角色不够（`snapshot.forbidden`）时不抛「不在可用列表」的 400：放行快照让
    对话流给出明确的「当前角色无权使用该模型」错误事件；标题/建议路径则走它们各自的降级
    （`target=None` + 库已接管时回退截断/空列表），同样不会真的调到那个模型。
    """
    snapshot = await resolve_chat_model(model, role=role)

    if model:
        if snapshot.forbidden:
            return snapshot
        if snapshot.known_ids is not None and model not in snapshot.known_ids:
            raise HTTPException(status_code=400, detail=f"模型 {model} 不在可用模型列表中，请从模型列表中选择。")
        return snapshot

    if not snapshot.key:
        raise HTTPException(status_code=503, detail="管理员尚未启用任何模型，请联系管理员。")
    return snapshot


def validate_reasoning_effort(snapshot: ChatModelSnapshot, reasoning_effort: str | None) -> None:
    """请求的思考等级必须在该模型声明的等级内，模型没声明时放行。
    `"none"`（前端 off/false 的归一化结果）始终允许：多数网关把它当独立开关而非等级项。
    """
    if not reasoning_effort or not snapshot.reasoning_levels:
        return

    normalized = normalize_reasoning_effort(reasoning_effort)
    if normalized is None or normalized == "none":
        return
    if normalized not in snapshot.reasoning_levels:
        levels = "、".join(sorted(snapshot.reasoning_levels))
        raise HTTPException(
            status_code=400,
            detail=f"模型 {snapshot.key} 不支持思考等级 {reasoning_effort}，可选等级：{levels}。",
        )


def _background_run_conflict_http(exc: chat_run_service.ActiveRunConflictError) -> HTTPException:
    """在途 run 已存在 → 409，Retry-After 给在途 run 的预计剩余（设计 §5.1）。"""
    retry_after = 5
    detail = "当前已有进行中的后台任务，请等它结束后再发起"
    if exc.active is not None:
        retry_after = max(1, int((exc.active.deadline_at - datetime.now(timezone.utc)).total_seconds()))
        detail = f"当前已有进行中的后台任务（{exc.active.run_id}），请等它结束后再发起"
    return HTTPException(status_code=409, detail=detail, headers={"Retry-After": str(retry_after)})


def _background_run_response(run_id: str):
    """初始观看流：先订阅队列、调用方再起任务（顺序保证不丢开头几条事件）。

    生成与观看解耦在这里落地：这条 SSE 只是 executor 的一个观看者，客户端断开时只摘队列
    （见 `viewer_generator` 的 finally），detached 任务继续跑并继续往事件日志里写。
    摘队列同时挂进响应级 releaser：客户端在首个 `__anext__` 之前断开时生成器不会启动，
    只靠它的 finally 会让 `_fanout` 给这条已死连接一直填队列。
    返回 `(响应, 队列)` 以便起任务失败时先摘队列再回错。
    """
    queue = chat_run_service.subscribe_run(run_id)

    # `unsubscribe_run` 只摘进程内集合，不需要 await，用同步回调登记即可。
    capacity = AsyncExitStack()
    capacity.callback(chat_run_service.unsubscribe_run, run_id, queue)
    releaser = InflightSlotReleaser(capacity)

    async def viewer_generator():
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                seq, payload = item
                yield ServerSentEvent(data=payload, id=str(seq))
        finally:
            # 与响应的 finally 重复调用是安全的（幂等），常见路径仍就近收尾。
            await releaser.release()

    response = ChatEventSourceResponse(
        viewer_generator(),
        media_type="text/event-stream",
        headers={**SSE_HEADERS, CHAT_RUN_ID_HEADER: run_id},
        capacity=releaser,
    )
    return response, queue


async def _try_background_chat(request: ChatRequest, user: User):
    """灰度开关开时 `POST /api/chat` 的后台路径；返回 None 表示走下面逐字不变的老同步路径。

    老路径的触发条件：本请求是审批续跑形状、却找不到 `waiting_approval` 的 run 行
    （例如轮次是开关打开之前在老路径跑的）——找不到就该按老行为跑完，而不是替它编一行。
    其余情况（新建一轮、或明确绑到了等待中的 run）都在这里建行/续行并起 detached 任务。

    名额口径按设计 §5.1：run **不占**在途流名额（限流靠部分唯一索引「每用户一个在途」，
    占名额只会让「发了 run 然后关页」把交互流名额锁死）；月度预算只在新建一轮时查一次，
    续跑的后续 segment 不复查（§5.4）。预算落账仍随 usage 事件在生成器既有路径发生。
    """
    if request.is_resuming_approval:
        try:
            target = await chat_run_service.find_resume_target(user.id, request.run_id)
        except chat_run_service.RunNotFoundError:
            raise HTTPException(status_code=404, detail="后台任务不存在") from None
        if target is None:
            return None
        if target.state != "waiting_approval":
            raise HTTPException(
                status_code=409,
                detail=f"后台任务当前状态为 {target.state}，无法续跑审批",
            )
        snapshot = await resolve_request_model(request.model or target.model, role=user.role)
        validate_reasoning_effort(snapshot, request.reasoning_effort)
        response, queue = _background_run_response(target.run_id)
        try:
            await chat_run_service.resume_approval_segment(
                run_id=target.run_id,
                user_id=user.id,
                snapshot=snapshot,
                request=request,
            )
        except chat_run_service.RunStateConflictError as exc:
            chat_run_service.unsubscribe_run(target.run_id, queue)
            raise HTTPException(
                status_code=409,
                detail=f"后台任务当前状态为 {exc.current.state}，无法续跑审批",
            ) from None
        except BaseException:
            # 取消/其它失败发生在响应交给 ASGI 之前：响应对象的 finally 还没机会跑，
            # 队列只能在这里摘，否则 `_fanout` 会一直给这条没人看的队列填事件。
            chat_run_service.unsubscribe_run(target.run_id, queue)
            raise
        return response

    # 新建一轮：与老路径同一前置顺序（预算 → 模型解析），然后建行、订阅、起任务。
    await enforce_monthly_token_budget(user)
    snapshot = await resolve_request_model(request.model, role=user.role)
    validate_reasoning_effort(snapshot, request.reasoning_effort)
    try:
        row = await chat_run_service.create_run_row(
            user_id=user.id,
            conversation_id=request.session_id,
            model_key=snapshot.key or None,
            client_message_id=request.client_message_id,
        )
    except chat_run_service.ActiveRunConflictError as exc:
        raise _background_run_conflict_http(exc) from None
    response, queue = _background_run_response(row.run_id)
    try:
        await chat_run_service.start_segment(
            row.run_id,
            snapshot=snapshot,
            request=request,
            user_id=user.id,
            from_state="queued",
            segment_no=1,
            initial_seq=0,
            deadline_at=row.deadline_at,
        )
    except chat_run_service.RunStateConflictError as exc:
        chat_run_service.unsubscribe_run(row.run_id, queue)
        raise HTTPException(
            status_code=409,
            detail=f"后台任务当前状态为 {exc.current.state}，无法启动",
        ) from None
    except BaseException:
        # 同上：起 segment 被取消/失败时响应还没进 ASGI，只能在这里摘队列。
        chat_run_service.unsubscribe_run(row.run_id, queue)
        raise
    return response


@router.get(
    "/models",
    response_model=ModelListResponse,
    summary="获取可用大模型列表",
    dependencies=[Depends(current_active_user)],
)
async def get_models(user: User = Depends(current_active_user)):  # noqa: B008
    """获取当前角色可用的模型列表，包含是否支持思考链、上下文窗口等元数据。

    清单按登录用户角色过滤（`min_role` 门槛）：普通用户看不到仅管理员可用的模型，
    它们也不参与默认模型的选取。
    """
    return await fetch_available_models(role=user.role)


@router.post(
    "/chat/title",
    response_model=TitleGenerateResponse,
    summary="根据提示词意向生成会话标题",
    dependencies=[Depends(current_active_user), Depends(enforce_chat_rate_limit)],
)
async def generate_title(
    request: TitleGenerateRequest,
    user: User = Depends(current_active_user),  # noqa: B008
):
    """提取首条用户提示词的意向，调用模型生成极简会话标题"""
    snapshot = await resolve_request_model(request.model, role=user.role)
    title = await generate_title_from_prompt(snapshot, request.prompt)
    return TitleGenerateResponse(title=title)


@router.post(
    "/chat/suggestions",
    response_model=StartSuggestionsResponse,
    summary="根据最近会话生成起步建议",
    dependencies=[Depends(current_active_user), Depends(enforce_chat_rate_limit)],
)
async def generate_suggestions(
    request: StartSuggestionsRequest,
    user: User = Depends(current_active_user),  # noqa: B008
):
    """空对话页的个性化起步建议：按最近几段会话让模型生成，失败返回空列表。

    空列表不是错误：前端会用内置示例兜底。这里不回 5xx 也不抛错——建议只是装饰，
    它的失败不该变成一屏报错，更不该挡住用户开始对话。
    """
    snapshot = await resolve_request_model(request.model, role=user.role)
    suggestions = await generate_start_suggestions(
        snapshot,
        request.recent,
        web_search=request.web_search,
        sandbox=request.sandbox,
        exclude=request.exclude,
        user_id=str(user.id),
    )
    return StartSuggestionsResponse(suggestions=suggestions)


@router.post(
    "/chat",
    summary="对话接口（SSE 流式输出）",
    dependencies=[Depends(current_active_user), Depends(enforce_chat_rate_limit)],
)
async def chat_stream(request: ChatRequest, user: User = Depends(current_active_user)):  # noqa: B008
    """逐字返回思考过程、工具调用与生成内容；客户端无状态上传完整历史，服务端不留会话状态。"""
    # 灰度开关开时先走后台 run 路径（建行 + detached 任务 + 初始观看流，见 `_try_background_chat`）；
    # 找不到可绑的 run（续跑形状但无在途行）时返回 None 落回下面逐字不变的老同步路径。
    # 开关关（默认）时这一段整段跳过，老路径行为不变。
    if settings.chat_background_runs_enabled:
        background_response = await _try_background_chat(request, user)
        if background_response is not None:
            return background_response
    # 月度预算在解析模型/开流之前拦（限流依赖已在上面先跑）：已超限时连一次模型解析
    # 都不做。前置拒绝走 HTTPException，与下面 resolve_request_model 的 400/503 同一形状。
    await enforce_monthly_token_budget(user)
    snapshot = await resolve_request_model(request.model, role=user.role)
    validate_reasoning_effort(snapshot, request.reasoning_effort)

    # 在途名额必须在返回响应之前占到：SSE 响应头一发出，超限就只能变成 200 + 断流（见
    # `inflight_stream_slot`）。进入在处理器、退出在响应结束之后——中间隔着 return，`async with`
    # 包不住，用 `AsyncExitStack` 把两者连起来，收尾点仍然只有一处（`InflightSlotReleaser` 保证幂等，
    # 生成器 finally 与响应 __call__ 的 finally 各调一次也只有一次真正归还）。
    capacity = AsyncExitStack()
    await capacity.enter_async_context(inflight_stream_slot(str(user.id)))
    releaser = InflightSlotReleaser(capacity)

    async def event_generator():
        try:
            async for event in stream_chat_events(
                snapshot,
                request.messages,
                reasoning_effort=request.reasoning_effort,
                context_anchor=request.context_anchor,
                cache_scope_key=str(user.id),
                # 沙箱租约归属与工具缓存的按人隔离依据；由服务端注入，绝不来自模型参数。
                user_id=user.id,
                # 会话标识只用来标记「最后是谁在用」，不是授权凭据：租约查询一律带 user_id，
                # 谎报 session_id 也只能拿到本用户自己的机器（见 `app/tools/sandbox_scope.py`）。
                session_id=request.session_id,
                # 批准/拒绝原样透传；是否真的续跑由服务层看历史形状决定（以带工具调用的 assistant 结尾）。
                approvals=request.approvals,
                # 审批回执：服务端凭它确认「这些 id 是我发出去的」（见 approval_token.py）
                approval_token=request.approval_token,
                # 拒绝理由：只随被拒条目进回灌文案，不进回执签名（见 approval_flow.py）
                approval_reasons=request.approval_reasons,
                # 服务端历史重建的水位（灰度，默认关）：开关关时服务层忽略；请求体仍照常
                # 走 pydantic 校验，回落回放也仍是这份 `messages`。
                sync_head=request.sync_head,
                # 本会话授予的权限；`None` 表示客户端未指定，由服务层使用默认授权。
                permissions=request.permissions,
            ):
                yield to_sse_frame(event)
        finally:
            # 无论正常收尾、异常还是客户端断开都要归还名额；不还就只能等 TTL 过期。
            # 与响应的 finally 重复调用是安全的（幂等），这里只为「已经迭代起来」的常见路径
            # 不依赖响应对象而保留一处就近的收尾。
            await releaser.release()

    return ChatEventSourceResponse(
        event_generator(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
        capacity=releaser,
    )
