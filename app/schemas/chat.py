import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from app.config import settings

# =====================================================================
# 输入边界：成本与稳定性边界而非产品限制；逐字段上限约束不了总量，故 ChatRequest 另有总预算。
MAX_MESSAGE_CHARS = 32_000
MAX_THINKING_CHARS = 64_000
MAX_HISTORY_MESSAGES = 100
MAX_HISTORY_CHARS = 400_000
#: 路由键是 `{slug}/{model_id}`（slug ≤48、id ≤200），字段上限要留出前缀空间。
MAX_MODEL_ID_CHARS = 300
MAX_REASONING_EFFORT_CHARS = 32
MAX_TITLE_PROMPT_CHARS = 8_000

#: 客户端生成的 `sess_<...>` 标识（见 `client-frontend/src/lib/constants.ts` 的 `newId`）。
#: 字符集必须与 `app/schemas/sync.py:ID_PATTERN` 一致，否则同步接受的 id 聊天会 422。
MAX_SESSION_ID_CHARS = 64
SESSION_ID_PATTERN = rf"^sess_[A-Za-z0-9_-]{{1,{MAX_SESSION_ID_CHARS - 5}}}$"

#: `reasoning_effort` 白名单：不枚举取值（网关可声明自定义等级，枚举会误杀），只挡空白字符。
#: 长度写进模式串而非只靠 max_length，空串同样不该发上游。
REASONING_EFFORT_PATTERN = rf"^[A-Za-z0-9._-]{{1,{MAX_REASONING_EFFORT_CHARS}}}$"


def _strip_optional_model(value: object) -> object:
    """`model` 的归一化：去首尾空白，全空白视为「未指定」。

    空白串与缺省必须落成同一个 None，否则 `model="   "` 会带着空格去查白名单。
    """
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return value


def _coerce_message_content(value: object) -> object:
    """把前端库的分片数组收成纯文本，非文本分片直接拒绝。

    静默丢掉 `image`/`file` 分片最糟：用户以为图片传上去了，模型只看到一句文字。
    长度校验仍交给字段的 `max_length`（拼接后的总长才是边界）。
    """
    if not isinstance(value, (list, tuple)):
        return value

    texts: list[str] = []
    for part in value:
        if isinstance(part, str):
            texts.append(part)
            continue
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in (None, "text"):
            text = part.get("text")
            if isinstance(text, str):
                texts.append(text)
            continue
        raise PydanticCustomError(
            "unsupported_content_part",
            "本条消息包含 {kind} 类型的内容；后端目前只接受纯文本正文，图片与文件通过 attachments 字段按 id 引用",
            {"kind": str(kind)},
        )
    return "\n".join(texts)


#: 单轮回放的助手工具调用上限：这些由客户端回放，没上限就能塞几千条放大请求体。
MAX_REPLAYED_TOOL_CALLS = 50

#: 工具调用入参的字符上限。不能压得太低：审批续跑时回放的 args 超限就 422，而用户改不了
#: 模型生成的入参。总量已由 `MAX_REQUEST_BODY_BYTES` 兜住，这里取 64k。
MAX_TOOL_ARGS_CHARS = 64_000

#: 单个工具调用 id 的字符上限。上游生成的 id 通常几十字符，长的是 base64 变体。
MAX_TOOL_CALL_ID_CHARS = 200

#: 单条拒绝理由的字符上限。理由是用户自由文本，只随拒绝决定进回灌文案、不进历史
#: 消息 payload，故不计入 `MAX_HISTORY_CHARS`；超长在服务端截断而不是 422——
#: 用户打到一半被截断可接受，整轮续跑被拒不可接受（与 `args` 的 64k 同一取舍，
#: 只是理由用不着那么长）。
MAX_APPROVAL_REASON_CHARS = 500


class ReplayedToolCall(BaseModel):
    """客户端回放的一次工具调用：审批是无状态续跑，第二次请求只能从历史里知道要调什么。

    不收 `outcome`/结果文本：工具结果由服务端产生，回放等于允许伪造「删除已成功」。
    """

    model_config = ConfigDict(extra="forbid")

    tool_call_id: str = Field(min_length=1, max_length=MAX_TOOL_CALL_ID_CHARS)
    tool_name: str = Field(min_length=1, max_length=128)
    #: 调用入参，JSON 文本：保持字符串以便解析失败时原样拒绝，而不是猜。
    args: str = Field(default="{}", max_length=MAX_TOOL_ARGS_CHARS)


class AttachmentRef(BaseModel):
    """一条用户消息引用的已上传附件。

    只带 id：文件名、类型、大小都以服务端库里那条记录为准。让客户端把 `filename` /
    `content_type` 一起传看似省一次查询，实际会把「展示名」变成客户端可控的 prompt 内容，
    而类型与大小是服务端已经验证过的事实。
    """

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID


class ChatMessage(BaseModel):
    # 只允许 user/assistant：system 会被当成 SystemPromptPart 插进历史，等于让调用方注入系统提示词。
    role: Literal["user", "assistant"]
    content: str = Field(..., max_length=MAX_MESSAGE_CHARS)
    thinking: str | None = Field(default=None, max_length=MAX_THINKING_CHARS)
    #: 这条助手消息里发起过的工具调用（只用于审批续跑，见 `ReplayedToolCall`）；
    #: 只有 assistant 允许带，user 带了等于伪造模型行为。
    tool_calls: list[ReplayedToolCall] = Field(default_factory=list)
    #: 用户消息携带的附件（按 id 引用）。assistant 消息带附件没有意义：模型没有「发送
    #: 文件」这条通道，放行只会让历史里出现一条永远渲染不出内容的消息。
    attachments: list[AttachmentRef] = Field(default_factory=list)
    #: 服务端预检前写入的附件 token 估算（按库里的真实大小算，客户端传什么都会被覆盖）。
    #: `exclude=True`：它是预算口径的一部分，不该出现在任何对外的序列化结果里。
    attachment_tokens: int = Field(default=0, exclude=True, ge=0)

    @model_validator(mode="after")
    def _check_tool_calls(self) -> "ChatMessage":
        """工具调用只能挂在 assistant 消息上。

        不校验的话 user 消息会被合成一条 `ModelResponse`，凭空给模型塞一句它没说过的话。
        """
        if self.tool_calls and self.role != "assistant":
            raise ValueError("只有 assistant 消息可以携带 tool_calls")
        if len(self.tool_calls) > MAX_REPLAYED_TOOL_CALLS:
            raise ValueError(f"单条消息的工具调用不能超过 {MAX_REPLAYED_TOOL_CALLS} 个")
        if self.attachments and self.role != "user":
            raise ValueError("只有 user 消息可以携带附件")
        if len(self.attachments) > settings.attachment_max_per_message:
            raise ValueError(f"单条消息的附件不能超过 {settings.attachment_max_per_message} 个")
        return self

    _coerce_content = field_validator("content", mode="before")(_coerce_message_content)

    @field_validator("attachment_tokens")
    @classmethod
    def _reject_client_attachment_tokens(cls, value: int) -> int:
        """附件 token 估算只能由服务端按库里的真实大小写入。

        放行客户端值等于给它一条伪造预算的路：填 0 可以让多模态历史绕过预检，填极大值
        又能把别人的请求顶成超限。字段设在服务端对象上、校验时必须是 0。
        """
        if value != 0:
            raise ValueError("attachment_tokens 由服务端计算，客户端不能指定")
        return value

    @model_validator(mode="after")
    def _require_user_content(self) -> "ChatMessage":
        """user 消息必须有内容，assistant 允许空。

        空白 user 只会让上游收到一次空 prompt；assistant 放行空串，因为只产出 thinking 的历史就是空 content。
        """
        if self.role == "user" and not self.content.strip() and not self.attachments:
            raise ValueError("user 消息内容不能为空白（只发附件时 content 可以为空）")
        return self


class ContextAnchor(BaseModel):
    """客户端回传的上一轮真实用量锚点：有了它只需估算锚点之后的新消息。

    token 数必须连同「截止到哪一条」一起给，单给数字无从知道从哪条开始累加。
    """

    message_index: int = Field(
        ...,
        ge=0,
        description="锚点消息在 `messages` 里的下标；必须是 assistant（那一轮的用量是它产生的）",
    )
    context_tokens: int = Field(
        ...,
        gt=0,
        description="那一轮上游回报的上下文 token 数（最后一次请求的 prompt token 数）",
    )


class ChatRequest(BaseModel):
    model: str | None = Field(default=None, max_length=MAX_MODEL_ID_CHARS, description="选用的模型标识符")
    reasoning_effort: str | None = Field(
        None,
        max_length=MAX_REASONING_EFFORT_CHARS,
        pattern=REASONING_EFFORT_PATTERN,
        description="思考等级，例如 off/none/low/medium/high/xhigh/max",
    )
    messages: list[ChatMessage] = Field(
        ...,
        min_length=1,
        max_length=MAX_HISTORY_MESSAGES,
        description="历史与当前对话消息列表",
    )
    context_anchor: ContextAnchor | None = Field(
        None,
        description=(
            "可选：上一轮上游回报的真实用量锚点。提供后上下文预检只估算锚点之后的消息，"
            "精度高于纯估算；缺失或不可用时服务端自己估算（不报错，因为这是可选的精度提升）。"
        ),
    )
    #: 当前会话的客户端标识；它不是身份，作用域由服务端注入（`app/tools/sandbox_scope.py`），
    #: 租约查询一律带 `user_id`，谎报别人的 id 只会拿到自己名下的租约。
    session_id: str | None = Field(
        None,
        max_length=MAX_SESSION_ID_CHARS,
        pattern=SESSION_ID_PATTERN,
        description="客户端生成的会话标识（sess_<...>）；沙箱按会话分配机器时使用",
    )
    #: 本会话已授予的权限键。`None` = 客户端未指定（服务端使用默认只读+联网）；
    #: `[]` = 明确不授予任何权限（连只读工具也会先询问）。
    #: 权限不是身份：它只决定「工具能不能跳过审批」，真正的身份与作用域仍由服务端注入。
    permissions: list[str] | None = Field(
        default=None,
        max_length=32,
        description="本会话授予的权限键（如 read/write/execute/network/external/manage/dangerous）",
    )
    #: 审批决定：`tool_call_id` → 是否批准，只用于续跑被拦下的工具调用。
    #: 缺失的一律按拒绝处理（见 `app/tools/approval.py`）：关掉页面不能等于同意删除。
    approvals: dict[str, bool] = Field(
        default_factory=dict,
        description="待审批工具调用的决定（tool_call_id → 是否批准）；缺失的一律按拒绝处理",
    )
    #: 拒绝理由：`tool_call_id` → 用户填写的拒绝原因。只对 `approvals` 为拒绝（false）
    #: 的条目有意义；批准条目的 reason 由服务端强制忽略，未知 id 的 reason 同样忽略
    #: （消费点只按历史里悬空的调用逐条取，见 `build_resume_results_for`）。
    #: 它**不**进 `approval_token` 签名（reason 不改变被批调用的身份），也**不**落
    #: `tool_audit`（审计只存参数哈希，见 `docs/design/security.md`）。
    approval_reasons: dict[str, str] = Field(
        default_factory=dict,
        description="拒绝理由（tool_call_id → 理由字符串）；仅拒绝条目生效，单条截断至 500 字符",
    )
    #: 上一轮 `approval_required` 事件带回的审批回执。**非空 `approvals` 必须同时带上它**：
    #: 服务端据此确认这些 `tool_call_id` 确实是它发出去的（见 `app/services/approval_token.py`）。
    approval_token: str | None = Field(
        default=None,
        description="审批回执：原样带回上一轮 approval_required 事件里的 value",
    )
    #: 后台 run 关联（设计 `docs/design/background-runs.md` §4.4 一期最小接法）：只在审批续跑时用。
    #: 普通新请求带了它不改变语义（建新 run 时不认领旧行）；续跑时服务端据它找 `waiting_approval`
    #: 的 run 行并 CAS 起新 segment。未带时（老客户端）服务端回退到「该用户唯一的在途 run」。
    run_id: str | None = Field(
        default=None,
        max_length=64,
        pattern=r"^run_[A-Za-z0-9_-]{1,59}$",
        description="续跑审批时绑定的后台 run 标识（run_<uuid4 hex>）；仅灰度开关开启时生效",
    )
    #: 客户端当前已知的同步 head：数值与 sync pull 的不透明游标 `v1:<version>` 中的 version 同源
    #: （`sync_counter.version`，**用户级**水位，不是会话级 `seq`）。它不是凭据、只用来选历史来源：
    #: 服务端开关打开且它与当前 head 相等时才用服务端 sync 副本重建（判定点见
    #: `app/services/server_history.py`），不等/缺失一律回落到 `messages` 回放，老客户端不带它完全照旧。
    sync_head: int | None = Field(
        default=None,
        ge=0,
        le=2**63 - 1,
        description=(
            "可选：客户端当前同步水位（用户级同步 head，与 pull 游标的数字部分一致）。"
            "仅当服务端灰度开关 CHAT_SERVER_HISTORY_ENABLED 开启且它与服务端 head 相等时，"
            "服务端才尝试用 sync 副本重建历史；其余情况忽略本字段走 `messages` 回放。"
        ),
    )
    #: 客户端那条助手消息的 id：建 run 时落进 `chat_run.client_message_id`，只存不用做寻址
    #: （设计 §3.1）。服务端不校验它与历史的对应关系——它是客户端落库行的对齐键，不是凭据。
    client_message_id: str | None = Field(
        default=None,
        max_length=64,
        description="客户端助手消息 id（落库对齐用，服务端只存不用）",
    )

    _strip_model = field_validator("model", mode="before")(_strip_optional_model)

    @field_validator("approval_reasons", mode="after")
    @classmethod
    def _normalize_approval_reasons(cls, value: dict[str, str]) -> dict[str, str]:
        """拒绝理由归一：去首尾空白、单条截断到上限、空白条目直接丢弃。

        截断不报错（见 `MAX_APPROVAL_REASON_CHARS`）；丢弃空白条目让「带了空理由」
        与「没带理由」落成同一个形状，下游只判「有没有非空理由」即可。非字符串值
        由 `dict[str, str]` 在本校验之前拒绝（422），不在这里猜类型。
        """
        normalized: dict[str, str] = {}
        for call_id, reason in value.items():
            cleaned = reason.strip()[:MAX_APPROVAL_REASON_CHARS]
            if cleaned:
                normalized[call_id] = cleaned
        return normalized

    @field_validator("permissions")
    @classmethod
    def _check_permissions(cls, value: list[str] | None) -> list[str] | None:
        """未知权限键直接拒绝：静默忽略会让用户以为已授权、实际仍被逐次拦截。"""
        if value is None:
            return None
        from app.runtime.permissions import validate_permission_keys

        return validate_permission_keys(value)

    @model_validator(mode="after")
    def _check_approvals(self) -> "ChatRequest":
        """审批决定的形状校验：数量有上限，且每个 id 都能在历史里找到对应工具调用。

        不在历史里的 id 会让 pydantic-ai 抛内部错误，这里提前拒绝并点名。
        """
        if len(self.approvals) > MAX_REPLAYED_TOOL_CALLS:
            raise ValueError(f"单次请求的审批决定不能超过 {MAX_REPLAYED_TOOL_CALLS} 条")

        if not self.approvals:
            return self

        known: set[str] = set()
        for message in self.messages:
            for call in message.tool_calls:
                known.add(call.tool_call_id)

        unknown = [call_id for call_id in self.approvals if call_id not in known]
        if unknown:
            raise ValueError(
                f"审批决定里的工具调用 {unknown[0]} 不在本次对话历史中；只有历史里出现过的工具调用才能被审批"
            )

        # 审批决定只有在「续跑」时才有意义：服务层只在末条是 assistant 时才续跑，末条是
        # user 的请求会被当成普通请求，`approvals` 就此被静默丢弃——用户点了「批准」，
        # 工具却没跑，也收不到任何解释。所以在入口处直接拒绝，并把话说清。
        last = self.messages[-1]
        if last.role != "assistant":
            raise ValueError(
                "审批决定只能用于续跑最后一条 assistant 消息里的工具调用；"
                "末条是 user 消息时请先不要带 approvals，等下一轮真正续跑时再带"
            )
        covered = {call.tool_call_id for call in last.tool_calls}
        missing = [call_id for call_id in self.approvals if call_id not in covered]
        if missing:
            raise ValueError(
                f"审批决定里的工具调用 {missing[0]} 不在最后一条 assistant 消息里；"
                "审批决定只能用于续跑最后一条 assistant 消息里的工具调用"
            )
        return self

    @model_validator(mode="after")
    def _check_attachment_budget(self) -> "ChatRequest":
        """整份历史的附件总数上限。

        单条 6 个 × 最多 100 条 = 600 个对象读取，足以让一次请求把对象存储与内存打满。
        这里只卡引用数量；授权与存在性在服务层按 `(id, user_id)` 校验。
        """
        total = sum(len(message.attachments) for message in self.messages)
        if total > settings.attachment_max_per_request:
            raise ValueError(f"本次请求引用的附件不能超过 {settings.attachment_max_per_request} 个")
        return self

    @model_validator(mode="after")
    def _check_message_order(self) -> "ChatRequest":
        """历史必须以 user 开头、user/assistant 严格交替、以 user 结尾。

        Anthropic 要求首条为 user，`[assistant, user]` 直接 400；连续同角色会被合并或丢弃，模型看到的上下文就变了。
        判定顺序按首条 → 交替 → 末条，先报最早出错的位置；服务层保留等价检查作防御。
        """
        first = self.messages[0]
        if first.role != "user":
            raise ValueError("第一条消息必须是 user 消息")

        for index in range(1, len(self.messages)):
            previous, current = self.messages[index - 1], self.messages[index]
            if current.role == previous.role:
                raise ValueError(
                    f"消息必须以 user 与 assistant 交替出现：第 {index} 条与第 {index + 1} 条都是 {current.role} 消息"
                )

        # 续跑审批时允许以 assistant 结尾：那一条带着待审批的工具调用，点「批准」不算新提问。
        if self.messages[-1].role != "user":
            last = self.messages[-1]
            if not (self.pending_approval_ids and last.tool_calls):
                raise ValueError("最后一条消息必须是 user 消息")
        return self

    @property
    def pending_approval_ids(self) -> set[str]:
        """本次请求真正要续跑的调用 id：`approvals` 经形状校验后的子集。"""
        if not self.approvals:
            return set()
        known = {call.tool_call_id for message in self.messages for call in message.tool_calls}
        return {call_id for call_id in self.approvals if call_id in known}

    @property
    def is_resuming_approval(self) -> bool:
        """这次请求是不是续跑一次被拦下的工具调用。

        只看 `approvals` 非空不够：客户端可能顺手带上旧审批记录，那种应按普通请求处理。
        """
        return bool(self.pending_approval_ids)

    @model_validator(mode="after")
    def _check_history_budget(self) -> "ChatRequest":
        """约束历史总长度：逐字段 max_length 只是把「无限」变成「很大」。

        回放的 `tool_calls[]` 三个字段都要计入：`convert_chat_history` 会把 `tool_call_id`
        与 `tool_name` 连同 `args` 一起装进 `ToolCallPart` 发给上游。单条 `args` 64k ×
        最多 50 个就是 320 万字符；而 id（200）× name（128）× 50 个又是每条消息 1.6 万字符——
        只算 `content`/`thinking`/`args` 的话，把 id 与 name 填满就能让真实 prompt 多出
        约 77 万字符（≈19 万 token）而总预算完全不动，正好绕过上下文预检。
        """
        total = sum(
            len(m.content)
            + len(m.thinking or "")
            + sum(len(call.args) + len(call.tool_call_id) + len(call.tool_name) for call in m.tool_calls)
            for m in self.messages
        )
        if total > MAX_HISTORY_CHARS:
            raise ValueError(f"对话历史总长度 {total} 字符超出上限 {MAX_HISTORY_CHARS} 字符，请精简输入或开始新会话")
        return self


class ModelItem(BaseModel):
    id: str
    name: str
    provider: str
    #: 上游真实模型 ID（`id` 去掉 `{provider.slug}/` 前缀）；同一提供商下多个前缀可能指向
    #: 同名模型，只给 `provider` + `name` 会出现几条一模一样的条目。网关路径留空。
    model_id: str | None = None
    description: str | None = None
    # 三态：True/False 来自网关的明确表态，None 表示网关没给这个字段（前端按「未知」处理）。
    reasoning: bool | None = False
    supported_reasoning_levels: list[str] = Field(default_factory=list)
    context_window: int | None = None
    max_output_tokens: int | None = None
    is_default: bool = False


class ModelListResponse(BaseModel):
    models: list[ModelItem]
    default_model: str


class TitleGenerateRequest(BaseModel):
    model: str | None = Field(default=None, max_length=MAX_MODEL_ID_CHARS, description="使用的模型名称")
    prompt: str = Field(..., min_length=1, max_length=MAX_TITLE_PROMPT_CHARS, description="首条提示词内容")

    _strip_model = field_validator("model", mode="before")(_strip_optional_model)

    @field_validator("prompt")
    @classmethod
    def _reject_blank_prompt(cls, v: str) -> str:
        """纯空白的 prompt 与空串等价，同样不该白打一次上游模型。"""
        if not v.strip():
            raise ValueError("prompt 不能为空白")
        return v


class TitleGenerateResponse(BaseModel):
    title: str
