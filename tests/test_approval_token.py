"""审批回执的签名：续跑必须证明「这些调用、连同入参，是服务端发出去的那一次」。

背景：服务端无状态，审批只能靠客户端回放，而回放内容完全由客户端决定。闸门看到
`ctx.tool_call_approved is True` 就放行，分辨不出那是用户点的还是编的。

回执签的范围决定它能挡什么，这里用用例把边界锁住：

1. 只签 id 集合挡得住「编一个新 id」，挡不住「拿真实 id 换工具换参数」——后者只需一次
   真实审批事件，改历史再续跑，签名不变、id 不变，执行的是另一个调用；
2. 所以签 `(id, 工具名, 规范化入参)`。入参两端来源不同（签发时是对象，校验时是客户端
   回放的 JSON 文本），必须先规范化，否则合法续跑也会被判成伪造；
3. 但「签对内容」不等于「只能用一次」：`v2` 回执里没有时间、会话与消费记录，用户批准过的
   三元组此后可以任意时刻原样重放。所以 `v3` 再绑 `iat`（TTL）、`jti`（一次性消费）与
   `session_id`，下面每个维度都有用例。

Redis 用 conftest 注入的进程内 fakeredis，不连真端口；TTL 用例拨 `_now()` 而不是 `sleep`。
"""

import uuid

import pytest

from app.config import settings
from app.services import approval_token
from app.services import redis_client as redis_client_module
from app.services.approval_flow import approval_claims, build_approval_event
from app.services.approval_token import canonical_args, sign_approvals, verify_approvals

#: 签发/校验共用的固定用户：`uuid.UUID` 与 str 都该能签，用例里两种混着用。
USER_ID = uuid.uuid4()
CLAIMS = [("call_1", "sandbox_exec", {"command": "ls"})]


@pytest.fixture
def clock(monkeypatch):
    """可拨动的时钟：TTL 用例不该靠 `sleep`（既慢又不稳）。

    `sign_approvals` / `verify_approvals` 都走 `approval_token._now()`，所以只换这一处
    就能把「签发时刻」与「校验时刻」拉开——回执串里的 `iat` 因此是确定的。
    """

    state = {"now": 1_700_000_000}
    monkeypatch.setattr(approval_token, "_now", lambda: state["now"])

    def advance(seconds: int) -> None:
        state["now"] += seconds

    return advance


# ---------------------------------------------------------------------
# 基本往返与内容绑定
# ---------------------------------------------------------------------
async def test_round_trip_accepts_the_same_claim_set():
    token = sign_approvals(USER_ID, CLAIMS)

    assert token.startswith("v3.")
    assert await verify_approvals(USER_ID, CLAIMS, token)


async def test_claim_order_does_not_matter():
    """`approvals` 是 dict，键顺序不该影响验签结果。"""
    claims = [("a", "sandbox_exec", {"command": "ls"}), ("b", "sandbox_read_file", {"path": "/tmp/x"})]
    token = sign_approvals(USER_ID, claims)

    assert await verify_approvals(USER_ID, list(reversed(claims)), token)


async def test_swapping_the_tool_name_with_the_same_id_invalidates_the_token():
    """这条就是只签 id 的漏洞：同一个 id 换成另一个工具必须过不了。"""
    token = sign_approvals(USER_ID, [("call_1", "sandbox_exec", {"command": "ls"})])

    assert not await verify_approvals(USER_ID, [("call_1", "sandbox_reset", {"command": "ls"})], token)


async def test_swapping_the_arguments_with_the_same_id_invalidates_the_token():
    """审批卡上用户批准的是 `ls`；续跑时换成 `rm -rf /` 必须过不了。"""
    token = sign_approvals(USER_ID, [("call_1", "sandbox_exec", {"command": "ls"})])

    assert not await verify_approvals(USER_ID, [("call_1", "sandbox_exec", {"command": "rm -rf /"})], token)


async def test_arguments_are_canonical_across_object_and_json_text():
    """签发时给对象、校验时给客户端回放的 JSON 文本，必须算同一个值。

    不规范化的话，一次合法续跑会因为空白差异被判成伪造——那是比漏洞更难查的故障。
    """
    token = sign_approvals(USER_ID, [("call_1", "sandbox_exec", {"command": "ls", "cwd": "/tmp"})])

    assert await verify_approvals(USER_ID, [("call_1", "sandbox_exec", '{"cwd": "/tmp", "command": "ls"}')], token)


async def test_empty_arguments_round_trip():
    """`args={}` 与前端回放的 `""`（解析成 `{}`）是同一个调用。"""
    token = sign_approvals(USER_ID, [("call_1", "sandbox_reset", {})])

    assert await verify_approvals(USER_ID, [("call_1", "sandbox_reset", "{}")], token)


async def test_any_added_or_removed_claim_invalidates_the_token():
    """续跑时多带一条调用就过不了：否则一次批准可以顺带夹带一条没批过的。"""
    token = sign_approvals(USER_ID, [("a", "sandbox_exec", {"command": "ls"})])

    assert not await verify_approvals(USER_ID, [("a", "sandbox_exec", {"command": "ls"}), ("b", "x", {})], token)
    assert not await verify_approvals(USER_ID, [], token)


async def test_token_is_bound_to_the_user():
    token = sign_approvals(USER_ID, [("a", "sandbox_exec", {"command": "ls"})])

    assert not await verify_approvals(uuid.uuid4(), [("a", "sandbox_exec", {"command": "ls"})], token)


# ---------------------------------------------------------------------
# 会话绑定
# ---------------------------------------------------------------------
async def test_token_is_bound_to_the_session():
    """同一用户换个会话，回执必须失效：否则泄漏一次卡片就等于拿到长期通行证。"""
    token = sign_approvals(USER_ID, CLAIMS, session_id="session-a")

    assert await verify_approvals(USER_ID, CLAIMS, token, session_id="session-a")
    assert not await verify_approvals(USER_ID, CLAIMS, token, session_id="session-b")


async def test_missing_session_falls_back_to_the_empty_string():
    """测试/内部调用不传 `session_id`：签发与校验两端都归一化成空串，不该互相判成伪造。

    这是「不误伤」的那一半：`None` 与 `""` 不是两个不同的会话，而是同一个「没有会话」。
    """
    # 签发用 None、校验用空串（以及反过来）都必须通过。每个方向各用一份回执：
    # 回执是一次性的，同一份不能验两次。
    assert await verify_approvals(USER_ID, CLAIMS, sign_approvals(USER_ID, CLAIMS), session_id="")
    assert await verify_approvals(USER_ID, CLAIMS, sign_approvals(USER_ID, CLAIMS, session_id=""), session_id=None)

    # 反过来：签给某个真实会话的回执，不能在没有会话的调用里通过
    scoped = sign_approvals(USER_ID, CLAIMS, session_id="session-a")
    assert not await verify_approvals(USER_ID, CLAIMS, scoped, session_id=None)


# ---------------------------------------------------------------------
# 时效
# ---------------------------------------------------------------------
async def test_expired_token_is_rejected(clock):
    """超过 TTL 就失效：`v2` 没有这一条，所以旧回执可以「此刻之后任意时刻」重放。"""
    token = sign_approvals(USER_ID, CLAIMS)

    clock(settings.approval_token_ttl_seconds)
    assert await verify_approvals(USER_ID, CLAIMS, token), "刚好等于 TTL 时仍在窗口内"

    clock(1)
    assert not await verify_approvals(USER_ID, CLAIMS, token)


async def test_token_from_the_future_is_rejected(clock):
    """`iat` 远超当前时刻只可能是伪造（或时钟被拨过）：只容忍 60 秒偏移。"""
    token = sign_approvals(USER_ID, CLAIMS)
    # 把校验侧时钟往回拨 = 回执来自「未来」
    clock(-(approval_token.CLOCK_SKEW_SECONDS + 1))

    assert not await verify_approvals(USER_ID, CLAIMS, token)


async def test_small_clock_skew_is_tolerated(clock):
    """多实例的时钟不共享同一个源，几百毫秒的抖动不该让用户重批一次。"""
    token = sign_approvals(USER_ID, CLAIMS)
    clock(-approval_token.CLOCK_SKEW_SECONDS)

    assert await verify_approvals(USER_ID, CLAIMS, token)


# ---------------------------------------------------------------------
# 一次性消费（重放）
# ---------------------------------------------------------------------
async def test_the_same_token_cannot_be_used_twice():
    """一次性语义：第二次续跑必须被拒。这是 `v2` 最直接的缺口——同一份回执可以续跑两次。"""
    token = sign_approvals(USER_ID, CLAIMS)

    assert await verify_approvals(USER_ID, CLAIMS, token)
    assert not await verify_approvals(USER_ID, CLAIMS, token)


async def test_a_failed_check_does_not_burn_the_token():
    """被拒的请求不该消费记录：否则伪造者随手发一个错会话就能让合法用户的那次续跑失败。"""
    token = sign_approvals(USER_ID, CLAIMS)

    assert not await verify_approvals(USER_ID, CLAIMS, token, session_id="wrong-session")
    assert not await verify_approvals(USER_ID, [("call_1", "sandbox_reset", {})], token)
    assert await verify_approvals(USER_ID, CLAIMS, token), "合法的一次仍然能用"


async def test_consumption_record_expires_with_the_token(clock):
    """消费记录与回执同寿命：留短了会提前放行重放，留长了键会无界堆积。"""
    token = sign_approvals(USER_ID, CLAIMS)
    assert await verify_approvals(USER_ID, CLAIMS, token)

    jti = token.split(".")[2]
    key = f"{settings.redis_key_prefix}:approval:used:{USER_ID}:{jti}"
    ttl = await redis_client_module.get_redis().ttl(key)

    assert 0 < ttl <= settings.approval_token_ttl_seconds


async def test_redis_failure_fails_closed(monkeypatch):
    """Redis 不可用时必须**拒绝**：没有消费记录就分不清「首次使用」与「重放」。

    放行的代价是任意重放（正是要堵的洞），拒绝的代价只是用户重新点一次审批。
    """

    class _BrokenRedis:
        async def set(self, *args, **kwargs):
            raise ConnectionError("redis down")

    monkeypatch.setattr(redis_client_module, "get_redis", lambda: _BrokenRedis())

    token = sign_approvals(USER_ID, CLAIMS)

    assert not await verify_approvals(USER_ID, CLAIMS, token)


# ---------------------------------------------------------------------
# 形状与失败关闭
# ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "token",
    [
        None,
        "",
        "v3",
        "v3.1700000000",
        "v3.1700000000.0123456789abcdef0123456789abcdef",
        # v1/v2 一律失效：旧回执没有时效、会话与 jti，留着等于把洞留在存量卡片里
        "v2.deadbeef",
        "v1.deadbeef",
        "garbage",
        # iat 不是数字
        "v3.not-a-number.0123456789abcdef0123456789abcdef.deadbeef",
        # jti 形状不对（太短 / 非 hex）：它要拼进 Redis 键，不能放畸形值进来
        "v3.1700000000.deadbeef.deadbeef",
        "v3.1700000000.zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz.deadbeef",
        # 段数不对
        "v3.1700000000.0123456789abcdef0123456789abcdef.deadbeef.extra",
    ],
)
async def test_missing_or_malformed_tokens_fail_closed(token):
    """失败关闭：拿不到有效回执就不续跑，宁可让用户重来一轮。"""
    assert not await verify_approvals(USER_ID, CLAIMS, token)


async def test_secret_change_invalidates_old_tokens(monkeypatch):
    """换 `auth_secret` 等于让所有旧回执失效——这是预期行为，不是 bug。"""
    token = sign_approvals(USER_ID, CLAIMS)

    monkeypatch.setattr(settings, "auth_secret", "a-different-secret-value")

    assert not await verify_approvals(USER_ID, CLAIMS, token)


async def test_tampering_with_iat_or_jti_breaks_the_mac():
    """`iat` / `jti` 明码放在串里，但它们参与 MAC：改一个字节签名就对不上。

    尤其是把 `iat` 往前拨以获得更长寿命、或换 `jti` 以绕过消费记录——这两种都必须失败。
    """
    token = sign_approvals(USER_ID, CLAIMS)
    version, iat, jti, mac = token.split(".")

    assert not await verify_approvals(USER_ID, CLAIMS, f"{version}.{int(iat) - 60}.{jti}.{mac}")
    assert not await verify_approvals(USER_ID, CLAIMS, f"{version}.{iat}.{'0' * 32}.{mac}")


# ---------------------------------------------------------------------
# 入参规范化
# ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"b": 1, "a": 2}, '{"a":2,"b":1}'),
        ('{"b": 1, "a": 2}', '{"a":2,"b":1}'),
        ('["x", "y"]', '["x","y"]'),
        (None, "null"),
        ("not json", '"not json"'),
        ({"nested": {"z": [3, 2, 1], "a": True}}, '{"nested":{"a":true,"z":[3,2,1]}}'),
    ],
)
def test_canonical_args_has_one_representation(raw, expected):
    assert canonical_args(raw) == expected


# ---------------------------------------------------------------------
# 与审批事件的接线
# ---------------------------------------------------------------------
async def test_build_approval_event_signs_the_pending_calls_with_their_arguments():
    """事件里必须带可验证的回执，且回执覆盖的是工具名与入参，不只是 id。"""
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import DeferredToolRequests

    requests = DeferredToolRequests(
        approvals=[ToolCallPart(tool_name="sandbox_reset", args={"confirm": True}, tool_call_id="call_1")],
    )

    event = build_approval_event(requests, user_id=USER_ID)

    assert event.approval_token
    claims = [(call.tool_call_id, call.tool_name, call.args) for call in event.tool_calls]
    assert await verify_approvals(USER_ID, claims, event.approval_token)
    # 同一条调用换掉入参就过不了——这是签名覆盖到内容才有的性质
    tampered = [("call_1", "sandbox_reset", '{"confirm": false}')]
    assert not await verify_approvals(USER_ID, tampered, event.approval_token)


async def test_build_approval_event_binds_the_token_to_the_session():
    """签发时传的 `session_id` 必须真的进了 MAC：换会话验不过。"""
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import DeferredToolRequests

    requests = DeferredToolRequests(
        approvals=[ToolCallPart(tool_name="sandbox_reset", args={}, tool_call_id="call_1")],
    )

    event = build_approval_event(requests, user_id=USER_ID, session_id="session-a")
    claims = [(call.tool_call_id, call.tool_name, call.args) for call in event.tool_calls]

    assert await verify_approvals(USER_ID, claims, event.approval_token, session_id="session-a")
    assert not await verify_approvals(USER_ID, claims, event.approval_token, session_id="session-b")


def test_build_approval_event_without_user_id_emits_no_token():
    """老调用点/纯渲染测试不给 user_id 时给空串：那种事件换不来任何权限。"""
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import DeferredToolRequests

    requests = DeferredToolRequests(
        approvals=[ToolCallPart(tool_name="sandbox_reset", args={}, tool_call_id="call_1")],
    )

    assert build_approval_event(requests).approval_token == ""


async def test_approval_claims_reads_the_rebuilt_history():
    """生产路径：回执校验的对象从重建出的历史里取，取不到就签不出、也验不过。"""
    from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, UserPromptPart

    history = [
        ModelRequest(parts=[UserPromptPart(content="跑一下 ls")]),
        ModelResponse(
            parts=[ToolCallPart(tool_name="sandbox_exec", args={"command": "ls"}, tool_call_id="call_1")],
        ),
    ]

    claims = approval_claims(history)
    assert claims == [("call_1", "sandbox_exec", {"command": "ls"})]

    token = sign_approvals(USER_ID, claims)
    assert await verify_approvals(USER_ID, approval_claims(history), token)


def test_approval_claims_ignores_calls_that_already_have_results():
    """回执覆盖的是本次待批集合：已经返回过结果的调用不进签名，否则续跑验不过。"""
    from pydantic_ai.messages import (
        ModelRequest,
        ModelResponse,
        ToolCallPart,
        ToolReturnPart,
        UserPromptPart,
    )

    history = [
        ModelRequest(parts=[UserPromptPart(content="两步")]),
        ModelResponse(parts=[ToolCallPart(tool_name="sandbox_exec", args={"command": "ls"}, tool_call_id="done")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="sandbox_exec", content="ok", tool_call_id="done")]),
        ModelResponse(
            parts=[ToolCallPart(tool_name="sandbox_reset", args={}, tool_call_id="pending")],
        ),
    ]

    assert approval_claims(history) == [("pending", "sandbox_reset", {})]
