"""空对话页「起步建议」的请求 / 响应模型。

建议是根据用户最近几段会话生成的（点一下就能直接发送），所以入参只收「标题 + 最后一轮
问答」的样本，不收整份历史：判断「他最近在忙什么」不需要全部上下文，传得越多越贵。
建议不进数据库——它是一次性的装饰性数据，失败时前端退回内置示例。
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

#: 图标名与前端 `client-frontend/src/lib/start-suggestions.ts:StartSuggestionIcon` 逐字一致。
#: 模型只能在这个枚举里选：图标是渲染契约（前端按名字映射组件），不是自由文本。
SUGGESTION_ICON_KEYS: tuple[str, ...] = (
    "search",
    "compare",
    "checklist",
    "rewrite",
    "concept",
    "calendar",
    "test",
    "computer",
)

SuggestionIcon = Literal[
    "search",
    "compare",
    "checklist",
    "rewrite",
    "concept",
    "calendar",
    "test",
    "computer",
]

#: 单段会话最多带回几条消息。前后端都按 4 截断：最后一轮问答通常就是 user + assistant
#: 两条，留一点余量给「模型回完又追问了一句」的形状。
MAX_SAMPLE_MESSAGES = 4
#: 样本消息的字符上限。客户端已截断到 300，这里只做服务端兜底（客户端不可信）。
MAX_SAMPLE_MESSAGE_CHARS = 400
#: 标题上限：同步表里的标题是 Text，长标题（用户手改）不该原样进 prompt。
MAX_SAMPLE_TITLE_CHARS = 120
#: 最多参考几段最近会话。再多也只是把很久以前的话题拉回来，稀释「最近」这个信号。
MAX_RECENT_CONVERSATIONS = 8
#: 「换一批」时带回来的上一批文案条数上限。只用来让模型避开重复，不是身份凭据。
MAX_EXCLUDED_SUGGESTIONS = 8
#: 与 `app/schemas/chat.py` 的模型路由键上限一致（slug + model_id）。
MAX_MODEL_ID_CHARS = 300
#: 单条建议的字符上限（服务端清洗口径）。模型指令要求中文 ≤24 字，留出英文单词的余量。
MAX_SUGGESTION_CHARS = 80


def _strip_optional_model(value: object) -> object:
    """`model` 去空白，全空白视为「未指定」（与 `app/schemas/chat.py` 同一语义）。"""
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return value


class SuggestionSampleMessage(BaseModel):
    """一段历史会话里的单条消息样本。"""

    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1, max_length=MAX_SAMPLE_MESSAGE_CHARS)


class SuggestionSample(BaseModel):
    """一段最近会话的样本：标题 + 最后一轮问答。

    标题可能为空（新会话还没自动命名），消息也必须允许为空（用户只改过标题没聊过）。
    两者都空的样本由服务端过滤掉——它对生成建议没有任何信息量。
    """

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=MAX_SAMPLE_TITLE_CHARS)
    messages: list[SuggestionSampleMessage] = Field(default_factory=list, max_length=MAX_SAMPLE_MESSAGES)


class StartSuggestionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str | None = Field(default=None, max_length=MAX_MODEL_ID_CHARS, description="使用的模型标识符")
    recent: list[SuggestionSample] = Field(
        default_factory=list,
        max_length=MAX_RECENT_CONVERSATIONS,
        description="最近几段会话的样本，按时间从新到旧",
    )
    #: 能力旗标必须由服务端能力探针的消费者（前端）回传：生成建议时要避开当前部署
    #: 根本用不了的能力（没有搜索 Key 却推荐「查最新资料」）。
    web_search: bool = Field(default=False, description="本部署是否装配了联网搜索")
    sandbox: bool = Field(default=False, description="本部署是否装配了「我的电脑」（隔离执行环境）")
    exclude: list[str] = Field(
        default_factory=list,
        max_length=MAX_EXCLUDED_SUGGESTIONS,
        description="上一批建议的文案；「换一批」时用来避免重复",
    )

    _strip_model = field_validator("model", mode="before")(_strip_optional_model)

    @field_validator("exclude")
    @classmethod
    def _trim_exclude(cls, values: list[str]) -> list[str]:
        """空白条目没有意义，还会在 prompt 里留下一行空 bullet。"""
        trimmed = [value.strip()[:MAX_SUGGESTION_CHARS] for value in values if value.strip()]
        return trimmed


class StartSuggestionItem(BaseModel):
    """一条可直接填入输入框的建议。"""

    text: str = Field(..., min_length=1, max_length=MAX_SUGGESTION_CHARS)
    icon: SuggestionIcon = "concept"


class StartSuggestionsResponse(BaseModel):
    suggestions: list[StartSuggestionItem] = Field(default_factory=list)
