"""上下文窗口预算：粗估 token 用量，并给出本轮历史可用的上限。

历史由客户端全量回放，只靠 40 万字符上限兜底，而中文早已溢出 32k/128k 窗口，溢出会被
上游 400 拒绝并映射成错误的「模型不可用」。估算刻意不接分词器：要的是量级，且偏高是安全方向。
"""

import asyncio
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from app.config import settings
from app.schemas.chat import ChatMessage, ContextAnchor
from app.services.agent_factory import render_system_prompt
from app.services.model_service import get_model_limits

logger = logging.getLogger(__name__)

#: 单条消息的结构性开销（role 标记、消息分隔符）。多数 chat 模板每条 3~5 token。
MESSAGE_OVERHEAD_TOKENS = 4

#: 工具 JSON schema 的固定开销：工具集运行时装配，精确估算要复刻 pydantic-ai 的生成
#: 逻辑，不值；按当前工具集量级取常量，方向同样是「宁可多留」。
TOOL_SCHEMA_OVERHEAD_TOKENS = 512

#: 非 ASCII 文本每 token 覆盖的字符数（英文约 4，中日韩接近 1）。两者分开算，而不是
#: 整段一律按 4 折算——那会把中文用量低估到四分之一，正是要拦的场景。
ASCII_CHARS_PER_TOKEN = 4

#: 象形符号（emoji）与汉字扩展 B 及以上的**每字符** token 数。
#:
#: 这两类既不落在 ASCII 的「4 字符/token」档，也不是「1 字符 ≈ 1 token」的常规宽字符，
#: 用 cl100k_base 实测（每样本 20~60 字符）：😀 2.0、😀🎉🔥👍🏽 2.8、⬛⭐⬜ 2.67、
#: 𠀀𠀁𠀂 3.0 token/字。旧口径把它们当窄字符按 1/4 算，低估 8~11 倍——「塞一堆 emoji」
#: 就能让真实 prompt 撑到估算的十倍而预检完全不动，守卫形同虚设。
#: 取 2 而非实测的 2.8~3：单码位 emoji 恰好 2 token，只有带肤色/ZWJ 的合字才到 3；
#: 估算要的是量级，且不能把正常使用表情的对话判成超限。
DENSE_CHARS_TOKENS = 2

#: 单次估算的字符数阈值：超过就把估算挪进线程。40 万字符的逐字符循环要 300~500ms，足够让
#: 同进程其它对话明显卡顿；阈值也不能太小，`asyncio.to_thread` 自身要付线程池调度开销。
THREAD_ESTIMATE_CHARS_THRESHOLD = 50_000

#: 锚点可信的「低置信下限」：前缀估算的这个比例。估算按宽字符 1、窄字符 1/4 取**上界**
#: （实测英文真实约 5.47 字符/token），而可容忍的下界要到宽字符 1/2、窄字符 1/8——
#: 换一个分词器，同一段文本的 token 数可以少掉一半。把估算折半就落在下界上，所以这里
#: 只用它挡「报一个数量级偏小的值来跳过预检」，低于它的锚点被钳到这个下限、而不是丢弃。
ANCHOR_TRUST_FLOOR_RATIO = 0.5


def _is_wide_char(char: str) -> bool:
    """是否属于「一个字符接近一个 token」的文字（中日韩 + 全角标点）。

    用区间判断而非 `unicodedata.east_asian_width`：后者含 Ambiguous 类别（Greek、
    Cyrillic 等），按宽字符算会把一大片西文用量翻四倍。
    """
    code = ord(char)
    return (
        0x1100 <= code <= 0x11FF  # 谚文字母
        or 0x2E80 <= code <= 0x303F  # 中日韩部首、标点
        or 0x3040 <= code <= 0x30FF  # 假名
        or 0x3400 <= code <= 0x4DBF  # 汉字扩展 A
        or 0x4E00 <= code <= 0x9FFF  # 汉字
        or 0xAC00 <= code <= 0xD7AF  # 谚文音节
        or 0xF900 <= code <= 0xFAFF  # 汉字兼容
        or 0xFE30 <= code <= 0xFE4F  # 兼容形式的标点
        or 0xFF00 <= code <= 0xFF60  # 全角 ASCII
        or 0xFFE0 <= code <= 0xFFE6  # 全角符号
        # 汉字扩展 B 及以上不在这里：它们的实测密度是 3 token/字，见 `_is_dense_char`
    )


def _is_dense_char(char: str) -> bool:
    """是否属于「一个字符要花多个 token」的符号：emoji/象形符号与扩展 B 及以上汉字。

    单独一张表而不是并进 `_is_wide_char`：后者的语义是「1 字符 ≈ 1 token」，这两类实测是
    它的 2~3 倍，混在一档里就没法解释某一档为什么取 2。判定顺序上必须**先**问这里。
    """
    code = ord(char)
    return (
        0x2600 <= code <= 0x27BF  # 杂项符号、丁巴特（☀★❤ 等）
        or 0x2B00 <= code <= 0x2BFF  # 杂项符号与箭头（⬛⭐ 等）
        or 0x1F000 <= code <= 0x1FAFF  # emoji 主体（含区域指示符与组合修饰符）
        or code == 0xFE0F  # 变体选择符 VS16：把前面的普通字符改成 emoji 呈现，本身也占 token
        or 0x20000 <= code <= 0x3FFFF  # 汉字扩展 B 及以上
    )


#: UTF-8 首字节的分类表：把 2/3/4 字节字符的首字节映射成固定值，之后用 `bytes.count`
#: 在 C 层数个数。逐字符 Python 循环要 0.5µs/字符，10M 字符就是 6 秒——正好卡在每轮
#: 对话的预检路径上。这里只用它数 4 字节字符（以及未来可能的统计），3 字节里的宽/窄
#: 由 `_WIDE_BMP_RE` 按真实区间判定：不能假设「3 字节 = 宽字符」，U+0800–U+2E7F 等
#: 区段（天城文/泰文/藏文）都是 3 字节窄字符。
#:
#: 4 字节字符（U+10000 以上）**大部分**是密集档（emoji 与汉字扩展 B），但 `_is_dense_char`
#: 只认 U+1F000–U+1FAFF 与 U+20000–U+3FFFF，其余非 BMP 段仍要扣回窄字符，见
#: `_NARROW_ASTRAL_RE`。分档结果与逐字符谓词逐位一致，`tests/test_token_budget.py`
#: 的参考实现会对任意文本做等值断言。
_LEAD_CLASS_TABLE = bytearray(range(256))
for _byte in range(0xC2, 0xE0):  # 2 字节字符的首字节
    _LEAD_CLASS_TABLE[_byte] = 0xC0
for _byte in range(0xE0, 0xF0):  # 3 字节字符的首字节
    _LEAD_CLASS_TABLE[_byte] = 0xE0
for _byte in range(0xF0, 0xF5):  # 4 字节字符的首字节（UTF-8 上限 U+10FFFF）
    _LEAD_CLASS_TABLE[_byte] = 0xF0
_LEAD_CLASS = bytes(_LEAD_CLASS_TABLE)

#: BMP 里的密集符号区：杂项符号、杂项符号与箭头、变体选择符 VS16。
_DENSE_BMP_RE = re.compile("[\u2600-\u27bf\u2b00-\u2bff\ufe0f]")

#: BMP 里的宽字符区，与 `_is_wide_char` 逐区间一致。不能再用「3 字节 = 宽字符」近似：
#: U+0800–U+2E7F（天城文/泰文/藏文等）、U+3100–U+33FF（注音等）、U+D7B0–U+D7FF、
#: U+FB00–U+FE2F、U+FF61–U+FFDF 都是 3 字节但按窄字符计，近似会高估 3~4 倍。
_WIDE_BMP_RE = re.compile(
    "[\u1100-\u11ff\u2e80-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff\ufe30-\ufe4f\uff00-\uff60\uffe0-\uffe6]"
)

#: 4 字节（U+10000 以上）里**不是**密集档的那些段，必须从「4 字节 = 密集」里扣回窄字符。
#:
#: 按首字节分类只能知道「这是个 4 字节字符」，而 `_is_dense_char` 只认 U+1F000–U+1FAFF
#: 与 U+20000–U+3FFFF。剩下三段在谓词里是普通窄字符：
#: - U+10000–U+1EFFF：线形文字 B、楔形文字等古文字；
#: - U+1FB00–U+1FFFF：Plane 14 的遗留计算符号与私用区（标签用字符也落在 B 段附近）；
#: - U+40000–U+10FFFF：Plane 4–16，几乎全是私用区（PUA-A/B）与未分配区。
#: 不扣的话，一段 PUA 或标签字符会被按每字 2 token 估算——方向虽仍偏高，但「偏高 2 倍」
#: 会让正常的私用区文本（图标字体回退、埋点用的标签字符）被误判成超限。
_NARROW_ASTRAL_RE = re.compile("[\U00010000-\U0001efff\U0001fb00-\U0001ffff\U00040000-\U0010ffff]")


def estimate_tokens(text: str) -> int:
    """粗估一段文本的 token 数；空串为 0。

    密集符号 2 token/字、宽字符 1 token/字、其余 4 字符/token 向上取整，整体略偏高
    （安全方向）。纯 ASCII 走 `isascii()` 快路径（微秒级）；含非 ASCII 时也不退化成
    逐字符 Python 循环，而是按 UTF-8 首字节在 C 层分类（见 `_LEAD_CLASS`）。
    """
    if not text:
        return 0

    # 纯 ASCII 全是窄字符，交给 C 层的 isascii() 一次判定，不必逐字符走 Python 循环。
    if text.isascii():
        return -(-len(text) // ASCII_CHARS_PER_TOKEN)

    # 孤立代理必须用 surrogatepass 编码（默认会抛 UnicodeEncodeError），否则一条 `"\ud800"`
    # 的客户端输入就能把预算预检变成内部错误。
    encoded = text.encode("utf-8", "surrogatepass")
    # 首字节分类后，同一类字符的个数就是对应标记字节的个数。续字节（0x80–0xBF）不在统计里，
    # ASCII 字节（<0x80）也不会与三个标记值相撞。
    classes = encoded.translate(_LEAD_CLASS)
    # 2 字节字符全属窄档，不必单独数：下面的 `narrow` 用「总字符数 - 宽 - 密集」求，
    # 少一次扫描也少一处可能与 `_is_wide_char` 分叉的口径。
    four_byte = classes.count(0xF0)

    # 宽字符直接按 `_is_wide_char` 的区间数，而不是「3 字节减去密集/代理」：
    # 后者会把天城文、泰文等 3 字节窄字符一起算成宽字符。
    dense_bmp = len(_DENSE_BMP_RE.findall(text))
    # 4 字节里也混着几段窄字符（古文字、Plane 14、Plane 4 以上的私用区）：首字节分类只知道
    # 字节长度，不知道 `_is_dense_char` 的区间，所以同样要扣出来再加回窄字符。
    narrow_astral = len(_NARROW_ASTRAL_RE.findall(text))
    wide = len(_WIDE_BMP_RE.findall(text))
    dense = dense_bmp + four_byte - narrow_astral
    # 窄字符 = ASCII + 2 字节字符 + 非密集的 4 字节字符；合并后再向上取整，与逐字符口径一致。
    narrow = len(text) - wide - dense

    return dense * DENSE_CHARS_TOKENS + wide + -(-narrow // ASCII_CHARS_PER_TOKEN)


def estimate_message_tokens(message: ChatMessage) -> int:
    """单条消息的 token 估算：正文 + `thinking` + 工具调用(id/name/入参) + 结构性开销。

    单独拆出来是为了让「压缩时逐条累计」与「整份历史估算」共用同一份口径：两处各写一份
    时，压缩链算出的切点会与预算判定差一截，表现为「压了还是超了」。

    `tool_call_id` 与 `tool_name` 必须计入：`convert_chat_history` 会把它们装进
    `ToolCallPart` 一起发给上游，两者都有各自的上限（200 / 128 字符），乘以「每条消息
    50 个调用」就是每条消息 1.6 万字符。只算 `args` 时，客户端只要把 id 与 name 填满，
    真实 prompt 就能比估算多出几十万 token 而预检完全不动——这正是本函数存在的理由。
    """
    total = MESSAGE_OVERHEAD_TOKENS
    total += estimate_tokens(message.content)
    total += estimate_tokens(message.thinking or "")
    # 附件（图片的固定估算 / 文本的字节上界）由服务层在预检前写入。漏掉它时，一条只带
    # 6 张图的消息会被算成只有结构性开销，上下文守卫对多模态历史完全失效。
    total += message.attachment_tokens
    total += sum(
        estimate_tokens(call.args) + estimate_tokens(call.tool_call_id) + estimate_tokens(call.tool_name)
        for call in message.tool_calls
    )
    return total


def estimate_messages_tokens(messages: list[ChatMessage]) -> int:
    """估算整份历史的 token 数（含逐条结构性开销）；`thinking` 与 `tool_calls` 都占窗口。

    工具调用的三个字段（`tool_call_id` / `tool_name` / `args`）必须计入：`convert_chat_history`
    会把它们变成真实的 `ToolCallPart` 发给模型。漏掉其中任一项时，客户端可控的字段就能让
    「远未超限」的估算与真实 prompt 差出几十万 token，最后撞在上游 400 上——而 400 的文案
    是「请更换模型」。

    同步函数：异步调用方走 `_estimate_messages_tokens_off_loop`，那里才按量决定要不要让出
    事件循环。
    """
    return sum(estimate_message_tokens(message) for message in messages)


def resolve_reserve_tokens(context_window: int, max_output_tokens: int | None) -> int:
    """本轮的预留 token：优先用上游声明的 `max_output_tokens`，否则用配置默认值。

    无论取哪个都再压一道 `context_window // 2`：部分网关把最大输出报成与窗口同量级（32k 窗口
    报 32k 输出），照扣会把可用历史压成 0，所有请求都判超限。
    """
    declared = (
        max_output_tokens
        if isinstance(max_output_tokens, int) and not isinstance(max_output_tokens, bool) and max_output_tokens > 0
        else None
    )
    reserve = declared if declared is not None else settings.context_reserve_tokens
    return max(min(reserve, context_window // 2), 0)


@dataclass(frozen=True)
class ContextBudget:
    """一次请求的预算快照（纯数据，不在属性里读 settings，否则同一对象两次读得到两个值）。

    `limit_tokens` 已含安全系数，直接与 `used_tokens` 比；`prompt_limit_tokens` 是真实 prompt
    口径（含系统提示词与工具 schema），前端画进度条只能拿它当分母。`basis` 说明 used 的来源。
    """

    model: str
    context_window: int
    max_output_tokens: int | None
    reserve_tokens: int
    overhead_tokens: int
    limit_tokens: int
    prompt_limit_tokens: int
    used_tokens: int
    basis: Literal["estimate", "anchor"] = "estimate"

    @property
    def over_limit(self) -> bool:
        return self.used_tokens > self.limit_tokens

    @property
    def remaining_tokens(self) -> int:
        """还能再装多少 token；已经超限时为负数。"""
        return self.limit_tokens - self.used_tokens


def build_budget(
    model: str,
    context_window: int,
    max_output_tokens: int | None,
    used_tokens: int,
    overhead_tokens: int,
    basis: Literal["estimate", "anchor"] = "estimate",
    *,
    used_tokens_include_overhead: bool,
) -> ContextBudget:
    """把各项凑成预算快照；「上限怎么算的」只有这一处。

    `used_tokens_include_overhead` 决定固定开销还要不要再扣一次：`True` 表示 used 已是整份
    真实 prompt（锚点值），再扣就是扣两次；两条路径的 used 都要对得上「下次真实 prompt 有多大」。
    """
    reserve_tokens = resolve_reserve_tokens(context_window, max_output_tokens)
    overhead_outside_used = 0 if used_tokens_include_overhead else overhead_tokens
    # 真实 prompt 的口径：固定开销已经在 used_tokens/上限里，只扣回答预留
    prompt_limit_tokens = max(int((context_window - reserve_tokens) * settings.context_safety_ratio), 0)
    available = context_window - reserve_tokens - overhead_outside_used
    limit_tokens = max(int(available * settings.context_safety_ratio), 0)
    return ContextBudget(
        model=model,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        reserve_tokens=reserve_tokens,
        overhead_tokens=overhead_tokens,
        limit_tokens=limit_tokens,
        prompt_limit_tokens=prompt_limit_tokens,
        used_tokens=used_tokens,
        basis=basis,
    )


def rebuild_budget_as_estimate(budget: ContextBudget, used_tokens: int) -> ContextBudget:
    """把一份预算换成「从零估算」口径，上限跟着换。

    压缩会改变消息下标，客户端的锚点随即失效，规模只能从零估算；而 anchor 口径的 used 已含
    固定开销、limit 没再扣一次，直接沿用会得到偏宽的上限，压缩可能「判成够了却还是超」。
    """
    return build_budget(
        model=budget.model,
        context_window=budget.context_window,
        max_output_tokens=budget.max_output_tokens,
        used_tokens=used_tokens,
        overhead_tokens=budget.overhead_tokens,
        basis="estimate",
        used_tokens_include_overhead=False,
    )


#: 锚点被拒的原因 → 已告警。客户端版本错位时每轮都带同一个坏锚点，逐轮告警会刷满日志
#: （与 `_WARNED_UNKNOWN_WINDOWS` 同一套路）；原因只有三种，容量固定。
_WARNED_ANCHOR_REASONS: dict[str, None] = {}


def reset_token_budget_warnings() -> None:
    """清空两处「只告警一次」的去重集合（测试用；也可用于「改了配置想再看一次告警」）。"""
    _WARNED_ANCHOR_REASONS.clear()
    _WARNED_UNKNOWN_WINDOWS.clear()


def _warn_anchor_once(reason: str, template: str, *args: object) -> None:
    """按原因去重地告警一次：坏锚点通常来自客户端版本错位，会随每一条消息重复出现。"""
    if reason in _WARNED_ANCHOR_REASONS:
        return
    _WARNED_ANCHOR_REASONS[reason] = None
    logger.warning(template, *args)


def usable_anchor(messages: list[ChatMessage], anchor: ContextAnchor | None) -> ContextAnchor | None:
    """判断这个锚点能不能用；不能用返回 None，退回从零估算。

    三个条件缺一不可：下标指向范围内的 assistant 消息、`context_tokens` 为正、且大过它声称覆盖
    的消息结构性开销——否则填个小值就能跳过判定。只按条数设下限，更精细的偏小值由调用方核对。
    """
    if anchor is None:
        return None
    if not 0 <= anchor.message_index < len(messages):
        # 同一原因只记一次：坏锚点通常来自客户端版本错位，会随每一条消息重复出现
        _warn_anchor_once(
            "index",
            "上下文锚点下标越界，退回估算 (index=%d, messages=%d)",
            anchor.message_index,
            len(messages),
        )
        return None
    if messages[anchor.message_index].role != "assistant":
        _warn_anchor_once(
            "role",
            "上下文锚点指向的不是 assistant 消息，退回估算 (index=%d)",
            anchor.message_index,
        )
        return None
    floor_tokens = MESSAGE_OVERHEAD_TOKENS * (anchor.message_index + 1)
    if anchor.context_tokens <= floor_tokens:
        _warn_anchor_once(
            "floor",
            "上下文锚点低于其覆盖消息的结构性开销，退回估算 (index=%d, context_tokens=%d, 下限=%d)",
            anchor.message_index,
            anchor.context_tokens,
            floor_tokens,
        )
        return None
    return anchor


def _history_chars(messages: Sequence[ChatMessage]) -> int:
    """待估算历史里 `content + thinking + tool_calls[](id/name/args)` 的字符总数。

    只求 `len`、不做逐字符判定，所以它自己在多大输入下都是微秒级，可以拿它决定要不要挪线程。
    这里必须与 `estimate_message_tokens` 覆盖同一批字段：漏掉 `tool_calls[].args` 时，
    一份几兆字符的入参历史会被当成「很小」而留在事件循环上同步估算；同理，漏掉
    `tool_call_id`/`tool_name`（每条消息最多 1.6 万字符）也会让这条判断偏小。
    """
    return sum(
        len(message.content)
        + len(message.thinking or "")
        + sum(len(call.args) + len(call.tool_call_id) + len(call.tool_name) for call in message.tool_calls)
        for message in messages
    )


async def _estimate_messages_tokens_off_loop(messages: list[ChatMessage]) -> int:
    """按字符量决定同步估算还是放进线程；两条路径的返回值必须逐位相同。

    阈值按「这次真正要估算的那段」算：锚点路径传入的是 `messages[index:]` 切片，不是整份历史。
    """
    if _history_chars(messages) > THREAD_ESTIMATE_CHARS_THRESHOLD:
        return await asyncio.to_thread(estimate_messages_tokens, messages)
    return estimate_messages_tokens(messages)


async def resolve_context_budget(
    model_name: str,
    messages: list[ChatMessage],
    anchor: ContextAnchor | None = None,
    *,
    model_limits: tuple[int | None, int | None] | None = None,
) -> ContextBudget | None:
    """解析本轮的上下文预算；返回 `None` 表示无法判定，一律放行（守卫关闭/窗口未知/未收录）。

    `model_limits` 传调用方已解析的值，避免同一请求扫两遍库、且两次读之间改配置会让预算与实际
    模型对不上（`None` 表示自己查）。锚点路径从 `message_index` 起算，口径由 `build_budget` 对齐。
    """
    if settings.context_guard_mode == "off":
        return None

    if model_limits is None:
        context_window, max_output_tokens = await get_model_limits(model_name)
    else:
        context_window, max_output_tokens = model_limits
    if context_window is None or context_window <= 0:
        _warn_unknown_window_once(model_name)
        return None

    # 系统提示词 + 工具 schema 每轮都要发，也要占窗口；它算不算在 `used_tokens` 里由
    # 下面两条路径决定，不在这里一刀切地扣（见 build_budget）。
    overhead_tokens = estimate_tokens(render_system_prompt()) + TOOL_SCHEMA_OVERHEAD_TOKENS

    anchor = usable_anchor(messages, anchor)
    if anchor is not None:
        # 锚点来自客户端，不能无条件相信：声称覆盖 N 条消息却报一个远小于前缀真实规模的
        # token 数，就是拿它绕过上下文预检（I-08）。用前缀估算核对，低于宽限下界就钳到下限；
        # 下界的取值理由见 `ANCHOR_TRUST_FLOOR_RATIO`。
        #
        # 钳制而不是丢弃：估算按「宽字符 1 token/字」取上界，而日文假名实测约 0.5 token/字，
        # 于是真实占 68% 窗口的会话会被估成超限——这时扔掉客户端那份**真实**锚点、退回偏高的
        # 全量估算，等于用一个已知偏差更大的数字替掉唯一可信的数字。反过来也不能原样采信：
        # 极小值能跳过预检。取两者较大者，两头都保住。
        prefix_estimate = await _estimate_messages_tokens_off_loop(messages[: anchor.message_index + 1])
        floor = int(prefix_estimate * ANCHOR_TRUST_FLOOR_RATIO) + MESSAGE_OVERHEAD_TOKENS * (anchor.message_index + 1)
        if anchor.context_tokens < floor:
            # 前缀估算本身已经超过预算上限时，50% 宽限不能把它救回来。典型是压缩轮之后：
            # 客户端回放的是未压缩的完整历史（估算 20 万），锚点却只有压缩后的 prompt 数
            # （1.7 万）；钳到 50% 下限（约 10 万）恰好落进 10.78 万上限，旧逻辑于是判「没超」。
            # 折半宽限只服务「估算偏高、锚点真实」的场景，不能把已超限的历史洗成合身：
            # 这时丢弃锚点，让下面的全量估算照实判超限（随后交给压缩或拒绝）。
            blind_prefix = build_budget(
                model=model_name,
                context_window=context_window,
                max_output_tokens=max_output_tokens,
                used_tokens=prefix_estimate,
                overhead_tokens=overhead_tokens,
                basis="estimate",
                used_tokens_include_overhead=False,
            )
            if blind_prefix.over_limit:
                _warn_anchor_once(
                    "over_limit_prefix",
                    "上下文锚点前缀估算已超过预算上限，已丢弃锚点退回全量估算 "
                    "(index=%d, context_tokens=%d, 前缀估算=%d, 上限=%d)",
                    anchor.message_index,
                    anchor.context_tokens,
                    prefix_estimate,
                    blind_prefix.limit_tokens,
                )
                anchor = None
            else:
                _warn_anchor_once(
                    "understated",
                    "上下文锚点低于宽限下界，已钳到下限 (index=%d, context_tokens=%d, 前缀估算=%d, 下限=%d)",
                    anchor.message_index,
                    anchor.context_tokens,
                    prefix_estimate,
                    floor,
                )
                # 用 `model_copy` 而不是原地赋值：`anchor` 是请求对象上的那一份，改它会把这个
                # 内部修正泄漏给调用方（同一请求后续再读到的就不再是客户端报的值）。
                anchor = anchor.model_copy(update={"context_tokens": floor})

    if anchor is not None:
        # 从锚点那条（assistant）起算：锚点值是产生它的那次请求的 prompt，不含它自己。
        used_tokens = anchor.context_tokens + await _estimate_messages_tokens_off_loop(messages[anchor.message_index :])
        used_tokens_include_overhead = True
        basis: Literal["estimate", "anchor"] = "anchor"
    else:
        used_tokens = await _estimate_messages_tokens_off_loop(messages)
        used_tokens_include_overhead = False
        basis = "estimate"

    return build_budget(
        model=model_name,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        used_tokens=used_tokens,
        overhead_tokens=overhead_tokens,
        basis=basis,
        used_tokens_include_overhead=used_tokens_include_overhead,
    )


#: 已告警过的「网关没报窗口」的模型 id，按 id 去重（每个请求都触发，不去重会刷满日志）。
#: 必须有界：网关列表不可用时任意 `model_name` 都会被放行，故用固定容量 dict 当 LRU。
_WARNED_UNKNOWN_WINDOWS_MAX = 256
_WARNED_UNKNOWN_WINDOWS: dict[str, None] = {}


def _warn_unknown_window_once(model_name: str) -> None:
    if model_name in _WARNED_UNKNOWN_WINDOWS:
        return
    if len(_WARNED_UNKNOWN_WINDOWS) >= _WARNED_UNKNOWN_WINDOWS_MAX:
        # dict 保插入顺序：弹出的就是最早那条
        _WARNED_UNKNOWN_WINDOWS.pop(next(iter(_WARNED_UNKNOWN_WINDOWS)))
    _WARNED_UNKNOWN_WINDOWS[model_name] = None
    logger.warning(
        "网关未提供模型 %s 的 context_window，跳过上下文预算判定（本轮及后续都不拦）",
        model_name,
    )


def overflow_message(budget: ContextBudget) -> str:
    """整份历史超限时给用户的文案。

    必须带用量/上限/模型窗口三个数字与两个动作：没有数字用户不知道删多少，没有动作这轮就是
    死路——消息已落库，下一轮只会更超。
    """
    return (
        f"本会话上下文约 {budget.used_tokens:,} tokens，超出模型 {budget.model} 的可用上限 "
        # 不能写「该模型窗口」：主模型配了窗口更小的备用模型时，判定用的是两者较小值，
        # 那样写会把备用模型的窗口报成用户所选模型的窗口，给出的建议（换个窗口更大的模型）
        # 也就无从执行——他已经选的就是大的那个。
        f"{budget.limit_tokens:,}（判定窗口 {budget.context_window:,}，取主模型与备用模型中较小者）。"
        "请新建会话后继续提问，或改用上下文窗口更大的模型。"
    )


__all__ = [
    "ANCHOR_TRUST_FLOOR_RATIO",
    "ContextBudget",
    "DENSE_CHARS_TOKENS",
    "MESSAGE_OVERHEAD_TOKENS",
    "rebuild_budget_as_estimate",
    "THREAD_ESTIMATE_CHARS_THRESHOLD",
    "TOOL_SCHEMA_OVERHEAD_TOKENS",
    "build_budget",
    "estimate_messages_tokens",
    "estimate_tokens",
    "overflow_message",
    "resolve_context_budget",
    "resolve_reserve_tokens",
    "usable_anchor",
]
