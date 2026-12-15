"""上下文窗口预算的估算口径与判定契约。

这个模块的价值全在「估算偏高是安全方向、拿不到数据就放行」两条约定上，因此用例分成
四组：估算口径（含中文与全角的宽字符判定）、预留与安全系数怎么扣、三种必须**放行**
的未知情形、以及长输入要不要挪出事件循环。数字本身不是契约（换分词器就该变），
量级与方向才是。
"""

import random
from dataclasses import FrozenInstanceError

import pydantic
import pytest

from app.config import settings
from app.schemas.chat import (
    MAX_HISTORY_CHARS,
    MAX_MESSAGE_CHARS,
    MAX_REPLAYED_TOOL_CALLS,
    MAX_TOOL_ARGS_CHARS,
    MAX_TOOL_CALL_ID_CHARS,
    ChatMessage,
    ChatRequest,
)
from app.services import token_budget
from app.services.token_budget import (
    ANCHOR_TRUST_FLOOR_RATIO,
    ASCII_CHARS_PER_TOKEN,
    DENSE_CHARS_TOKENS,
    MESSAGE_OVERHEAD_TOKENS,
    THREAD_ESTIMATE_CHARS_THRESHOLD,
    TOOL_SCHEMA_OVERHEAD_TOKENS,
    ContextBudget,
    build_budget,
    estimate_messages_tokens,
    estimate_tokens,
    overflow_message,
    resolve_context_budget,
    resolve_reserve_tokens,
    usable_anchor,
)


@pytest.fixture(autouse=True)
def _isolate_module_state(monkeypatch):
    """隔离模块级告警去重集合与预算相关配置。

    `_WARNED_UNKNOWN_WINDOWS` 是全局的（按模型 id 去重），不隔离就会「单跑通过、
    全量失败」；配置项用默认值恢复，避免某个用例改了安全系数影响后面的用例。
    """
    token_budget._WARNED_UNKNOWN_WINDOWS.clear()
    monkeypatch.setattr(settings, "context_guard_mode", "reject")
    monkeypatch.setattr(settings, "context_reserve_tokens", 8192)
    monkeypatch.setattr(settings, "context_safety_ratio", 0.9)
    yield
    token_budget._WARNED_UNKNOWN_WINDOWS.clear()


def msg(role="user", content="", thinking=None):
    return ChatMessage(role=role, content=content, thinking=thinking)


def msg_with_tool_calls(chars, count=1, role="assistant", content=""):
    """造一条带 `count` 个各 `chars` 字符入参的工具调用消息（只有 assistant 能带）。"""
    return ChatMessage(
        role=role,
        content=content,
        tool_calls=[
            {"tool_call_id": f"call_{index}", "tool_name": "write_file", "args": "a" * chars} for index in range(count)
        ],
    )


#: `ReplayedToolCall.tool_name` 的字段上限（schema 里是字面量 128，没有导出常量）。
TOOL_NAME_CHARS = 128


def id_and_name_flooded_history(assistant_count):
    """造「`tool_call_id` 与 `tool_name` 全部填满」的历史，正文几乎为空。

    形状刻意取「每条 assistant 带 50 个调用」这个上限：id 200 + name 128 就是每条消息
    1.6 万字符，而 `convert_chat_history` 会把这两个字段一起发给上游。首尾都是 user
    （末条必须是 user，否则 `ChatRequest` 会先被消息顺序校验拦住，测不到总预算）。
    """
    calls = [
        {
            "tool_call_id": f"{index:04d}".ljust(MAX_TOOL_CALL_ID_CHARS, "i"),
            "tool_name": f"tool_{index}".ljust(TOOL_NAME_CHARS, "n"),
        }
        for index in range(MAX_REPLAYED_TOOL_CALLS)
    ]
    messages = []
    for _ in range(assistant_count):
        messages.append(ChatMessage(role="user", content="q"))
        messages.append(ChatMessage(role="assistant", content="", tool_calls=calls))
    messages.append(ChatMessage(role="user", content="再问"))
    return messages


@pytest.fixture(autouse=True)
def _reset_once_warnings():
    """「只告警一次」的去重集合是模块级状态，用例之间必须隔离。"""
    token_budget.reset_token_budget_warnings()
    yield
    token_budget.reset_token_budget_warnings()


def patch_limits(monkeypatch, context_window, max_output_tokens=None):
    """把 `get_model_limits` 换成固定返回值。

    用 `setattr` 打在 `token_budget` 上而不是 `model_service` 上：本模块按名字导入，
    改源模块对已绑定的名字无效——这正是「测试通过但线上没生效」的经典形态。
    """

    async def fake_limits(_model_id):
        return context_window, max_output_tokens

    monkeypatch.setattr(token_budget, "get_model_limits", fake_limits)


# ---------------------------------------------------------------------
# 估算口径
# ---------------------------------------------------------------------
def test_empty_text_costs_nothing():
    assert estimate_tokens("") == 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("abcd", 1),  # 正好一个 token 宽度的英文
        ("abcde", 2),  # 向上取整，宁可多算
        ("a" * 40, 10),
        ("你好", 2),  # 汉字按 1 token/字
        ("你好，世界！", 6),  # 全角标点同样按宽字符算
        ("こんにちは", 5),  # 假名
        ("안녕하세요", 5),  # 谚文音节
        ("Привет", 2),  # 非 ASCII 但非宽字符：仍按 4 字符/token，不能翻四倍
        ("hi你好", 3),  # 1 + 2
    ],
)
def test_estimate_tokens_is_language_aware(text, expected):
    assert estimate_tokens(text) == expected


def _reference_estimate_tokens(text: str) -> int:
    """逐字符参考实现：密集符号 / 宽字符 / 窄字符三档分别累计，不走被测函数的循环与 ASCII 快路径。

    分档谓词用生产实现（`_is_dense_char` / `_is_wide_char`，它们本身由
    `test_estimate_tokens_is_language_aware` 与符号用例逐类锁定），这里独立复算的是
    「三档分别累计」「窄字符按 4 向上取整」以及两档之间的判定顺序。
    """
    dense = sum(1 for char in text if token_budget._is_dense_char(char))
    wide = sum(1 for char in text if not token_budget._is_dense_char(char) and token_budget._is_wide_char(char))
    narrow = len(text) - dense - wide
    return dense * DENSE_CHARS_TOKENS + wide + -(-narrow // ASCII_CHARS_PER_TOKEN)


# 快路径要**锁机制**而不是锁耗时：墙钟阈值在覆盖率工具、共享 CI runner 上会偶发
# 变红，而且只能发现数量级退化。这里直接断言「一次逐字符判定都没发生」——删掉
# `isascii()` 分支时立刻失败，且与机器快慢无关。
def test_max_size_ascii_history_is_estimated_without_a_per_char_loop(monkeypatch):
    calls: list[str] = []
    original = token_budget._is_wide_char

    def counting(char: str) -> bool:
        calls.append(char)
        return original(char)

    monkeypatch.setattr(token_budget, "_is_wide_char", counting)

    text = "a" * MAX_HISTORY_CHARS
    tokens = estimate_tokens(text)
    # 先取计数再算参考值：`_reference_estimate_tokens` 自己也走 `_is_wide_char`
    # （它刻意逐字符复算），放在断言之后会把计数污染掉。
    per_char_calls = list(calls)

    assert tokens == MAX_HISTORY_CHARS // ASCII_CHARS_PER_TOKEN
    assert tokens == _reference_estimate_tokens(text)
    assert per_char_calls == [], "纯 ASCII 必须走 isascii() 快路径，不能退化成逐字符判定"


@pytest.mark.parametrize(
    "text",
    [
        ("中文分词与全角标点，测。" * 40_000)[:MAX_HISTORY_CHARS],
        ("hello world 这是一段中文 test " * 20_000)[:MAX_HISTORY_CHARS],
    ],
    ids=["chinese", "mixed"],
)
def test_max_size_non_ascii_history_matches_the_reference_count(text):
    """非 ASCII 路径可以慢，但不能算错：宽窄混排的结果必须与逐字符口径逐字一致。"""
    assert estimate_tokens(text) == _reference_estimate_tokens(text)


def test_wide_and_narrow_runs_are_summed_separately():
    """宽窄分开累计：合并成「总长度 / 4」会把中文段低估成四分之一。"""
    text = "中文" * 100_000 + "x" * 200_001

    assert estimate_tokens(text) == 200_000 + -(-200_001 // ASCII_CHARS_PER_TOKEN)
    assert estimate_tokens(text) != -(-len(text) // ASCII_CHARS_PER_TOKEN)


@pytest.mark.parametrize(
    "text",
    [
        "😀" * 20,  # 基本 emoji：实测 cl100k 2.0 token/字
        "😀🎉🔥👍🏽" * 10,  # 带肤色修饰符：实测 2.8 token/字
        "⬛⭐" * 10,  # 杂项符号与箭头区：实测 2.67 token/字
        "❤️" * 10,  # 基础字符 + VS16 变体选择符
        "𠀀𠀁𠀂" * 10,  # 汉字扩展 B：实测 3.0 token/字
    ],
    ids=["emoji", "emoji-with-modifier", "symbols", "variation-selector", "cjk-ext-b"],
)
def test_symbols_and_extended_cjk_are_not_counted_as_narrow_chars(text):
    """emoji 与扩展 B 汉字必须按每字符 2 token 计，不能落到「4 字符/token」那一档。

    旧口径把它们当窄字符：实测 cl100k 下 emoji 2.0~2.8 token/字、扩展 B 3.0 token/字，
    按 1/4 算等于低估 8~11 倍——「塞一堆 emoji」就能让真实 prompt 撑到估算的十倍以上，
    而预检完全不动，守卫形同虚设。
    """
    assert estimate_tokens(text) >= len(text) * DENSE_CHARS_TOKENS
    # 逐字符参考实现必须给出同一个数（锁住三档累计，而不是只锁下界）
    assert estimate_tokens(text) == _reference_estimate_tokens(text)


def test_symbol_tier_costs_exactly_two_tokens_per_char():
    """这一档的取值是常量而不是「顺手抬高」：单个 emoji 实测正好 2 token。"""
    assert DENSE_CHARS_TOKENS == 2
    assert estimate_tokens("😀" * 10) == 20
    assert estimate_tokens("𠀀𠀁𠀂") == 6


def test_plain_ascii_is_unaffected_by_the_symbol_tier():
    """新增的一档只认符号区：普通 ASCII 仍是 4 字符/token，非符号的非 ASCII 仍按窄字符算。"""
    assert estimate_tokens("a" * 40) == 10
    assert estimate_tokens("hello world!") == 3
    # 西里尔字母既不是宽字符也不是密集符号：加一档不能把它们一起抬上去
    assert estimate_tokens("Привет") == 2


@pytest.mark.parametrize(
    ("low", "high"),
    [(0x10000, 0x1EFFF), (0x1FB00, 0x1FFFF), (0x40000, 0x10FFFF)],
    ids=["ancient-scripts", "plane-14", "plane-4-16"],
)
def test_non_dense_astral_ranges_are_counted_as_narrow(low, high):
    """4 字节字符不等于密集字符：`_is_dense_char` 只认 U+1F000–U+1FAFF 与 U+20000–U+3FFFF。

    按 UTF-8 首字节分类只能知道「这是 4 字节」，于是 `U+1FB00–U+1FFFF`（Plane 14 私用区、
    遗留计算符号）与 `U+40000–U+10FFFF`（Plane 4 以上私用区、标签字符）会被误当成密集档，
    按每字 2 token 算——比真实高出一倍。这几段必须在密集数里扣掉、加回窄字符。
    """
    text = "".join(chr(code) for code in range(low, min(low + 20, high + 1)))

    assert estimate_tokens(text) == -(-len(text) // ASCII_CHARS_PER_TOKEN)
    assert estimate_tokens(text) == _reference_estimate_tokens(text)


def test_cyrillic_is_not_treated_as_wide():
    """Ambiguous 宽度的文字不能被算成宽字符。

    用 `east_asian_width` 判定会命中此例：西里尔字母是 Ambiguous，一段俄文用量会
    被算成四倍，进而把一堆正常请求误判成超限。
    """
    russian = "Привет мир, как дела сегодня"
    assert estimate_tokens(russian) == -(-len(russian) // 4)


def test_estimate_messages_counts_thinking_and_per_message_overhead():
    messages = [msg("user", "abcd"), msg("assistant", "abcd", thinking="你好")]

    # 两条消息的结构性开销 + 1 + 1 + 2
    assert estimate_messages_tokens(messages) == 2 * MESSAGE_OVERHEAD_TOKENS + 4
    assert estimate_messages_tokens([]) == 0


def test_estimate_messages_counts_replayed_tool_call_args():
    """工具入参会变成真实的 `ToolCallPart` 发给模型，不估算等于给客户端留一条绕路。"""
    messages = [msg("user", "abcd"), msg_with_tool_calls(4_000)]

    # 两条消息的结构性开销 + 1（正文）+ 1000（4000 字符入参 / 4）
    # + id/name：convert_chat_history 会把它们一起发给上游，所以也必须计入。
    call = messages[1].tool_calls[0]
    id_name_tokens = estimate_tokens(call.tool_call_id) + estimate_tokens(call.tool_name)
    assert id_name_tokens == 5  # "call_0" = 2、"write_file" = 3
    assert estimate_messages_tokens(messages) == 2 * MESSAGE_OVERHEAD_TOKENS + 1 + 1_000 + id_name_tokens


async def test_history_of_only_huge_tool_args_is_judged_over_limit(monkeypatch):
    """正文只有几个字符、超限全部来自 `tool_calls[].args` 的历史也必须被拦下。

    单条入参 64k、每条消息最多 50 个：漏算这一项时，估算说「远未超限」，真实 prompt
    却多出几十万 token，直接撞上游 400，而 400 的文案是「请更换模型」——用户被引向
    完全错误的方向。
    """
    patch_limits(monkeypatch, context_window=32_000, max_output_tokens=0)
    monkeypatch.setattr(settings, "context_reserve_tokens", 1_000)
    messages = [
        msg("user", "q"),
        msg_with_tool_calls(MAX_TOOL_ARGS_CHARS, count=MAX_REPLAYED_TOOL_CALLS),
        msg("user", "再问"),
    ]

    budget = await resolve_context_budget("m", messages)

    assert budget is not None
    # 前提：正文侧加起来只有几个字符，判定完全靠 args
    assert sum(len(message.content) for message in messages) < 10
    assert budget.over_limit


def test_estimate_messages_counts_replayed_tool_call_id_and_name():
    """`tool_call_id` 与 `tool_name` 同样会变成 `ToolCallPart` 发给上游，漏算等于放行一条绕路。

    单看 `args` 时这条消息几乎不花钱；真实 prompt 里却多出 200 + 128 个字符。
    """
    message = ChatMessage(
        role="assistant",
        content="",
        tool_calls=[{"tool_call_id": "i" * MAX_TOOL_CALL_ID_CHARS, "tool_name": "n" * TOOL_NAME_CHARS}],
    )

    assert estimate_messages_tokens([message]) == (
        MESSAGE_OVERHEAD_TOKENS
        + estimate_tokens("i" * MAX_TOOL_CALL_ID_CHARS)
        + estimate_tokens("n" * TOOL_NAME_CHARS)
        + estimate_tokens("{}")
    )


async def test_history_of_huge_tool_call_ids_is_judged_over_limit(monkeypatch):
    """正文与 args 都接近零、超限全部来自 id/name 的历史也必须被拦下。

    这是「只算 content/thinking/args」留下的最后一个缺口：每条消息 50 个调用、每个
    id 200 + name 128 字符，几十条消息就能让真实 prompt 多出十几万 token，而估算说
    「还早得很」——预检因此完全不起作用。
    """
    patch_limits(monkeypatch, context_window=32_000, max_output_tokens=0)
    monkeypatch.setattr(settings, "context_reserve_tokens", 1_000)
    messages = id_and_name_flooded_history(25)

    budget = await resolve_context_budget("m", messages)

    assert budget is not None
    # 前提：正文侧只有 25 条 "q" 加末条 "再问"（27 字符），判定完全靠 id/name
    assert sum(len(message.content) for message in messages) < 50
    args_chars = sum(len(call.args) for message in messages for call in message.tool_calls)
    id_name_chars = sum(
        len(call.tool_call_id) + len(call.tool_name) for message in messages for call in message.tool_calls
    )
    # args 是默认的 "{}"（每条 50 个 × 2 字符），相对 id/name 的八十万字符可忽略
    assert args_chars < id_name_chars / 100
    assert budget.over_limit


def test_total_history_budget_counts_tool_call_id_and_name():
    """`ChatRequest` 的总预算同样要计入 id/name，否则上下文预检可以被绕过。

    用 49 条 assistant（每条 50 个调用、id 200 + name 128 字符）构造：真实 prompt 会多出
    约 80 万字符（≈19 万 token），而 content/thinking/args 加起来不到 200 字符。
    """
    messages = id_and_name_flooded_history(49)
    id_name_chars = sum(
        len(call.tool_call_id) + len(call.tool_name) for message in messages for call in message.tool_calls
    )
    other_chars = sum(len(message.content) + len(message.thinking or "") for message in messages) + sum(
        len(call.args) for message in messages for call in message.tool_calls
    )

    # 前提：旧口径（只算 content/thinking/args）判不出超限，超限完全由 id/name 造成
    assert other_chars < id_name_chars / 100
    assert id_name_chars > MAX_HISTORY_CHARS
    with pytest.raises(pydantic.ValidationError, match="超出上限"):
        ChatRequest(messages=messages)


# ---------------------------------------------------------------------
# 预留与上限
# ---------------------------------------------------------------------
def test_declared_max_output_tokens_wins_over_the_configured_default(monkeypatch):
    monkeypatch.setattr(settings, "context_reserve_tokens", 4096)
    assert resolve_reserve_tokens(100_000, 32_000) == 32_000


@pytest.mark.parametrize("declared", [None, 0, -1, True, "32000"])
def test_unusable_max_output_tokens_falls_back_to_the_configured_reserve(monkeypatch, declared):
    """上游声明的字段不可用（缺失、非正、布尔、字符串）时用配置值。

    不接受字符串是有意的：`"32000"` 与 `32000` 在这里都不是「上游没说」，
    但把它 `int()` 出来等于替上游伪造一个数字，与 `_parse_int_field` 的取舍一致。
    """
    monkeypatch.setattr(settings, "context_reserve_tokens", 4096)
    assert resolve_reserve_tokens(100_000, declared) == 4096


def test_reserve_never_eats_more_than_half_the_window():
    """网关把最大输出报成与窗口同量级时，扣完不能把可用历史压成 0。"""
    assert resolve_reserve_tokens(32_000, 32_000) == 16_000
    assert resolve_reserve_tokens(1000, 999_999) == 500


def test_limit_applies_the_safety_ratio():
    budget = build_budget(
        model="m",
        context_window=100_000,
        max_output_tokens=20_000,
        used_tokens=0,
        overhead_tokens=1_000,
        used_tokens_include_overhead=False,
    )

    assert budget.reserve_tokens == 20_000
    assert budget.limit_tokens == int((100_000 - 20_000 - 1_000) * 0.9)
    # 真实 prompt 口径的上限：不再扣固定开销（真实 prompt 里本来就含它）
    assert budget.prompt_limit_tokens == int((100_000 - 20_000) * 0.9)

    at_limit = build_budget(
        model="m",
        context_window=100_000,
        max_output_tokens=20_000,
        used_tokens=budget.limit_tokens,
        overhead_tokens=1_000,
        used_tokens_include_overhead=False,
    )
    # 恰好等于上限不拒绝：判据是「超过」而不是「达到」
    assert not at_limit.over_limit and at_limit.remaining_tokens == 0


def test_overhead_is_only_deducted_when_used_excludes_it():
    """`used_tokens` 已含固定开销时不能再从上限里扣一次，否则同一笔开销被扣两次。"""
    excluded = build_budget("m", 100_000, 8_000, 10_000, 1_000, used_tokens_include_overhead=False)
    included = build_budget("m", 100_000, 8_000, 10_000, 1_000, used_tokens_include_overhead=True)

    assert included.limit_tokens == int((100_000 - 8_000) * 0.9)
    assert excluded.limit_tokens == int((100_000 - 8_000 - 1_000) * 0.9)
    # 两种口径的「真实 prompt 上限」相同：固定开销已经包含在真实 prompt 里
    assert included.prompt_limit_tokens == excluded.prompt_limit_tokens == int((100_000 - 8_000) * 0.9)


def test_prompt_limit_does_not_shrink_with_estimate_overhead():
    """用量事件里的上限是给下一轮用的：下一轮走锚点口径，不再扣固定开销。

    前端拿它当分母画「上下文占用」；如果这里错误地扣了 overhead，进度条会比后端
    实际判定更乐观/悲观（两种都不对，必须是同一个数）。
    """
    estimate = build_budget("m", 32_000, 8_000, 0, 5_000, used_tokens_include_overhead=False)

    assert estimate.limit_tokens == int((32_000 - 8_000 - 5_000) * 0.9)
    assert estimate.prompt_limit_tokens == int((32_000 - 8_000) * 0.9)


def test_safety_ratio_is_configurable(monkeypatch):
    monkeypatch.setattr(settings, "context_safety_ratio", 0.5)
    monkeypatch.setattr(settings, "context_reserve_tokens", 0)
    budget = build_budget("m", 100_000, 0, 0, 0, used_tokens_include_overhead=False)

    assert budget.limit_tokens == 50_000


def test_limit_never_goes_negative():
    """窗口比「预留 + 固定开销」还小：上限取 0 而不是负数。

    负数会让 `remaining_tokens` 的语义反转（超限判定依旧成立，但所有基于
    「还剩多少」的裁剪规划都会算错）。
    """
    budget = build_budget("m", 1_000, 0, 0, overhead_tokens=999_999, used_tokens_include_overhead=False)

    assert budget.limit_tokens == 0


def test_over_limit_and_remaining_tokens():
    over = build_budget("m", 100_000, 0, used_tokens=100_000, overhead_tokens=0, used_tokens_include_overhead=False)
    under = build_budget("m", 100_000, 0, used_tokens=10, overhead_tokens=0, used_tokens_include_overhead=False)

    assert over.over_limit and over.remaining_tokens < 0
    assert not under.over_limit and under.remaining_tokens > 0


def test_exactly_at_the_limit_is_allowed_but_one_token_over_is_not():
    """边界锁死：判据是「超过」而不是「达到」。

    `used == limit` 一旦被判成超限，每个贴着上限的请求都会被弹回，前端还会跟着锁住
    输入框；而 `>` 被写成 `>=` 的回归只会正好在这一格露头，所以两边都要断言。
    """
    params = {
        "model": "m",
        "context_window": 100_000,
        "max_output_tokens": 20_000,
        "overhead_tokens": 1_000,
        "used_tokens_include_overhead": False,
    }
    limit_tokens = build_budget(used_tokens=0, **params).limit_tokens
    assert limit_tokens > 0

    at_limit = build_budget(used_tokens=limit_tokens, **params)
    one_over = build_budget(used_tokens=limit_tokens + 1, **params)

    assert at_limit.over_limit is False
    assert one_over.over_limit is True


def test_budget_is_frozen_and_compares_by_value():
    """预算对象是纯数据：两个消费方（拒绝判定、裁剪规划）必须看到同一份数字。"""
    budget = build_budget("m", 100_000, 0, 0, 0, used_tokens_include_overhead=False)
    assert budget == build_budget("m", 100_000, 0, 0, 0, used_tokens_include_overhead=False)

    with pytest.raises(FrozenInstanceError):
        budget.limit_tokens = 1  # type: ignore[misc]


# ---------------------------------------------------------------------
# 解析预算：三种必须放行的情形
# ---------------------------------------------------------------------
async def test_guard_off_skips_the_check_entirely(monkeypatch):
    monkeypatch.setattr(settings, "context_guard_mode", "off")
    patch_limits(monkeypatch, context_window=None)

    assert await resolve_context_budget("m", [msg("user", "你好")]) is None


async def test_unknown_window_from_the_gateway_is_allowed_through(monkeypatch, caplog):
    """网关没报窗口就放行，并留一条（只留一条）WARNING。

    与 `get_known_model_ids` 的取舍一致：拿不到数据时不能拿编出来的窗口拦用户。
    """
    patch_limits(monkeypatch, context_window=None)

    with caplog.at_level("WARNING", logger="app.services.token_budget"):
        assert await resolve_context_budget("m", [msg("user", "你好")]) is None
        assert await resolve_context_budget("m", [msg("user", "你好")]) is None

    assert len(caplog.records) == 1
    assert "m" in caplog.records[0].getMessage()


@pytest.mark.parametrize("window", [0, -1])
async def test_non_positive_window_is_treated_as_unknown(monkeypatch, window):
    patch_limits(monkeypatch, context_window=window)
    assert await resolve_context_budget("m", [msg("user", "你好")]) is None


async def test_model_missing_from_the_gateway_list_is_allowed_through(monkeypatch):
    patch_limits(monkeypatch, context_window=None, max_output_tokens=None)
    assert await resolve_context_budget("不在列表里的模型", [msg("user", "你好")]) is None


async def test_resolved_budget_counts_system_prompt_and_tools(monkeypatch):
    patch_limits(monkeypatch, context_window=100_000, max_output_tokens=8_192)

    budget = await resolve_context_budget("m", [msg("user", "abcd")])

    assert budget is not None
    assert budget.model == "m"
    assert budget.context_window == 100_000
    # 固定开销 = 系统提示词 + 工具 schema 常量，必须被扣掉
    assert budget.overhead_tokens > TOOL_SCHEMA_OVERHEAD_TOKENS
    assert budget.used_tokens == MESSAGE_OVERHEAD_TOKENS + 1


async def test_resolved_budget_flags_an_over_limit_history(monkeypatch):
    patch_limits(monkeypatch, context_window=8_192, max_output_tokens=0)
    monkeypatch.setattr(settings, "context_reserve_tokens", 1_000)

    budget = await resolve_context_budget("m", [msg("user", "你" * 9_000)])

    assert budget is not None and budget.over_limit


# ---------------------------------------------------------------------
# 文案
# ---------------------------------------------------------------------
def test_overflow_message_carries_numbers_and_actions():
    budget = ContextBudget(
        model="group/auto-x",
        context_window=1_000_000,
        max_output_tokens=100_000,
        reserve_tokens=100_000,
        overhead_tokens=1_000,
        limit_tokens=810_000,
        prompt_limit_tokens=810_000,
        used_tokens=900_000,
    )

    message = overflow_message(budget)

    assert "900,000" in message and "810,000" in message and "1,000,000" in message
    assert "group/auto-x" in message
    # 两个动作缺一不可：只告诉用户「超了」等于让他自己猜怎么继续
    assert "新建会话" in message and "模型" in message


# ---------------------------------------------------------------------
# 锚点：沿用上一轮的真实用量，只估算新增消息
# ---------------------------------------------------------------------
def anchor(index, tokens):
    from app.schemas.chat import ContextAnchor

    return ContextAnchor(message_index=index, context_tokens=tokens)


def test_usable_anchor_needs_an_assistant_message(caplog):
    """用量是那一轮回答产生的：指向 user 消息说明客户端算错了位置。"""
    messages = [msg("user", "问"), msg("assistant", "答"), msg("user", "再问")]

    assert usable_anchor(messages, anchor(1, 5_000)) is not None
    with caplog.at_level("WARNING", logger="app.services.token_budget"):
        assert usable_anchor(messages, anchor(0, 5_000)) is None
    assert "不是 assistant" in caplog.text


@pytest.mark.parametrize("index", [2, 99])
def test_usable_anchor_rejects_out_of_range(index, caplog):
    """越界就退回估算，不能让一个坏下标打断整轮对话。"""
    messages = [msg("user", "问"), msg("assistant", "答")]

    with caplog.at_level("WARNING", logger="app.services.token_budget"):
        assert usable_anchor(messages, anchor(index, 5_000)) is None
    assert "越界" in caplog.text


def test_usable_anchor_rejects_a_negative_index_built_bypassing_the_schema(caplog):
    """负下标由 schema 拦（ge=0），但本函数是公开的，也要自己保一道。"""
    from app.schemas.chat import ContextAnchor

    negative = ContextAnchor.model_construct(message_index=-1, context_tokens=5_000)
    messages = [msg("user", "问"), msg("assistant", "答")]

    with caplog.at_level("WARNING", logger="app.services.token_budget"):
        assert usable_anchor(messages, negative) is None
    assert "越界" in caplog.text


def test_usable_anchor_passes_through_when_absent():
    assert usable_anchor([msg("user", "问")], None) is None


def test_usable_anchor_rejects_a_token_count_below_the_structural_overhead(caplog):
    """锚点会顶替整份历史的估算，所以荒谬的小值不能放行。

    `{message_index: 5, context_tokens: 1}` 声称覆盖 6 条消息却只占 1 token，
    连这 6 条消息的结构性开销都装不下。
    """
    messages = [msg("user", "问"), msg("assistant", "答")] * 3

    with caplog.at_level("WARNING", logger="app.services.token_budget"):
        assert usable_anchor(messages, anchor(5, 1)) is None
    assert "index=5" in caplog.text and "context_tokens=1" in caplog.text


def test_usable_anchor_rejects_a_token_count_exactly_at_the_floor(caplog):
    """边界取严格大于：恰好等于结构性开销的锚点连自己的消息都装不下。"""
    messages = [msg("user", "问"), msg("assistant", "答")]
    floor = MESSAGE_OVERHEAD_TOKENS * 2

    with caplog.at_level("WARNING", logger="app.services.token_budget"):
        assert usable_anchor(messages, anchor(1, floor)) is None
    assert f"context_tokens={floor}" in caplog.text


def test_usable_anchor_accepts_a_token_count_just_above_the_floor():
    """略大过下限的锚点照常生效：下限只用来拦荒谬值，不是重新估算前缀。"""
    messages = [msg("user", "问"), msg("assistant", "答")]

    assert usable_anchor(messages, anchor(1, MESSAGE_OVERHEAD_TOKENS * 2 + 1)) is not None


async def test_anchor_counts_the_anchor_reply_and_the_messages_after_it(monkeypatch):
    """锚点值是产生那条助手消息的**那次请求**的 prompt，不含它自己。

    估算若从 `message_index + 1` 起，锚点那轮回答既不在真实值里也没被估算，
    一条长回答就会让预算少算一整轮输出。
    """
    patch_limits(monkeypatch, context_window=100_000, max_output_tokens=8_000)
    messages = [msg("user", "很长的历史" * 100), msg("assistant", "很长的回答" * 100), msg("user", "新问题")]

    blind = await resolve_context_budget("m", messages)
    anchored = await resolve_context_budget("m", messages, anchor(1, 40_000))

    assert blind is not None and anchored is not None
    assert blind.basis == "estimate"
    assert anchored.basis == "anchor"
    # 锚点值 + 锚点那条回答 + 之后的消息
    assert anchored.used_tokens == 40_000 + estimate_messages_tokens(messages[1:])
    # 盲估把整份历史都估算了一遍
    assert blind.used_tokens == estimate_messages_tokens(messages)
    # 锚点值已含固定开销，上限不再扣；盲估只估算 messages，上限要扣
    assert anchored.limit_tokens == int((100_000 - 8_000) * 0.9)
    assert blind.limit_tokens == int((100_000 - 8_000 - blind.overhead_tokens) * 0.9)


async def test_a_longer_anchor_reply_costs_more_budget(monkeypatch):
    """把锚点那条回答加长，用量必须跟着变大——它真的占着窗口。"""
    patch_limits(monkeypatch, context_window=100_000, max_output_tokens=8_000)
    short = [msg("user", "问"), msg("assistant", "答"), msg("user", "新问题")]
    longer = [msg("user", "问"), msg("assistant", "答" * 1_000), msg("user", "新问题")]

    short_budget = await resolve_context_budget("m", short, anchor(1, 40_000))
    longer_budget = await resolve_context_budget("m", longer, anchor(1, 40_000))

    assert short_budget is not None and longer_budget is not None
    assert short_budget.basis == longer_budget.basis == "anchor"
    assert longer_budget.used_tokens - short_budget.used_tokens == estimate_tokens("答" * 1_000) - estimate_tokens("答")


async def test_unusable_anchor_falls_back_to_the_blind_estimate(monkeypatch):
    patch_limits(monkeypatch, context_window=100_000, max_output_tokens=8_000)
    messages = [msg("user", "问"), msg("assistant", "答"), msg("user", "再问")]

    budget = await resolve_context_budget("m", messages, anchor(0, 40_000))

    assert budget is not None
    assert budget.basis == "estimate"
    assert budget.used_tokens == estimate_messages_tokens(messages)


# ---------------------------------------------------------------------
# 「网关没报窗口」的告警去重表必须有界
#
# key 来自 `model_name`，而网关列表不可用时任意字符串都会被放行（最长 300 字符）。
# 用 set 的话单个账号能把它持续灌大且永不清空——这是未认证输入驱动进程内存增长的
# 一条路径。
# ---------------------------------------------------------------------
def test_unknown_window_warning_table_is_bounded(monkeypatch):
    from app.services import token_budget

    monkeypatch.setattr(token_budget, "_WARNED_UNKNOWN_WINDOWS", {})
    limit = token_budget._WARNED_UNKNOWN_WINDOWS_MAX
    assert limit > 0

    for index in range(limit * 3):
        token_budget._warn_unknown_window_once(f"user-supplied-model-{index}")

    assert len(token_budget._WARNED_UNKNOWN_WINDOWS) == limit


def test_unknown_window_warning_is_deduplicated(monkeypatch):
    from app.services import token_budget

    monkeypatch.setattr(token_budget, "_WARNED_UNKNOWN_WINDOWS", {})

    token_budget._warn_unknown_window_once("m")
    token_budget._warn_unknown_window_once("m")

    assert list(token_budget._WARNED_UNKNOWN_WINDOWS) == ["m"]


# ---------------------------------------------------------------------
# 长文本估算挪出事件循环
#
# `resolve_context_budget` 是每个 /api/chat 请求的必经路径，而逐字符估算在 40 万字符
# 下是 300~500ms 的同步阻塞——单进程服务里这会把所有在飞的 SSE 一起卡住。这里锁的是
# 「大输入走线程、小输入不走」这个分流本身，不是耗时（墙钟阈值在共享 runner 上会抖）。
# ---------------------------------------------------------------------


def spy_on_to_thread(monkeypatch):
    """把 `asyncio.to_thread` 换成记录调用并立即同步执行的替身。

    替换的是 `token_budget.asyncio.to_thread`（模块对象与被测代码共享同一个 asyncio，
    所以等同替换全局入口），这样才真的证明走的是那个调度点。替身在协程里直接执行
    `func`，测试因此不需要额外的线程同步，结果也与同步路径可比。
    """
    calls = []

    async def fake_to_thread(func, *args, **kwargs):
        calls.append((func, args))
        return func(*args, **kwargs)

    monkeypatch.setattr(token_budget.asyncio, "to_thread", fake_to_thread)
    return calls


def history_with_chars(total_chars, pattern="中"):
    """造一段合计 `total_chars` 字符的合法历史。

    单条 `content` 上限是 `MAX_MESSAGE_CHARS`，所以大输入必须摊到多条消息上——
    这也正是真实场景：长历史是很多轮拼起来的，不是一条巨消息。
    """
    messages = []
    remaining = total_chars
    while remaining > 0:
        chunk = min(remaining, MAX_MESSAGE_CHARS)
        repeats = chunk // len(pattern) + 1
        messages.append(msg("user", (pattern * repeats)[:chunk]))
        remaining -= chunk
    return messages


async def test_large_history_is_estimated_in_a_thread(monkeypatch):
    """超过阈值的非 ASCII 历史必须走线程，且结果与同步估算逐位相同。"""
    patch_limits(monkeypatch, context_window=1_000_000, max_output_tokens=8_000)
    calls = spy_on_to_thread(monkeypatch)
    messages = history_with_chars(THREAD_ESTIMATE_CHARS_THRESHOLD + 1)

    budget = await resolve_context_budget("m", messages)

    assert budget is not None
    assert len(calls) == 1
    assert calls[0][0] is estimate_messages_tokens
    assert budget.used_tokens == estimate_messages_tokens(messages)


async def test_the_real_thread_path_produces_the_same_budget(monkeypatch):
    """不替换 `to_thread` 的一次真实执行：线程里跑同一个函数不会改变结果。

    上面的替身证明「分流点在哪」，这条证明「真的交给线程池也能正常返回」——
    pydantic 消息对象跨线程只读访问，不需要额外的序列化。
    """
    patch_limits(monkeypatch, context_window=10_000_000, max_output_tokens=8_000)
    messages = history_with_chars(THREAD_ESTIMATE_CHARS_THRESHOLD + 1)

    budget = await resolve_context_budget("m", messages)

    assert budget is not None
    assert budget.used_tokens == estimate_messages_tokens(messages)


async def test_small_history_is_estimated_without_a_thread(monkeypatch):
    """常规小请求不值得付一次线程调度：它们走同步快路径。"""
    patch_limits(monkeypatch, context_window=100_000, max_output_tokens=8_000)
    calls = spy_on_to_thread(monkeypatch)
    messages = [msg("user", "你好"), msg("assistant", "答")]

    budget = await resolve_context_budget("m", messages)

    assert budget is not None
    assert calls == []
    assert budget.used_tokens == estimate_messages_tokens(messages)


async def test_the_threshold_is_exclusive(monkeypatch):
    """恰好等于阈值时不走线程：判据是「超过」，边界写反会让边界大小的请求都白付一次线程池。"""
    patch_limits(monkeypatch, context_window=1_000_000, max_output_tokens=8_000)
    calls = spy_on_to_thread(monkeypatch)

    await resolve_context_budget("m", history_with_chars(THREAD_ESTIMATE_CHARS_THRESHOLD))
    assert calls == []

    await resolve_context_budget("m", history_with_chars(THREAD_ESTIMATE_CHARS_THRESHOLD + 1))
    assert len(calls) == 1


async def test_thinking_counts_toward_the_thread_threshold(monkeypatch):
    """阈值必须按 content + thinking 一起量：`thinking` 同样要逐字符估算。

    只看 `content` 时，一条「短文 + 超长思考链」的历史会走同步路径，而它恰恰是
    最慢的那种输入。
    """
    patch_limits(monkeypatch, context_window=1_000_000, max_output_tokens=8_000)
    calls = spy_on_to_thread(monkeypatch)
    messages = [msg("assistant", "答", thinking="思考" * (THREAD_ESTIMATE_CHARS_THRESHOLD // 2 + 1))]

    budget = await resolve_context_budget("m", messages)

    assert budget is not None
    assert len(calls) == 1
    assert budget.used_tokens == estimate_messages_tokens(messages)


async def test_tool_args_count_toward_the_thread_threshold(monkeypatch):
    """阈值同样要算上 `tool_calls[].args`：正文一个字符的历史也可能带着十几万字符的入参。"""
    patch_limits(monkeypatch, context_window=10_000_000, max_output_tokens=8_000)
    calls = spy_on_to_thread(monkeypatch)
    messages = [msg("user", "q"), msg_with_tool_calls(MAX_TOOL_ARGS_CHARS, count=2)]

    budget = await resolve_context_budget("m", messages)

    assert budget is not None
    assert len(calls) == 1
    assert budget.used_tokens == estimate_messages_tokens(messages)


def long_assistant_turn():
    """一条字符数超过阈值的 assistant 消息（正文 + 思考链一起算）。

    单条 `content` 上限 32k、`thinking` 64k，合起来才够越过 50k 的阈值——真实的
    长回答也确实大多长这样：正文与思考链并存。
    """
    return msg(
        "assistant",
        "答" * MAX_MESSAGE_CHARS,
        thinking="思" * (THREAD_ESTIMATE_CHARS_THRESHOLD - MAX_MESSAGE_CHARS + 1),
    )


async def test_the_anchor_slice_is_estimated_in_a_thread_when_long(monkeypatch):
    """锚点路径会先核对前缀、再估算切片；两段都长时都走线程。"""
    patch_limits(monkeypatch, context_window=1_000_000, max_output_tokens=8_000)
    calls = spy_on_to_thread(monkeypatch)
    messages = [*history_with_chars(10), long_assistant_turn(), msg("user", "新问题")]
    anchor_index = len(messages) - 2
    prefix_tokens = estimate_messages_tokens(messages[: anchor_index + 1])
    credible = prefix_tokens + 40_000

    budget = await resolve_context_budget("m", messages, anchor(anchor_index, credible))

    assert budget is not None and budget.basis == "anchor"
    # 一次前缀核对 + 一次切片估算
    assert len(calls) == 2
    assert budget.used_tokens == credible + estimate_messages_tokens(messages[anchor_index:])


async def test_anchor_verification_offloads_when_the_prefix_is_long(monkeypatch):
    """前缀核对本身按前缀长度分流：前缀很长时即使切片很短也要走线程。"""
    patch_limits(monkeypatch, context_window=1_000_000, max_output_tokens=8_000)
    calls = spy_on_to_thread(monkeypatch)
    messages = [*history_with_chars(THREAD_ESTIMATE_CHARS_THRESHOLD * 2), msg("assistant", "答"), msg("user", "新问题")]
    anchor_index = len(messages) - 2
    prefix_tokens = estimate_messages_tokens(messages[: anchor_index + 1])

    await resolve_context_budget("m", messages, anchor(anchor_index, prefix_tokens + 40_000))

    assert len(calls) == 1  # 前缀核对走线程，短切片走同步


@pytest.mark.parametrize(
    "pattern",
    ["中", "hello 中文 mixed text ", "a"],
    ids=["chinese", "mixed", "ascii"],
)
async def test_off_loop_and_synchronous_estimates_agree(monkeypatch, pattern):
    """分流不能改变结果：同一份历史必须得出同一个预算，与调度方式无关。"""
    patch_limits(monkeypatch, context_window=1_000_000, max_output_tokens=8_000)
    spy_on_to_thread(monkeypatch)
    messages = history_with_chars(THREAD_ESTIMATE_CHARS_THRESHOLD + 1, pattern=pattern)

    budget = await resolve_context_budget("m", messages)

    assert budget is not None
    assert budget.used_tokens == estimate_messages_tokens(messages)


# ---------------------------------------------------------------------
# 已解析的快照优先：对话路径不该为预算再查一遍库
# ---------------------------------------------------------------------
async def test_pre_resolved_limits_skip_the_lookup(monkeypatch):
    """传了 `model_limits` 就不该再按名字查库：对话路径已经有一份快照。

    多查一次不只是慢：两次读之间管理员改了配置，会出现「预算按旧窗口算、实际调用走
    新窗口」。
    """

    async def boom(_model_id):
        raise AssertionError("不该再按名字查一次模型窗口")

    monkeypatch.setattr(token_budget, "get_model_limits", boom)

    budget = await resolve_context_budget(
        "m",
        [msg("user", "abcd")],
        model_limits=(100_000, 8_192),
    )

    assert budget is not None
    assert budget.context_window == 100_000
    assert budget.max_output_tokens == 8_192


async def test_pre_resolved_unknown_window_still_allows_through(monkeypatch):
    """快照里没有窗口时与「网关没报」同一条放行路径，不能因为传了参数就改判。"""
    patch_limits(monkeypatch, context_window=100_000)

    assert await resolve_context_budget("m", [msg("user", "你好")], model_limits=(None, None)) is None


async def test_gateway_path_without_snapshot_still_looks_limits_up(monkeypatch):
    """不传 `model_limits` 的调用方（直接调用）保持原行为。"""
    patch_limits(monkeypatch, context_window=64_000, max_output_tokens=4_096)

    budget = await resolve_context_budget("m", [msg("user", "abcd")])

    assert budget is not None
    assert budget.context_window == 64_000


# ---------------------------------------------------------------------
# 坏锚点只告警一次：客户端版本错位时会随每一条消息重复出现
# ---------------------------------------------------------------------
def test_bad_anchor_reason_is_warned_only_once(caplog):
    messages = [msg("user", "问"), msg("assistant", "答")]

    with caplog.at_level("WARNING", logger="app.services.token_budget"):
        for _ in range(3):
            assert usable_anchor(messages, anchor(99, 5_000)) is None

    assert len([record for record in caplog.records if "越界" in record.getMessage()]) == 1


def test_different_anchor_problems_are_each_warned(caplog):
    messages = [msg("user", "问"), msg("assistant", "答")]

    with caplog.at_level("WARNING", logger="app.services.token_budget"):
        usable_anchor(messages, anchor(99, 5_000))  # 越界
        usable_anchor([msg("user", "问")], anchor(0, 5_000))  # 指向 user 消息
        usable_anchor(messages, anchor(1, 8))  # 恰好等于结构性开销下限

    messages_text = [record.getMessage() for record in caplog.records]
    assert any("越界" in text for text in messages_text)
    assert any("不是 assistant" in text for text in messages_text)
    assert any("结构性开销" in text for text in messages_text)


def test_reset_allows_the_warning_again(caplog):
    messages = [msg("user", "问"), msg("assistant", "答")]
    with caplog.at_level("WARNING", logger="app.services.token_budget"):
        usable_anchor(messages, anchor(99, 5_000))
        token_budget.reset_token_budget_warnings()
        usable_anchor(messages, anchor(99, 5_000))

    assert len([record for record in caplog.records if "越界" in record.getMessage()]) == 2


async def test_understated_anchor_is_clamped_to_the_floor_instead_of_dropped(monkeypatch, caplog):
    """客户端报一个「够过结构下限、但远小于前缀」的 token 数：锚点被钳到下限后继续用。

    这里锁的是「钳制」而不是「丢弃」：丢弃会退回全量估算，而估算对日文假名高估约 2 倍
    （同一段文本按宽字符 1 token/字计，实测约 0.5），于是真实只占 68% 窗口的会话被判超限，
    同时客户端那份**真实**锚点被扔掉。钳制两头都保住：既不放行造假的小值（used 不小于下限），
    也不放弃真实锚点（basis 仍是 anchor）。
    """
    patch_limits(monkeypatch, context_window=100_000, max_output_tokens=8_000)
    messages = [msg("user", "很长的前缀" * 2_000), msg("assistant", "很长的回答" * 2_000), msg("user", "新问题")]

    # 结构下限只按消息条数算，这个值能过 usable_anchor，但远小于前缀真实估算
    floor = MESSAGE_OVERHEAD_TOKENS * 2 + 1
    prefix_estimate = estimate_messages_tokens(messages[:2])
    lower_bound = int(prefix_estimate * ANCHOR_TRUST_FLOOR_RATIO) + MESSAGE_OVERHEAD_TOKENS * 2

    with caplog.at_level("WARNING", logger="app.services.token_budget"):
        budget = await resolve_context_budget("m", messages, anchor(1, floor))

    assert budget is not None
    # 锚点仍然生效，且被钳到了宽限下界
    assert budget.basis == "anchor"
    assert budget.used_tokens >= lower_bound
    # 钳到下限之后照常叠加锚点之后的消息（含锚点那条回答）
    assert budget.used_tokens == lower_bound + estimate_messages_tokens(messages[1:])
    # 告警只留一条，并说清「被钳到下限」而不是「已丢弃」
    clamped = [record.getMessage() for record in caplog.records if "钳到下限" in record.getMessage()]
    assert len(clamped) == 1


async def test_a_minimal_anchor_cannot_skip_the_precheck(monkeypatch):
    """极小锚点不能把用量压到下限以下：钳制不能变成「客户端随便报个数就绕过预检」（I-08）。"""
    patch_limits(monkeypatch, context_window=100_000, max_output_tokens=8_000)
    messages = [msg("user", "很长的前缀" * 2_000), msg("assistant", "很长的回答" * 2_000), msg("user", "新问题")]

    tiny = MESSAGE_OVERHEAD_TOKENS * 2 + 1
    budget = await resolve_context_budget("m", messages, anchor(1, tiny))

    assert budget is not None
    assert budget.basis == "anchor"
    # 用量被抬到「前缀估算折半」之上：客户端报再小的值也只能把用量压到这个下限，
    # 压不到它想要的数量级。这里不比较「小于全量估算」——前缀折半 + 锚点之后的消息
    # 本来就可能与全量估算同量级（本用例的前缀占了大半），那不是这条用例要锁的东西。
    assert budget.used_tokens >= int(estimate_messages_tokens(messages[:2]) * ANCHOR_TRUST_FLOOR_RATIO)
    assert budget.used_tokens > tiny


async def test_an_anchor_after_compaction_cannot_rescue_an_over_limit_prefix(monkeypatch):
    """压缩轮之后客户端回放的仍是完整历史，锚点却只有压缩后的 prompt 数（100 条消息场景）。

    前缀估算约 19.8 万，客户端拿压缩后的 1.7 万当锚点；钳到 50% 下限（约 9.96 万）后
    恰好落在 10.78 万上限内，旧逻辑于是判「没超」，把一份近 20 万的 prompt 发给 12.8 万
    窗口的模型。前缀估算本身已经超限时不能再被 50% 宽限救回来：本轮必须判超限。
    """
    patch_limits(monkeypatch, context_window=128_000, max_output_tokens=8_192)
    messages = []
    for _ in range(49):
        messages.append(msg("user", "问" * 2_000))
        messages.append(msg("assistant", "答" * 2_000))
    messages.append(msg("assistant", "答" * 2_000))
    messages.append(msg("user", "再问"))
    assert len(messages) == 100

    anchor_index = len(messages) - 2
    prefix_estimate = estimate_messages_tokens(messages[: anchor_index + 1])
    anchor_limit = int((128_000 - 8_192) * 0.9)
    floor_used = int(prefix_estimate * ANCHOR_TRUST_FLOOR_RATIO) + MESSAGE_OVERHEAD_TOKENS * (anchor_index + 1)
    # 前提：前缀单独就超限，而被钳到下限的路径（旧行为）能落回上限以内。
    assert prefix_estimate > anchor_limit
    assert floor_used < anchor_limit

    budget = await resolve_context_budget("m", messages, anchor(anchor_index, 17_000))

    assert budget is not None
    assert budget.over_limit
    assert budget.basis == "estimate"
    assert budget.used_tokens == estimate_messages_tokens(messages)


async def test_credible_anchor_is_still_used(monkeypatch):
    patch_limits(monkeypatch, context_window=100_000, max_output_tokens=8_000)
    messages = [msg("user", "问"), msg("assistant", "答"), msg("user", "新问题")]

    budget = await resolve_context_budget("m", messages, anchor(1, 40_000))

    assert budget is not None and budget.basis == "anchor"


async def test_a_realistic_anchor_on_a_long_prefix_is_trusted(monkeypatch):
    """锚点是上游回报的真实 prompt token，而估算按 4 字符/token 取的是**上界**。

    英文实测约 5.47 字符/token（见审计事实 20），所以 4 条 3 万字符的消息真实约 2.2 万
    token、前缀估算却是 3 万——旧的「锚点 ≥ 估算 × 0.9」口径会把这个完全合法的锚点拒掉，
    于是一过约一万 token 的长会话就永远走全量估算。
    """
    patch_limits(monkeypatch, context_window=200_000, max_output_tokens=8_000)
    messages = [
        msg("user", "a" * 30_000),
        msg("assistant", "b" * 30_000),
        msg("user", "c" * 30_000),
        msg("assistant", "d" * 30_000),
        msg("user", "新问题"),
    ]
    anchor_index = 3
    prefix_estimate = estimate_messages_tokens(messages[: anchor_index + 1])
    realistic = int(120_000 / 5.47) + 1_192  # 真实前缀 token + 系统提示词/工具 schema

    assert realistic < int(prefix_estimate * 0.9), "前提：旧口径的 0.9 会拒掉这个锚点"

    budget = await resolve_context_budget("m", messages, anchor(anchor_index, realistic))

    assert budget is not None and budget.basis == "anchor"
    assert budget.used_tokens == realistic + estimate_messages_tokens(messages[anchor_index:])


def test_estimate_tokens_matches_per_char_reference_on_random_unicode():
    """字节分类必须与逐字符谓词逐位一致（含代理对、组合符、扩展 B、非密集的 4 字节段）。

    估算走的是 UTF-8 首字节分类（C 层），参考实现走逐字符谓词。两者一旦分叉，
    预算就会在「某种文字」上系统性偏大或偏小，而这种输入不会出现在常规用例里。
    """
    rng = random.Random(20261205)
    ranges = (
        (0x20, 0x7E),  # ASCII
        (0x80, 0x24F),  # Latin-1 / 扩展拉丁
        (0x300, 0x36F),  # 组合附加符号
        (0x400, 0x4FF),  # 西里尔
        (0x800, 0x2E7F),  # 天城文/泰文/藏文等 3 字节窄字符（旧实现按宽字符高估）
        (0x3100, 0x33FF),  # 注音等 3 字节窄字符
        (0xD7B0, 0xD7FF),  # 谚文字母扩展-B（3 字节窄字符）
        (0xFB00, 0xFE2F),  # 连字与阿拉伯表现形式（3 字节窄字符）
        (0xFF61, 0xFFDF),  # 半角片假名/谚文（3 字节窄字符）
        (0x3040, 0x30FF),  # 假名
        (0x4E00, 0x9FFF),  # 汉字
        (0xAC00, 0xD7AF),  # 谚文
        (0xD800, 0xDFFF),  # 孤立代理（JSON 可构造）
        (0x2600, 0x27BF),  # BMP 密集符号
        (0x2B00, 0x2BFF),
        (0xFE0F, 0xFE0F),  # VS16
        (0x1F300, 0x1FAFF),  # emoji
        (0x20000, 0x2A6DF),  # 汉字扩展 B
        # 以下三段都是 4 字节字符，但逐字符谓词把它们判成窄字符：按「4 字节 = 密集」
        # 一刀切会把这些段落按每字 2 token 算。任何一段漏掉，PUA/标签字符为主的输入
        # 都会被稳定高估一倍——而那正是「偏高是安全方向」唯一不该越界的地方。
        (0x10000, 0x1EFFF),  # 线形文字 B、楔形文字等古文字
        (0x1FB00, 0x1FFFF),  # Plane 14：遗留计算符号 + 私用区
        (0x40000, 0x10FFFF),  # Plane 4–16：私用区与未分配区（含标签字符）
    )
    for _ in range(400):
        chars = []
        for _ in range(rng.randint(1, 200)):
            low, high = rng.choice(ranges)
            chars.append(chr(rng.randint(low, high)))
        text = "".join(chars)
        assert estimate_tokens(text) == _reference_estimate_tokens(text), repr(text[:20])


def test_lone_surrogate_does_not_break_estimation():
    """`{"content": "\\ud800"}` 是合法 JSON，Python 会解出孤立代理。

    旧实现逐字符走 `ord` 不受影响；新实现必须用 surrogatepass 编码并把它按窄字符计，
    否则一条客户端输入就能让预算预检抛 UnicodeEncodeError、变成内部错误。
    """
    text = "a\ud800b"
    assert estimate_tokens(text) == _reference_estimate_tokens(text)
