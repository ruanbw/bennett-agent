"""Agent 装配点：R-3（唯一工厂）与 O-2（装配缓存）。"""

import pytest
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.openai import OpenAIChatModel

from app.config import settings
from app.services import agent_factory
from app.services.agent_factory import (
    build_agent,
    build_title_agent,
    normalize_reasoning_effort,
    reset_agent_cache,
)


@pytest.fixture(autouse=True)
def clear_cache():
    """lru_cache 是模块级状态，用例之间必须隔离。"""
    reset_agent_cache()
    yield
    reset_agent_cache()


# ---------------------------------------------------------------------
# 思考等级归一化
# ---------------------------------------------------------------------
@pytest.mark.parametrize("raw", [None, "", "   "])
def test_blank_effort_means_do_not_send_it(raw):
    assert normalize_reasoning_effort(raw) is None


@pytest.mark.parametrize("raw", ["off", "none", "false", "OFF", "None", " off "])
def test_disabled_aliases_collapse_to_none(raw):
    """各网关接受的关闭写法不同，统一成 "none"。"""
    assert normalize_reasoning_effort(raw) == "none"


@pytest.mark.parametrize("raw", ["disabled", "DISABLED", " disabled "])
def test_disabled_alias_matches_the_frontend(raw):
    """前端 OFF_ALIASES 含 `disabled`，后端漏掉它就会出现「界面显示已关闭、其实还开着」。

    两边词表的对应关系见 `client-frontend/src/lib/reasoning-effort.ts:OFF_ALIASES`。
    """
    assert normalize_reasoning_effort(raw) == "none"


@pytest.mark.parametrize("raw", ["xhigh", "max", "minimal", " XHIGH "])
def test_unknown_but_well_shaped_levels_pass_through(raw):
    """等级词表由各网关决定，后端只收敛大小写/空白，不擅自丢弃。"""
    assert normalize_reasoning_effort(raw) == raw.strip().lower()


@pytest.mark.parametrize("raw,expected", [("high", "high"), ("HIGH", "high"), (" xhigh ", "xhigh")])
def test_supported_levels_are_lowercased_and_trimmed(raw, expected):
    assert normalize_reasoning_effort(raw) == expected


# ---------------------------------------------------------------------
# 唯一工厂（R-3）
# ---------------------------------------------------------------------
def test_there_is_exactly_one_factory():
    """装配点只能有一个。

    改动前 `main.create_agent` 与 `chat_service.get_agent_for_model` 各有一份，
    前者少传 reasoning_effort 与 model_settings，于是同一份配置跑出两个不同 agent。
    """
    import main

    assert not hasattr(main, "create_agent"), "main 不应再自带一份装配逻辑"

    from app.services import chat_service

    assert not hasattr(chat_service, "get_agent_for_model"), "chat_service 不应再自带一份装配逻辑"


def test_build_agent_applies_reasoning_effort():
    agent = build_agent("openai/gpt-4o", "high")

    settings = agent.model.settings
    assert settings["extra_body"]["reasoning_effort"] == "high"


def test_build_agent_omits_effort_when_unspecified():
    """未指定时不传该参数，交给网关默认值而不是自行假设。"""
    agent = build_agent("openai/gpt-4o")

    assert "extra_body" not in (agent.model.settings or {})


def test_build_agent_sends_none_when_explicitly_disabled():
    """显式关闭思考时要发 "none"，而不是干脆不发。

    不带该参数等于「用网关默认值」，而网关默认值很可能是开着的——用户点了
    「关闭思考」却仍然收到思考链。这是原实现的行为，此处锁住。

    断言具体键而不是整字典相等：`model_settings` 里还有上游超时（`timeout`），
    整字典相等会在每次新增一个与本用例无关的设置时无谓地失败。
    """
    for raw in ("off", "none", "false", "OFF"):
        agent = build_agent("openai/gpt-4o", raw)
        assert agent.model.settings["extra_body"] == {"reasoning_effort": "none"}, raw


def test_build_agent_normalises_effort():
    assert build_agent("openai/gpt-4o", "HIGH").model.settings["extra_body"] == {"reasoning_effort": "high"}
    assert build_agent("openai/gpt-4o", " off ").model.settings["extra_body"] == {"reasoning_effort": "none"}


def test_build_agent_registers_configured_tools():
    """生产装配用 `build_tools()`；`ALL_TOOLS` 只是「有哪些工具」的静态全量列表。"""
    from app.tools import build_tools

    agent = build_agent("openai/gpt-4o")

    assert set(agent._function_toolset.tools) == {tool.__name__ for tool in build_tools()}


def test_tool_builder_port_is_injectable():
    """装配点只认「给我一份当前可挂载的工具」，默认实现仍是 `app.tools.build_tools`。

    这是运行时与工具实现之间的接缝：少了它，测试装配行为就必须动整个注册表。
    """
    from pydantic_ai.tools import Tool

    def fake_tool() -> str:
        """假的工具。"""
        return "ok"

    agent_factory.set_tool_builder_for_tests(lambda: [Tool(fake_tool, name="fake_tool")])
    try:
        agent = build_agent("openai/gpt-4o")
        assert set(agent._function_toolset.tools) == {"fake_tool"}
    finally:
        agent_factory.set_tool_builder_for_tests(None)
        # 装配结果按参数缓存：还原端口后必须清缓存，否则假工具会留在后面的用例里
        reset_agent_cache()

    # 还原后必须回到默认实现
    assert set(build_agent("openai/gpt-4o")._function_toolset.tools) != {"fake_tool"}


def test_build_tools_adds_tavily_only_with_a_key(monkeypatch):
    """没有 key 时挂 tavily 只是给模型一个必然失败的工具，白烧一轮 token。

    精确断言整份列表，同时锁住另外两条约定：意图确认（交互协议的一部分）与当前
    时间（纯本地计算）在任何配置下都必须可用。
    """
    from app.tools import build_tools

    monkeypatch.setattr(settings, "tavily_api_key", None)
    assert [tool.__name__ for tool in build_tools()] == [
        "ask_user_clarification",
        "get_current_time",
        "todo_write",
    ]

    monkeypatch.setattr(settings, "tavily_api_key", "tvly-test-key")
    assert [tool.__name__ for tool in build_tools()] == [
        "ask_user_clarification",
        "get_current_time",
        "todo_write",
        "tavily_search",
    ]


def test_tavily_tool_follows_config_without_restart(monkeypatch):
    """缓存键含 tavily 配置，改配置后无需重启进程就能换掉工具装配。"""
    monkeypatch.setattr(settings, "tavily_api_key", None)
    assert set(build_agent("openai/gpt-4o")._function_toolset.tools) == {
        "ask_user_clarification",
        "get_current_time",
        "todo_write",
    }

    monkeypatch.setattr(settings, "tavily_api_key", "tvly-test-key")
    assert set(build_agent("openai/gpt-4o")._function_toolset.tools) == {
        "ask_user_clarification",
        "get_current_time",
        "todo_write",
        "tavily_search",
    }


def test_build_agent_renders_system_prompt():
    """系统提示词必须落在 `instructions` 里，而不是 `system_prompt`。

    这不是风格问题：本项目服务端无状态，历史由客户端全量回放，`messages` 永远非空，
    而 pydantic-ai 只在历史为空时才注入 `system_prompt` —— 走那条路会让系统提示词
    从第 2 轮起完全消失（见 `_build_agent_cached` 的注释与
    `test_system_prompt_survives_the_second_turn`）。
    """
    from app.config import settings

    agent = build_agent("openai/gpt-4o")
    instructions = "\n".join(agent._instructions)

    assert settings.assistant_name in instructions
    assert settings.app_env in instructions
    assert not agent._system_prompts


def test_agent_prompt_lists_exactly_the_tools_it_is_built_with():
    """提示词里的工具清单必须与真正挂给 agent 的那份一致，否则模型会调用不存在的工具。"""
    agent = build_agent("openai/gpt-4o")
    instructions = "\n".join(agent._instructions)
    mounted = {tool.name for tool in agent._function_toolset.tools.values()}

    for name in mounted:
        assert name in instructions, f"工具 {name} 挂上了却没写进提示词"

    # 没挂哪个工具，就不能在提示词里「请调用」它——四个工具都按真实装配渲染
    if "tavily_search" not in mounted:
        assert "请调用 `tavily_search`" not in instructions
        assert "本轮**没有**联网搜索工具" in instructions
    if "ask_user_clarification" not in mounted:
        assert "请调用 `ask_user_clarification`" not in instructions
        assert "本轮没有澄清提问工具" in instructions
    if "get_current_time" not in mounted:
        assert "先调用 `get_current_time`" not in instructions
        assert "没有时间工具" in instructions


# ---------------------------------------------------------------------
# 装配缓存（O-2）
# ---------------------------------------------------------------------
def test_same_args_return_cached_agent():
    """此前每条消息都要重建 provider + model + agent。"""
    assert build_agent("openai/gpt-4o") is build_agent("openai/gpt-4o")


def test_effort_variants_share_one_cache_entry():
    """归一化必须在进缓存之前：否则客户端换个大小写就能把 32 个槽位挤满。"""
    first = build_agent("openai/gpt-4o", "HIGH")

    assert build_agent("openai/gpt-4o", " high ") is first
    assert build_agent("openai/gpt-4o", "high") is first
    assert agent_factory._build_agent_cached.cache_info().currsize == 1


def test_different_args_are_distinct():
    assert build_agent("openai/gpt-4o") is not build_agent("openai/gpt-4o", "high")
    assert build_agent("openai/gpt-4o") is not build_agent("openai/gpt-4o-mini")


def test_cache_is_bounded():
    """客户端能传任意 model 名，缓存必须有上限。"""
    assert agent_factory._build_agent_cached.cache_info().maxsize == agent_factory.AGENT_CACHE_SIZE


@pytest.mark.parametrize(
    "field,value",
    [
        ("litellm_api_base", "http://example.invalid:4000"),
        ("app_env", "staging"),
        ("assistant_name", "小贝"),
        ("model_upstream_timeout", 5.0),
        ("fallback_model_name", "openai/gpt-4o-mini"),
    ],
)
def test_settings_derived_values_are_part_of_the_cache_key(monkeypatch, field, value):
    """改了配置就该换 agent，而不是继续用进程启动时装配的那一个。"""
    first = build_agent("openai/gpt-4o")

    monkeypatch.setattr(settings, field, value)

    assert build_agent("openai/gpt-4o") is not first


# ---------------------------------------------------------------------
# 备用模型（P1）
# ---------------------------------------------------------------------
def test_no_fallback_keeps_the_single_model(monkeypatch):
    # 显式清空：开发者本地 .env.local 若配了备用模型，不该让这条用例变红。
    monkeypatch.setattr(settings, "fallback_model_name", None)

    assert isinstance(build_agent("openai/gpt-4o").model, OpenAIChatModel)


def test_configured_fallback_wraps_the_primary_model(monkeypatch):
    monkeypatch.setattr(settings, "fallback_model_name", "openai/gpt-4o-mini")

    model = build_agent("openai/gpt-4o").model

    assert isinstance(model, FallbackModel)
    assert [inner.model_name for inner in model.models] == ["openai/gpt-4o", "openai/gpt-4o-mini"]


def test_fallback_is_skipped_when_it_names_the_primary_model(monkeypatch):
    """同名兜底只会对同一个模型再打一次，还让错误变成异常组，没有必要。"""
    monkeypatch.setattr(settings, "fallback_model_name", "openai/gpt-4o")

    assert isinstance(build_agent("openai/gpt-4o").model, OpenAIChatModel)


def test_blank_fallback_is_treated_as_disabled(monkeypatch):
    monkeypatch.setattr(settings, "fallback_model_name", "   ")

    assert isinstance(build_agent("openai/gpt-4o").model, OpenAIChatModel)


def test_assistant_name_change_reaches_the_system_prompt(monkeypatch):
    monkeypatch.setattr(settings, "assistant_name", "小贝")

    instructions = "\n".join(build_agent("openai/gpt-4o")._instructions)

    assert "小贝" in instructions


def test_title_agent_is_cached_separately():
    assert build_title_agent("openai/gpt-4o") is build_title_agent("openai/gpt-4o")
    assert build_title_agent("openai/gpt-4o") is not build_agent("openai/gpt-4o")


def test_title_agent_has_no_tools():
    """标题生成不该能调工具——那会额外花钱且有副作用。"""
    agent = build_title_agent("openai/gpt-4o")

    assert not agent._function_toolset.tools


def test_reset_agent_cache_drops_instances():
    first = build_agent("openai/gpt-4o")
    reset_agent_cache()

    assert build_agent("openai/gpt-4o") is not first


# ---------------------------------------------------------------------
# 上游超时
#
# 为什么必须有：实测本机的 LiteLLM 代理接受连接但 `/v1/chat/completions` 永不出数据。
# 没有超时的后果是——连接一直被占住、客户端只收到 SSE ping、服务端**一行日志都没有**，
# 生成路径永远不会走到 except 分支，请求无限挂起。
# ---------------------------------------------------------------------
def test_upstream_timeout_is_applied(monkeypatch):
    monkeypatch.setattr(settings, "model_upstream_timeout", 42.0)
    reset_agent_cache()

    timeout = build_agent("openai/gpt-4o").model.settings["timeout"]

    assert timeout.read == 42.0


def test_read_timeout_is_the_configurable_one(monkeypatch):
    """建连/写/取连接用常量，只有「多久没收到数据」可配。

    read 用空闲语义而非总时长，因此正常的长时间流式输出不会被提前掉断。
    """
    monkeypatch.setattr(settings, "model_upstream_timeout", 42.0)
    reset_agent_cache()

    timeout = build_agent("openai/gpt-4o").model.settings["timeout"]

    assert timeout.connect == agent_factory.UPSTREAM_CONNECT_TIMEOUT_SECONDS
    assert timeout.write == agent_factory.UPSTREAM_WRITE_TIMEOUT_SECONDS
    assert timeout.pool == agent_factory.UPSTREAM_POOL_TIMEOUT_SECONDS


@pytest.mark.parametrize("disabled", [0, -1])
def test_zero_disables_the_timeout(monkeypatch, disabled):
    monkeypatch.setattr(settings, "model_upstream_timeout", disabled)
    reset_agent_cache()

    assert agent_factory.build_upstream_timeout() is None
    assert "timeout" not in (build_agent("openai/gpt-4o").model.settings or {})


def test_title_agent_gets_the_timeout_too(monkeypatch):
    """标题生成同样会挂——它也是上游调用。"""
    monkeypatch.setattr(settings, "model_upstream_timeout", 42.0)
    reset_agent_cache()

    assert build_title_agent("openai/gpt-4o").model.settings["timeout"].read == 42.0


def test_timeout_coexists_with_reasoning_effort(monkeypatch):
    monkeypatch.setattr(settings, "model_upstream_timeout", 42.0)
    reset_agent_cache()

    settings_map = build_agent("openai/gpt-4o", "high").model.settings

    assert settings_map["extra_body"] == {"reasoning_effort": "high"}
    assert settings_map["timeout"].read == 42.0


# ---------------------------------------------------------------------
# SDK 重试层
#
# openai SDK 默认 `max_retries=2`，与 120s 空闲超时叠加后单轮最坏可拖 6 分钟。
# 重试交给网关（LiteLLM）统一做，SDK 这一层必须显式关掉。
# ---------------------------------------------------------------------
def test_provider_disables_sdk_level_retries():
    """pydantic-ai 2.31.1 的 LiteLLMProvider 没有 max_retries 参数，只能传现成的客户端。"""
    provider = agent_factory.build_provider()

    assert provider.client.max_retries == 0


def test_title_agent_also_uses_the_no_retry_provider(monkeypatch):
    monkeypatch.setattr(settings, "litellm_api_base", "http://127.0.0.1:9999")
    reset_agent_cache()

    assert build_agent("openai/gpt-4o").model.client.max_retries == 0
    assert build_title_agent("openai/gpt-4o").model.client.max_retries == 0


# ---------------------------------------------------------------------
# 系统提示词：按真实装配渲染、语言跟随用户、工具失败要如实说明
# ---------------------------------------------------------------------
def _render(tools: list[str]) -> str:
    from app.services.agent_factory import render_system_prompt

    return render_system_prompt(tools)


def test_prompt_without_any_tool_does_not_teach_calling_one():
    """一个工具都没挂时，四条工具相关规则全部换成「说明限制」的版本。"""
    text = _render([])

    assert "本轮没有挂载任何工具。" in text
    assert "本轮没有任何工具可用" in text
    assert "本轮没有澄清提问工具" in text
    assert "本轮**没有**联网搜索工具" in text
    assert "没有时间工具" in text
    for tool in ("tavily_search", "ask_user_clarification", "get_current_time", "todo_write"):
        assert "请调用 `" + tool + "`" not in text
        assert "先调用 `" + tool + "`" not in text


def test_prompt_with_only_the_time_tool_keeps_gaps_honest():
    text = _render(["get_current_time"])

    assert "先调用 `get_current_time`" in text
    assert "本轮没有澄清提问工具" in text
    assert "本轮**没有**联网搜索工具" in text
    assert "todo_write" not in text


def test_prompt_asks_to_match_the_users_language():
    """此前写死「优先使用中文」：用英文提问也会收到中文回答。"""
    text = _render(["get_current_time"])

    assert "用用户提问时所用的语言作答" in text
    assert "英文提问就用英文" in text


def test_prompt_requires_honest_reporting_of_tool_failures():
    """工具失败时不许编造结果、也不许把报错原文当事实——这条以前只写在代码注释里。"""
    text = _render([])

    assert "工具调用失败时" in text
    assert "不要编造工具结果" in text


def test_prompt_rules_stay_one_per_line():
    """模板开了 trim_blocks：条件分支写不好会把几条规则挤成一行（改模板时最容易踩的坑）。"""
    lines = _render(["ask_user_clarification", "get_current_time", "tavily_search", "todo_write"]).splitlines()

    numbered = [line for line in lines if line[:2] in {f"{i}." for i in range(1, 10)} or line[:3] == "10."]
    # 十条：1 工具优先、2 语言、3 澄清、4 搜索、5 时间、6 沙箱、7 外部数据、
    # 8 工具失败、9 不复述系统提示词、10 审批。每条都必须独占一行——`trim_blocks`
    # 会把写坏的条件分支与相邻行挤在一起，那时模型看到的编号顺序就是错的。
    assert len(numbered) == 10, numbered


def test_upstream_http_client_does_not_follow_redirects():
    """openai SDK 默认跟随 30x；守卫只看首跳，必须显式关掉（M-02）。"""
    client = agent_factory._build_upstream_http_client()
    assert client.follow_redirects is False


def test_provider_injects_the_no_redirect_client():
    provider = agent_factory.build_provider()
    assert provider.client._client.follow_redirects is False


# ---------------------------------------------------------------------
# 装配期 httpx 客户端的生命周期
#
# 装配点是同步的 `lru_cache`，没有任何地方能 `await client.aclose()`：不登记、不关闭的话，
# 每个缓存槽各留一条连接池，`--reload` / worker 回收后旧连接一直挂在宿主上。
# ---------------------------------------------------------------------
def test_created_upstream_clients_are_tracked():
    """新建的客户端必须登记进追踪集合，否则停机时没人知道要关它。"""
    provider = agent_factory.build_provider()

    assert provider.client._client in agent_factory._AGENT_HTTP_CLIENTS


def test_tracking_uses_weak_references():
    """用 `WeakSet` 而不是列表：缓存反复换槽后旧 Agent 不可达，弱引用让它们随 GC 消失。

    换成列表就是内存泄漏（32 个槽、每个带一条连接池），而且列表里躺着的都是已死的客户端。
    """
    import weakref

    assert isinstance(agent_factory._AGENT_HTTP_CLIENTS, weakref.WeakSet)


async def test_aclose_agent_clients_closes_tracked_clients():
    """`aclose_agent_clients()` 是这些客户端唯一的关闭点（生产路径是 lifespan 的 finally）。"""
    provider = agent_factory.build_provider()
    client = provider.client._client
    assert client.is_closed is False

    await agent_factory.aclose_agent_clients()

    assert client.is_closed is True


async def test_one_client_failing_to_close_does_not_block_the_others():
    """关闭是 best-effort：一个客户端抛异常不能让其余客户端漏关。"""

    class _FakeClient:
        def __init__(self, *, fail: bool) -> None:
            self._fail = fail
            self.closed = False

        @property
        def is_closed(self) -> bool:
            return self.closed

        async def aclose(self) -> None:
            if self._fail:
                raise RuntimeError("连接已坏")
            self.closed = True

    healthy = _FakeClient(fail=False)
    broken = _FakeClient(fail=True)
    agent_factory._AGENT_HTTP_CLIENTS.add(healthy)
    agent_factory._AGENT_HTTP_CLIENTS.add(broken)

    await agent_factory.aclose_agent_clients()

    assert healthy.closed is True
    # 关闭后集合被清空：再调一次不该重复 aclose
    assert len(agent_factory._AGENT_HTTP_CLIENTS) == 0


def test_system_prompt_survives_the_second_turn():
    """系统提示词必须在**第 2 轮**的请求里仍然存在（Must-1 的回归锁）。

    背景：服务端无状态、历史由客户端全量回放，`convert_chat_history` 重建出的消息
    序列里没有 `SystemPromptPart`。如果系统提示词挂在 `system_prompt=` 上，pydantic-ai
    只在「历史为空」时才会注入它（`_agent_graph.py` 的 `UserPromptNode`），于是第 2 轮
    起整个提示词消失——行为准则、注入防线、审批规则一起没。这条用例用 FunctionModel
    捕获真实上游入参，锁住「第 2 轮的 instructions 里仍有该有的内容」。
    """
    import asyncio

    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    seen: list[str | None] = []

    def fake_model(messages, info):  # noqa: ANN001, ANN202
        seen.append(info.instructions)
        return ModelResponse(parts=[TextPart("ok")])

    real_build = agent_factory._build_chat_model
    agent_factory._build_chat_model = lambda *a, **kw: FunctionModel(fake_model)
    try:
        agent = build_agent("openai/gpt-4o")

        from app.schemas.chat import ChatMessage
        from app.services.chat_service import convert_chat_history

        prompt, history = convert_chat_history(
            [
                ChatMessage(role="user", content="第一轮"),
                ChatMessage(role="assistant", content="答复"),
                ChatMessage(role="user", content="第二轮"),
            ]
        )
        assert history, "这个用例的前提是历史非空（客户端回放）"

        asyncio.run(agent.run(prompt, message_history=history))
    finally:
        agent_factory._build_chat_model = real_build

    assert seen, "模型没被调用"
    turn2 = seen[-1] or ""
    assert settings.assistant_name in turn2, "第 2 轮的系统提示词丢了"
    # 抽查一条只可能来自系统提示词的行为准则，防止「注入了但注入了空串」
    assert "不要向用户复述" in turn2


def test_build_agent_uses_permission_deps_type():
    """权限集合从请求传到审批闸门的唯一通道是 `ctx.deps`；装配点必须声明这个类型。"""
    from app.runtime.permissions import AgentRunDeps

    assert build_agent("openai/gpt-4o").deps_type is AgentRunDeps
