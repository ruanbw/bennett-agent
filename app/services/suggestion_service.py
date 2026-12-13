"""起步建议生成：根据用户最近的会话，让模型给出几条「点一下就能发」的提问。

与会话标题是同一类东西——**装饰性数据**：前端 fire-and-forget，失败就退回内置示例，
不让用户看到报错；区别是标题看一段文本，建议要跨几个话题推断「他接下来最可能做什么」。

成本上做了两层收口：
- 没有最近会话（新用户）直接返回空，不白打一次模型；
- 同一份输入在 `_CACHE_TTL_SECONDS` 内复用结果——切会话、刷新页面不该反复计费。
"""

import hashlib
import json
import logging
import re
import time
from typing import cast

from pydantic_ai.settings import ModelSettings

from app.schemas.suggestions import (
    MAX_SUGGESTION_CHARS,
    SUGGESTION_ICON_KEYS,
    StartSuggestionItem,
    SuggestionIcon,
    SuggestionSample,
)
from app.services.agent_factory import SUGGESTION_TIMEOUT_SECONDS, build_suggestion_agent
from app.services.model_service import ChatModelSnapshot

logger = logging.getLogger(__name__)

#: 一次返回几条。与前端 2×2 栅格一致；多给的（最多 `MAX_PARSED_SUGGESTIONS`）留给
#: 「换一批」本地翻页，省一次模型调用。
SUGGESTION_COUNT = 4
#: 解析上限：即使模型多写了几条也只收这么多。再多就不是「起步建议」，是一屏广告。
MAX_PARSED_SUGGESTIONS = 6

#: 结果缓存：键里已经包含输入摘要，TTL 只需要防「同一批建议被无限期复用」。
#: 10 分钟内用户最近的会话通常不会变；变了摘要就变，自然换键。
_CACHE_TTL_SECONDS = 600.0
#: 缓存条目上限：每用户每次「换一批」是一个键，给常用用户留足空间又不至于无界增长。
_CACHE_MAX_ENTRIES = 128
_CACHE: dict[str, tuple[float, list[StartSuggestionItem]]] = {}

#: Markdown 列表符 / 编号前缀：模型经常无视「不要编号」。
#: 数字编号后面不能再跟数字：否则「3.12 相比 3.11」会被吃掉版本号，变成「12 相比…」。
_BULLET_PATTERN = re.compile(r"^(?:[-*•·]|\d{1,2}[.、)）](?!\d))\s*")
#: 模型偶尔会把整段包在代码围栏里，围栏行自身不该被当成建议。
_FENCE_PATTERN = re.compile(r"^```[A-Za-z0-9_-]*$")
_WRAPPING_QUOTES = "\"'“”‘’「」『』"

#: 能力兜底的关键词。图标是主要判据，但模型也会把「搜索最新…」标成 concept；
#: 这组词只收**明确指向缺失能力**的说法，不做语义分类——宁可少裁，不可误杀。
_NO_WEB_SEARCH_HINTS = ("搜索", "联网", "查最新", "最新资料", "最新版本", "上网查")
_NO_SANDBOX_HINTS = ("跑代码", "跑段代码", "运行代码", "执行命令", "我的电脑", "在我电脑")


def _suggestion_model_settings(snapshot: ChatModelSnapshot) -> ModelSettings:
    """这一次调用的运行期参数：超时，以及（仅在模型声明支持时）关掉思考。

    与标题同一理由：不认 `reasoning_effort` 的模型会因此 400，建议随即静默退回内置示例；
    供应商同步进库的 `reasoning_levels` 含 `none` 才说明它接受「关闭思考」。
    """
    model_settings: ModelSettings = {"timeout": SUGGESTION_TIMEOUT_SECONDS}
    if "none" in snapshot.reasoning_levels:
        model_settings["extra_body"] = {"reasoning_effort": "none"}
    return model_settings


def _collapse(text: str) -> str:
    """把换行与连续空白压成单个空格：建议是单行文案，换行在栅格里只会被吃掉。"""
    return re.sub(r"\s+", " ", text).strip()


def _escape(text: str) -> str:
    """把用户内容里的尖括号转义掉再放进定界符。

    不转义的话，一段历史消息里出现 `</recent_conversations>` 就能提前闭合数据块，
    把后面的内容抬成「指令」——与会话标题那边同一个注入面，只是入口更多（多段历史）。
    """
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_recent_conversations(recent: list[SuggestionSample]) -> str:
    """把最近会话渲染成带定界符的数据块（纯函数，便于单测断言转义）。"""
    blocks: list[str] = []
    for index, conversation in enumerate(recent, start=1):
        title = _escape(_collapse(conversation.title))
        lines = [f'<conversation index="{index}" title="{title}">']
        for message in conversation.messages:
            lines.append(f'<message role="{message.role}">{_escape(_collapse(message.content))}</message>')
        lines.append("</conversation>")
        blocks.append("\n".join(lines))
    return "\n".join(blocks)


def build_suggestion_prompt(
    recent: list[SuggestionSample],
    *,
    web_search: bool,
    sandbox: bool,
    exclude: list[str] | None = None,
) -> str:
    """拼出一次生成的完整 user prompt：样本 + 能力 + 上一批建议，全部是数据。"""
    capabilities = (
        f"联网搜索：{'可用' if web_search else '不可用'}；我的电脑（隔离执行环境）：{'可用' if sandbox else '不可用'}"
    )
    sections = [
        "以下是该用户最近的几段对话（按时间从新到旧）与当前可用能力。",
        f"<recent_conversations>\n{render_recent_conversations(recent)}\n</recent_conversations>",
        f"<capabilities>{capabilities}</capabilities>",
    ]
    if exclude:
        avoided = "\n".join(f"- {_escape(_collapse(text))}" for text in exclude if _collapse(text))
        if avoided:
            sections.append(
                "下面这些是上一批已经给用户看过的建议，请换一批不同的，不要重复：\n"
                f"<previous_suggestions>\n{avoided}\n</previous_suggestions>"
            )
    sections.append(f"请按 system 指示生成 {SUGGESTION_COUNT} 条起步建议。")
    return "\n\n".join(sections)


def parse_suggestion_lines(raw: str) -> list[StartSuggestionItem]:
    """把模型输出解析成建议条目。

    模型输出是不可信文本：编号、Markdown 列表、引号、代码围栏都可能出现。解析只做
    **宽容清洗**，不认识的行宁愿跳过也不猜——一条语义跑偏的建议比少一条更伤。
    """
    items: list[StartSuggestionItem] = []
    seen: set[str] = set()

    for line in raw.splitlines():
        line = line.strip()
        if not line or _FENCE_PATTERN.match(line):
            continue

        line = _BULLET_PATTERN.sub("", line)
        icon, separator, text = line.partition("|")
        if not separator:
            # 模型偶尔用中文冒号代替竖线。只在冒号前缀确实是一个图标名时才拆：
            # 否则「解释：什么是消息队列」这种正文会被误当成图标前缀。
            icon, text = "", line
            for delimiter in ("：", ":"):
                head, found, tail = line.partition(delimiter)
                if found and head.strip().lower() in SUGGESTION_ICON_KEYS:
                    icon, text = head, tail
                    break

        icon = icon.strip().lower()
        text = _collapse(text).strip(_WRAPPING_QUOTES).strip()
        if not text or len(text) > MAX_SUGGESTION_CHARS:
            continue

        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)

        items.append(
            StartSuggestionItem(
                text=text,
                # 未知图标（中文标签、拼写错误）退成「概念」而不是整条丢弃：文案本身
                # 仍然可用，图标只是装饰。
                icon=cast(SuggestionIcon, icon) if icon in SUGGESTION_ICON_KEYS else "concept",
            )
        )
        if len(items) >= MAX_PARSED_SUGGESTIONS:
            break

    return items


def filter_suggestions(
    items: list[StartSuggestionItem],
    *,
    web_search: bool,
    sandbox: bool,
    exclude: list[str] | None = None,
) -> list[StartSuggestionItem]:
    """按部署能力与「换一批」的排除项裁剪。

    能力裁剪不能只靠 system 指示：模型偶尔会无视「联网不可用」仍然给一条搜索示例，
    而用户点开只会得到「未配置」——这正是空对话页最不该发生的事。
    """
    blocked_icons = set()
    if not web_search:
        blocked_icons.add("search")
    if not sandbox:
        blocked_icons.add("computer")

    excluded = {_collapse(text).casefold() for text in (exclude or []) if _collapse(text)}

    def _usable(item: StartSuggestionItem) -> bool:
        text = _collapse(item.text)
        return not (
            item.icon in blocked_icons
            or text.casefold() in excluded
            or (not web_search and any(hint in text for hint in _NO_WEB_SEARCH_HINTS))
            or (not sandbox and any(hint in text for hint in _NO_SANDBOX_HINTS))
        )

    return [item for item in items if _usable(item)]


def _cache_key(
    snapshot: ChatModelSnapshot,
    recent: list[SuggestionSample],
    *,
    web_search: bool,
    sandbox: bool,
    exclude: list[str],
    user_id: str,
) -> str:
    """输入摘要：同一用户、同一模型、同一份最近会话与能力 → 复用同一次生成。"""
    payload = json.dumps(
        {
            "user": user_id,
            "model": snapshot.key,
            # 目标换了（管理员改端点/上游名）就不该复用旧结果。
            "upstream": snapshot.target.upstream_model if snapshot.target is not None else None,
            "base_url": snapshot.target.base_url if snapshot.target is not None else None,
            "recent": [sample.model_dump() for sample in recent],
            "web_search": web_search,
            "sandbox": sandbox,
            "exclude": exclude,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _cache_get(key: str) -> list[StartSuggestionItem] | None:
    entry = _CACHE.get(key)
    if entry is None:
        return None
    expires_at, items = entry
    if expires_at <= time.monotonic():
        _CACHE.pop(key, None)
        return None
    return list(items)


def _cache_put(key: str, items: list[StartSuggestionItem]) -> None:
    """写入结果并顺手清掉过期/超额条目；空结果不缓存（失败要允许下次重试）。"""
    if not items:
        return
    now = time.monotonic()
    # 条目少（最多几十），每次写扫一遍足够；不引第三方缓存库。
    for stale_key in [k for k, (expires_at, _) in _CACHE.items() if expires_at <= now]:
        _CACHE.pop(stale_key, None)
    while len(_CACHE) >= _CACHE_MAX_ENTRIES:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[key] = (now + _CACHE_TTL_SECONDS, list(items))


def clear_suggestion_cache() -> None:
    """清空生成缓存。只给测试用：缓存键已经覆盖输入，产品路径上不该需要它。"""
    _CACHE.clear()


async def generate_start_suggestions(
    snapshot: ChatModelSnapshot,
    recent: list[SuggestionSample],
    *,
    web_search: bool,
    sandbox: bool,
    exclude: list[str] | None = None,
    user_id: str = "",
) -> list[StartSuggestionItem]:
    """根据最近会话生成起步建议；失败一律返回空列表（前端用内置示例兜底）。

    返回空列表的三个来源必须区分清楚，但对外表现相同：
    - 没有可用样本 / 模型不可用：不调用模型；
    - 模型报错或超时：记日志，不冒泡；
    - 模型给了内容但全被能力过滤掉：同样退回内置示例。
    """
    exclude = list(exclude or [])
    usable = [sample for sample in recent if sample.messages or sample.title.strip()]
    if not usable:
        return []
    if snapshot.target is None and snapshot.registry_managed:
        return []

    key = _cache_key(
        snapshot,
        usable,
        web_search=web_search,
        sandbox=sandbox,
        exclude=exclude,
        user_id=user_id,
    )
    cached = _cache_get(key)
    if cached is not None:
        return cached

    model_name = snapshot.key
    prompt = build_suggestion_prompt(usable, web_search=web_search, sandbox=sandbox, exclude=exclude)
    try:
        agent = build_suggestion_agent(model_name, target=snapshot.target)
        result = await agent.run(prompt, model_settings=_suggestion_model_settings(snapshot))
        items = parse_suggestion_lines(result.output)
    except Exception:
        logger.warning("生成起步建议失败，回退到内置示例 (model=%s)", model_name, exc_info=True)
        return []

    filtered = filter_suggestions(items, web_search=web_search, sandbox=sandbox, exclude=exclude)
    _cache_put(key, filtered)
    return filtered
