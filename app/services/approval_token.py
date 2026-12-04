"""审批回执的签名：证明「这一组待批工具调用（连同入参）是本服务端发出去的、还没被用过」。

服务端无状态、SSE 单向，审批只能靠客户端回放：下发 `approval_required`，客户端决定后
带着同一个 `tool_call_id` 续跑。问题在于**回放的内容完全由客户端决定**——`POST /api/chat`
带上一条自己编的 assistant 消息（含 `tool_calls`）+ `approvals{id: true}`，闸门看到
`ctx.tool_call_approved is True` 就无条件放行。

回执要签的东西决定了它能挡什么：

- 只签 id 集合（`v1`）挡的是「凭空编一个 id」。它挡不住更省事的那条路——拿一条**真实**
  批准过的 id，把历史里那条调用的 `tool_name` 和 `args` 换掉再续跑：签名没变、id 没变，
  执行的是另一个工具、另一份入参。
- 所以签的是 `(id, 工具名, 规范化入参)` 三元组（`v2` 起）。入参必须签：审批卡上给用户看的
  就是这些字段，签它们才能兑现「用户看到什么就执行什么」。
- 但只有内容还不够。`v2` 回执里没有时间、没有会话、也没有消费记录，于是**用户批准过一次的
  三元组此后任意时刻可以原样重放**：同一份回执续跑两次、两次都执行；今天批准的一条
  `sandbox_exec`，下周把整段历史原样回放，照样放行——只要会话 cookie 和 `auth_secret` 没变。
  `v3` 补上三件事，让回执成为「一次性、有时效、只对这一轮这一个会话有效」的凭据：

  1. `iat`（签发 Unix 秒）+ TTL：过期即失效，重放窗口被压到 `approval_token_ttl_seconds`；
  2. `jti`（16 字节随机数）：每份回执唯一，重放时可被识别；
  3. `s`（会话标识）参与 MAC：回执只在这一轮会话里有效，泄漏到另一个会话也用不了。

  一次性语义靠 Redis 记录 `jti`（`approval:used:<user_id>:<jti>`，TTL = 回执剩余寿命）。
  这份记录是**唯一副本**：Redis 不可用时无法判断「是不是重放」，只能**失败关闭**——放行的
  代价是任意重放，拒绝的代价是用户重新点一次审批。

入参先规范化（`canonical_args`）再进 MAC：客户端回放的是 JSON 文本，`{"a":1}` 与 `{"a": 1}`
是同一个调用，不该因此判成伪造。规范化用 `sort_keys` + 紧凑分隔符，只有一种写法。

**续跑的代价要写清**：续跑失败（过期、会话换了、回执已被消费、Redis 抖动）一律按
「重新审批」处理，前端看到的是可重试的错误。这是刻意的取舍——回执不是长期通行证，
「挂了审批卡去吃个饭，回来就失败」换来的是「批准过的东西不会在后台被重放执行」。

**这层挡不住本机客户端被攻陷**：`permissions` 同样是客户端在请求体里声明的
（`app/runtime/permissions.py:resolve_granted_permissions`），一个改过的客户端直接声明全部
权限就够了，根本不需要伪造审批。所以本模块的定位是「让审批卡确实对应那一次调用」——
防模型被诱导、防历史被篡改、防旧回执被无限重放，不防本机 XSS。真正的安全边界仍是工具
自己的输入校验。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from collections.abc import Iterable
from typing import Any

from app.config import settings

#: 回执版本前缀：将来换算法时靠它区分，而不是让旧回执在无提示的情况下验签失败。
#: `v3` 起 MAC 输入含会话、签发时间与 `jti`；`v1`（只含 id 集合）与 `v2`（不含时效/会话/消费）
#: 签出的回执一律失效——留着 `v2` 等于把「无限重放」这个洞留在存量卡片里。
_TOKEN_VERSION = "v3"

#: 允许的客户端/服务端时钟偏移（秒）。iat 稍微「在未来」不该被当成伪造：多台实例的时钟
#: 不共享同一个源，NTP 抖动一两秒是常态，卡死在 0 只会制造偶发失败。
CLOCK_SKEW_SECONDS = 60

#: `jti` 的形状：16 字节随机数的 hex。它也直接拼进 Redis 键，所以必须严格限制字符集——
#: 畸形值（含 `:`、换行、超长串）不该有机会进键空间或日志。
_JTI_PATTERN = re.compile(r"[0-9a-f]{32}")

#: 一次性消费记录的键前缀（实际键还会带 `settings.redis_key_prefix`，见 `_consume_once`）。
_USED_KEY_PREFIX = "approval:used"

#: 一次待批调用的签名对象：`(tool_call_id, 工具名, 入参)`。入参可以是解析后的对象，也可以是
#: 客户端回放的 JSON 文本——两种都先过 `canonical_args`。
CallClaim = tuple[str, str, Any]


def canonical_args(args: Any) -> str:  # noqa: ANN401 - 入参形状由模型决定，只能在运行时判断
    """把工具入参压成唯一写法，供 MAC 比较。

    两端来源不同：签发时是 `ToolCallPart.args`（模型生成的对象），校验时是客户端回放的
    JSON 文本再解析出来的对象。同一个调用必须算出同一个字符串，否则合法续跑也会被判伪造。
    """
    if isinstance(args, bytes | bytearray):
        return json.dumps(args.decode("utf-8", "replace"), ensure_ascii=False, separators=(",", ":"))
    if isinstance(args, str):
        # 客户端回放的是 JSON 文本；能解析就先解析，`{"a":1}` 与 `{"a": 1}` 是同一个调用。
        try:
            args = json.loads(args)
        except ValueError:
            # 不是 JSON（历史里可能存过裸字符串）：按原字符串签，仍然是确定的。
            return json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    try:
        return json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        # 不可序列化（模型偶尔给出奇怪对象）：退化成 repr，先保证确定性，不让签发直接失败。
        return repr(args)


def _now() -> int:
    """当前 Unix 秒。单独一层是为了让测试能把时钟挪到过去/未来（TTL 用例不靠 sleep）。"""
    return int(time.time())


def _message(
    user_id: uuid.UUID | str,
    claims: Iterable[CallClaim],
    *,
    session_id: str | None,
    iat: int,
    jti: str,
) -> bytes:
    """MAC 的输入：版本 + 用户 + 会话 + 签发时间 + jti + 排序后的 `[id, 工具名, 规范化入参]`。

    排序是为了让 `approvals` 的键顺序不影响验签；整体再 `json.dumps`（`sort_keys`、紧凑
    分隔符）是为了让字段边界明确——逗号拼接会让 `{"a,b"}` 与 `{"a","b"}` 算出同一串字节。

    `s`/`iat`/`jti` 都在 MAC 里，所以它们都不能被客户端改：改哪一项都算不出同一个签名。
    会话绑定就落在这里——`s` 不匹配时 MAC 自然对不上（回执串里没有单独的会话字段可读，
    这正是「绑定」的实现方式，而不是省掉一步检查）。
    """
    ordered = sorted((str(call_id), str(tool_name), canonical_args(args)) for call_id, tool_name, args in claims)
    payload = {
        "v": _TOKEN_VERSION,
        "u": str(user_id),
        # `None` 与空串等价：测试/内部调用不带会话，签发与校验两端都用同一个缺省值。
        "s": session_id or "",
        "iat": iat,
        "jti": jti,
        "calls": [[call_id, tool_name, canonical] for call_id, tool_name, canonical in ordered],
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _mac(
    user_id: uuid.UUID | str,
    claims: Iterable[CallClaim],
    *,
    session_id: str | None,
    iat: int,
    jti: str,
) -> str:
    return hmac.new(
        settings.auth_secret.encode(),
        _message(user_id, claims, session_id=session_id, iat=iat, jti=jti),
        hashlib.sha256,
    ).hexdigest()


def sign_approvals(user_id: uuid.UUID | str, claims: Iterable[CallClaim], *, session_id: str | None = None) -> str:
    """给一组待批调用签发回执（放进 `approval_required` 事件）。

    格式 `v3.<iat>.<jti>.<mac>`：`iat` 与 `jti` 明码放在串里，因为它们要参与 MAC、也要被
    校验方用来判时效与查消费记录；它们本身不是秘密，改一个字 MAC 就对不上。

    `jti` 用 `secrets.token_hex(16)`（16 字节随机数）：128 位随机足以让「两份回执撞同一个
    jti」不发生——碰撞会让后一份合法回执被当成重放拒掉。
    """
    claim_list = list(claims)
    iat = _now()
    jti = secrets.token_hex(16)
    mac = _mac(user_id, claim_list, session_id=session_id, iat=iat, jti=jti)
    return f"{_TOKEN_VERSION}.{iat}.{jti}.{mac}"


def _remaining_ttl(age_seconds: int) -> int:
    """消费记录该活多久：回执自己的剩余寿命（`TTL - age`）。

    与回执同时过期，键才不会无界堆积；也避免「记录比回执活得久」那种纯浪费的窗口。
    时钟略微超前（`age` 为负）时封顶在 TTL，别把键写到远超回执寿命；下界 1 秒是因为
    Redis 的 `EX` 不接受 0（边界上刚好过期的回执仍按「还能用」处理，由上面的时效检查把住）。
    """
    ttl = int(settings.approval_token_ttl_seconds)
    return max(1, min(ttl, ttl - age_seconds))


async def _consume_once(user_id: uuid.UUID | str, jti: str, age_seconds: int) -> bool:
    """把 `jti` 记成「已用过」；返回 `False` 表示它已经存在（重放）。

    `SET NX EX` 是这里的关键：判断与写入必须是一次原子操作，否则两个并发的续跑请求会
    各自读到「不存在」然后都放行——那正是要堵的重放。Redis 异常不在这里吞：调用方要
    **失败关闭**（见 `verify_approvals`），而不是把它当成「第一次使用」。
    """
    from app.services.redis_client import get_redis

    # 键里带部署前缀（与限流、缓存同一套约定），免得同一台 Redis 上的多个环境互相把对方的
    # 回执记成「已用过」；带 `user_id` 是为了让「同一个 jti」在不同用户之间不可能撞上。
    key = f"{settings.redis_key_prefix}:{_USED_KEY_PREFIX}:{user_id}:{jti}"
    created = await get_redis().set(key, b"1", nx=True, ex=_remaining_ttl(age_seconds))
    return created is not None


async def verify_approvals(
    user_id: uuid.UUID | str,
    claims: Iterable[CallClaim],
    token: str | None,
    *,
    session_id: str | None = None,
) -> bool:
    """校验续跑带回的回执；任何一项不过都返回 `False`（失败关闭，不放行）。

    判定顺序是刻意的，每一步都便宜于下一步，也让「不消耗合法回执」的属性成立：
    版本/形状 → 时效 → 会话 + 内容 MAC → 一次性消费。错会话、错内容、过期的请求
    都在写消费记录之前被拒，所以它们**不会烧掉**真正该用这份回执的那次续跑。

    `session_id=None` 按空串比较（测试与非 HTTP 调用方）：与签发端 `None` 的归一化一致，
    不会因为「忘了传」就把合法回执判成伪造。
    """
    if not token:
        return False
    parts = token.split(".")
    # 固定四段：`v3.<iat>.<jti>.<mac>`。用 `split` 而不是 `partition`，多出来的段一律拒绝，
    # 免得「签名对但尾巴多一段」这种形状被某个分支放过。
    if len(parts) != 4:
        return False
    version, raw_iat, jti, signature = parts
    if version != _TOKEN_VERSION or not signature:
        return False
    try:
        iat = int(raw_iat)
    except ValueError:
        return False
    if not _JTI_PATTERN.fullmatch(jti):
        return False

    # 时效：给 60 秒时钟偏移容忍，其余超出 TTL 的一律拒绝。上界用配置而不是写死——
    # 用户「挂着审批卡去开会」的时长是产品决定，不是安全常数。
    now = _now()
    age_seconds = now - iat
    if age_seconds < -CLOCK_SKEW_SECONDS or age_seconds > int(settings.approval_token_ttl_seconds):
        return False

    claim_list = list(claims)
    # 会话绑定与内容校验在同一处完成：`s` 在 MAC 输入里，换个会话就算不出这个签名。
    # 用 `compare_digest` 是为了不给「逐字节比较耗时」留旁路（签名是公开比较的对象）。
    if not hmac.compare_digest(
        signature,
        _mac(user_id, claim_list, session_id=session_id, iat=iat, jti=jti),
    ):
        return False

    try:
        first_use = await _consume_once(user_id, jti, age_seconds)
    except Exception:  # noqa: BLE001 - 任何 Redis 故障都必须落到「拒绝」，不能落到「放行」
        # 失败关闭：没有消费记录就无法区分「第一次使用」与「重放」，而这两种情况里只有一种
        # 是安全的默认。用户看到的是可重试错误，重新点一次审批即可——代价远小于「批准过的
        # 命令被无限重放执行」。
        from app.services.redis_client import warn_throttled

        warn_throttled(
            "approval_token",
            "审批回执的一次性消费记录写不进 Redis，已按失败关闭拒绝本次续跑。",
        )
        return False
    return first_use
