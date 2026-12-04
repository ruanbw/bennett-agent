"""统一工具注册中心与导出列表：集中编目（分类、风险等级、标签）、超时与按环境裁剪。

装配层，import 期不注册任何工具：`get_registry()` 首次调用才把实现拉起来——否则服务层与测试
只要碰到 `app.tools` 的任一子模块，就顺带把沙箱与 Tavily 的实现栈装进内存。
工具级超时是外层防线，必须大于工具内部最坏耗时：pydantic-ai 的 `anyio.fail_after` 先触发时
抛 `ModelRetry`，工具里写的错误文案全部不可达。数字只在 `app/tools/tavily_search.py` 派生。
"""

import importlib
from typing import Any

from app.runtime.guard import (
    ESCALATE_AFTER_FAILURES,
    TOOL_FAILURE_RESULT,
    ToolErrorIsolation,
    collect_tool_failures,
    failure_result_message,
)
from app.runtime.permissions import Permission
from app.runtime.tool_registry import (
    ManagedTool,
    RiskLevel,
    ToolCategory,
    ToolRegistry,
)
from app.services.sandbox.base import DEFAULT_EXEC_TIMEOUT_S, MAX_EXEC_TIMEOUT_S

# `app.tools.registry` 既是垫片模块、又是包级单例的旧导出名：导入子模块会把同名包属性换成模块
# （原实现靠「先 import 子模块、再用模块级赋值覆盖」避开），这里复现同样的覆盖顺序。
importlib.import_module("app.tools.registry")
globals().pop("registry", None)

#: 沙箱工具的外层防线超时，必须严格大于工具内部能等的最长时间（`MAX_EXEC_TIMEOUT_S` 是
#: 模型能调的 `timeout_s` 上限，另加建机与传输余量）：pydantic-ai 的超时抛成 `ModelRetry`，
#: 先于内部收尾触发时工具里的中文建议就全不可达。
#: 另一端同样有约束：它必须**小于** `chat_service.TOTAL_STREAM_BUDGET_SECONDS`（600s），
#: 否则整轮预算会先中止，外层防线永远等不到——那时模型看到的是「生成超时」，工具里写的
#: 超时文案一句都到不了。两条边界都有用例钉住（`tests/test_sandbox_provider.py`）。
SANDBOX_TOOL_TIMEOUT_SECONDS = MAX_EXEC_TIMEOUT_S + 60.0

#: `sandbox_reset` 的外层防线超时。销毁内部比一次 exec 多一整步：先量体积，再打包（`tar` 那条
#: 命令自己就等 `DEFAULT_EXEC_TIMEOUT_S`），然后把压缩包读回来上传（`app/services/sandbox/artifacts.py`）。
#: 外层超时短于它时取消会打在 `destroy` 中间：`finish_reset` / `mark_failed` 都不执行，租约停在
#: `destroying`（`lease.py` 自称「最容易永久泄漏机器的中间态」），而用户看到的是一次**成功**的
#: 销毁被报成超时。所以取「exec 工具那一份（已含建机与传输余量）+ 一整个打包预算」。
#: 上界仍是 `chat_service.TOTAL_STREAM_BUDGET_SECONDS`（600s）：更长时整轮预算先中止，防线等不到。
SANDBOX_RESET_TOOL_TIMEOUT_SECONDS = SANDBOX_TOOL_TIMEOUT_SECONDS + DEFAULT_EXEC_TIMEOUT_S

#: 旧导出名 → 注册表里的工具名。工具对象随注册表惰性产生，只能经 `__getattr__` 取。
_TOOL_EXPORTS: dict[str, str] = {
    "clarification_tool": "ask_user_clarification",
    "current_time_tool": "get_current_time",
    "todo_tool": "todo_write",
    "tavily_tool": "tavily_search",
    "sandbox_exec_tool": "sandbox_exec",
    "sandbox_write_file_tool": "sandbox_write_file",
    "sandbox_read_file_tool": "sandbox_read_file",
    "sandbox_reset_tool": "sandbox_reset",
}

#: 原样导出的底层实现（测试与老代码直接调本体，不走工具包装）：导出名 → 所在模块。
_RAW_FUNCTION_MODULES: dict[str, str] = {
    "ask_user_clarification": "app.tools.ask_user_clarification",
    "get_current_time": "app.tools.current_time",
    "todo_write": "app.tools.todo",
    "tavily_search": "app.tools.tavily_search",
    "sandbox_exec": "app.tools.sandbox",
    "sandbox_write_file": "app.tools.sandbox",
    "sandbox_read_file": "app.tools.sandbox",
    "sandbox_reset": "app.tools.sandbox",
}

#: 全局工具注册中心单例，`get_registry()` 首次调用时装配
_REGISTRY: ToolRegistry | None = None


def _register_all(registry: ToolRegistry) -> None:
    """把全部工具注册进 `registry`。元数据只在这一次编目，装配与能力探针都读它。"""
    from app.config import is_usable_api_key, settings
    from app.services.sandbox import is_sandbox_enabled
    from app.tools.ask_user_clarification import ask_user_clarification as _raw_ask_clarification
    from app.tools.current_time import get_current_time as _raw_get_current_time
    from app.tools.sandbox import (
        sandbox_exec as _raw_sandbox_exec,
    )
    from app.tools.sandbox import (
        sandbox_read_file as _raw_sandbox_read_file,
    )
    from app.tools.sandbox import (
        sandbox_reset as _raw_sandbox_reset,
    )
    from app.tools.sandbox import (
        sandbox_write_file as _raw_sandbox_write_file,
    )
    from app.tools.tavily_search import (
        TAVILY_TOOL_TIMEOUT_SECONDS,
    )
    from app.tools.tavily_search import (
        tavily_search as _raw_tavily_search,
    )
    from app.tools.todo import todo_write as _raw_todo_write

    registry.register(
        category=ToolCategory.INTERACTION,
        risk_level=RiskLevel.INTERACTIVE,
        permissions=[],
        tags=["interaction", "clarification"],
        description=(
            "当用户意图模糊、缺少必要关键信息、存在多种理解路径或分支选择时，向用户发起澄清提问。"
            "前端将以交互弹窗/选项卡片的形式展示给用户，供用户快速点击选择答案或手动输入自定义内容。"
        ),
        # 交互式工具无需配置硬超时，等待用户确认输入
        timeout=None,
        enabled_checker=None,
    )(_raw_ask_clarification)

    registry.register(
        category=ToolCategory.SYSTEM,
        risk_level=RiskLevel.READ_ONLY,
        permissions=[],
        tags=["time", "clock"],
        description=(
            "获取当前的日期、时间与星期，并附带时区与 UTC 时间。"
            "当问题涉及「今天」「现在」「今年」「最近」「还有几天」等与当前时间相关的内容时调用。"
        ),
        # 纯本地计算，没有外部依赖，也不存在慢调用，因此不需要超时与启用开关。
        timeout=None,
        enabled_checker=None,
    )(_raw_get_current_time)

    registry.register(
        category=ToolCategory.SYSTEM,
        risk_level=RiskLevel.READ_ONLY,
        permissions=[],
        tags=["planning", "todo", "task"],
        description=(
            "维护当前任务清单（整表替换）：每次传入完整清单，传空数组表示清空。"
            "把多步工作拆成可跟踪的待办，开始一项时标 in_progress，完成后标 completed；"
            "同一时间最多一项进行中。简单的一步任务不要为了走流程而建清单。"
        ),
        # 只校验并渲染模型自己提交的清单，没有外部副作用，也不读写服务端状态：
        # 清单以对话历史为载体。标成 SAFE_WRITE 会让每次更新计划都弹审批，规划工具就不可用了。
        timeout=None,
        enabled_checker=None,
    )(_raw_todo_write)

    registry.register(
        category=ToolCategory.SEARCH,
        risk_level=RiskLevel.READ_ONLY,
        permissions=[Permission.NETWORK.value],
        tags=["search", "web"],
        description="使用 Tavily 搜索引擎在互联网上实时搜索最新信息、新闻、网页资料等。",
        timeout=TAVILY_TOOL_TIMEOUT_SECONDS,
        enabled_checker=lambda: is_usable_api_key(settings.tavily_api_key),
    )(_raw_tavily_search)

    # ---------------------------------------------------------------------
    # 沙箱：四个工具，签名里没有任何 id。
    # 分级按「能不能撤销」而非「有多危险」（见 `app/runtime/approval.py`）：身份由作用域在构造上
    # 保证（`app/runtime/scopes.py`），所以这里不存在「谁能跑」的问题。
    # `sandbox_exec` / `sandbox_write_file` 是 `SAFE_WRITE` 而不是 `READ_ONLY`：`READ_ONLY` 的定义是
    # 「只读操作，无外部副作用」，而一条任意 shell 命令能删文件、能联网外带、能改工作目录之外的东西
    # ——标成只读等于给唯一的执行闸门喂一条假事实，将来任何「按等级限流 / 按等级强制审计」的策略
    # 都会把它当只读放过去。代价是这两类调用会先问一次用户（审批框），这正是「不可撤销」的分界线。
    # `sandbox_read_file` 保持 `READ_ONLY`：它真的只读。
    # ---------------------------------------------------------------------

    registry.register(
        category=ToolCategory.DATA,
        risk_level=RiskLevel.SAFE_WRITE,
        permissions=[Permission.EXECUTE.value],
        tags=["sandbox", "code", "compute"],
        description=(
            "在用户自己的执行环境（同一用户跨会话共用一台机器）里跑一条 shell 命令，返回退出码与输出。"
            "适用于：跑 Python/脚本、"
            "处理数据与文件、安装依赖、运行测试、查看文件内容。"
            "环境是持久的（同一会话内文件和已装的包都在），但没有持久 shell 会话："
            "每次都是新进程，`cd` 与 `export` 不会留到下一次，请用绝对路径或 `命令 && 命令` 串起来。"
        ),
        timeout=SANDBOX_TOOL_TIMEOUT_SECONDS,
        enabled_checker=is_sandbox_enabled,
    )(_raw_sandbox_exec)

    registry.register(
        category=ToolCategory.DATA,
        risk_level=RiskLevel.SAFE_WRITE,
        permissions=[Permission.WRITE.value],
        tags=["sandbox", "files"],
        description=(
            "把文本内容写入用户执行环境里的文件（父目录会自动创建；同一用户的其它会话也能看到）。"
            "适合把脚本、配置或用户给的数据落成文件，再用 sandbox_exec 跑它。路径必须是以 "
            "/home/sandbox/workspace 开头的绝对路径。"
        ),
        # 与 exec 同口径：这个工具内部也要 `ensure_for_scope` → 建机，冷启动拉镜像可能远超 60s。
        # 外层超时短于建机时间时，取消会打在 `create` 中间——机器可能已经建出来了，而租约停在
        # `provisioning`（`lease.py` 里最难回收的那个中间态），于是留下一台没人认领的孤儿机器。
        # 所以用含建机与传输余量的 `SANDBOX_TOOL_TIMEOUT_SECONDS`，不写一个看起来更快的 60。
        timeout=SANDBOX_TOOL_TIMEOUT_SECONDS,
        enabled_checker=is_sandbox_enabled,
    )(_raw_sandbox_write_file)

    registry.register(
        category=ToolCategory.DATA,
        risk_level=RiskLevel.READ_ONLY,
        permissions=[Permission.READ.value],
        tags=["sandbox", "files"],
        description=(
            "读取用户执行环境里的文件内容（超过 max_bytes 会报错而不是截断——"
            "截断的二进制或 JSON 会让你在坏文件上继续推理）。大文件请用 sandbox_exec 配合 "
            "head/tail/grep 分段看。"
        ),
        # 同上：读文件也要先建机（`ensure_for_scope`）。60s 会把一次冷启动的读文件报成超时，
        # 并且取消打在 `create` 中间时留下孤儿机器。
        timeout=SANDBOX_TOOL_TIMEOUT_SECONDS,
        enabled_checker=is_sandbox_enabled,
    )(_raw_sandbox_read_file)

    registry.register(
        category=ToolCategory.DATA,
        risk_level=RiskLevel.SAFE_WRITE,
        permissions=[Permission.MANAGE.value],
        tags=["sandbox", "reset"],
        description=(
            "重置用户的执行环境：销毁现有机器，下次执行时会重新创建一个干净的。"
            "注意这台机器是同一用户跨会话共用的，重置会影响该用户的所有会话。"
            "只在环境已经被弄乱、或用户明确要求从头开始时使用——已安装的依赖与工作目录里的文件都会丢。"
        ),
        timeout=SANDBOX_RESET_TOOL_TIMEOUT_SECONDS,
        enabled_checker=is_sandbox_enabled,
    )(_raw_sandbox_reset)


def get_registry() -> ToolRegistry:
    """取全局注册表单例；首次调用才注册工具（import 期注册会把整条实现栈拉进每个服务）。"""
    global _REGISTRY
    if _REGISTRY is None:
        registry = ToolRegistry()
        _register_all(registry)
        _REGISTRY = registry
    return _REGISTRY


def set_registry_for_tests(registry: ToolRegistry | None) -> None:
    """替换/清空注册表单例。只给测试用（`None` 还原成「下次调用重新注册」）。"""
    global _REGISTRY
    _REGISTRY = registry


def reset_registry() -> None:
    """丢弃当前注册表，下次 `get_registry()` 重新编目（进程内改过配置之后用）。"""
    set_registry_for_tests(None)


def build_tools() -> list[ManagedTool]:
    """按当前配置装配要挂给 Agent 的 PydanticAI 工具列表。

    `tavily_search` 无 key 就不挂（否则只会白占一轮 token），其余始终可用：clarification 是交互协议
    的一部分，`get_current_time` 纯本地。每次调用都重新判断配置，调用方须把结果纳入缓存键。
    """
    return get_registry().build_tools()


def __getattr__(name: str) -> Any:
    """旧导出名一律懒加载：工具对象与底层实现都等到真正取值时才 import。"""
    if name == "registry":
        return get_registry()
    if name == "ALL_TOOLS":
        return get_registry().all_tools()
    if name in _TOOL_EXPORTS:
        return get_registry().get(_TOOL_EXPORTS[name])
    module_name = _RAW_FUNCTION_MODULES.get(name)
    if module_name is not None:
        return getattr(importlib.import_module(module_name), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# pyright: reportUnsupportedDunderAll=false
# __all__ 里全部旧导出名都由模块级 `__getattr__` 惰性供给（见上：工具对象随注册表惰性产生），
# 静态分析看不见它们；改成显式赋值等于放弃惰性加载，不值。
__all__ = [
    "ALL_TOOLS",
    "ManagedTool",
    "RiskLevel",
    "ESCALATE_AFTER_FAILURES",
    "TOOL_FAILURE_RESULT",
    "collect_tool_failures",
    "failure_result_message",
    "ToolCategory",
    "ToolErrorIsolation",
    "ToolRegistry",
    "ask_user_clarification",
    "build_tools",
    "clarification_tool",
    "current_time_tool",
    "get_current_time",
    "get_registry",
    "reset_registry",
    "sandbox_exec",
    "sandbox_exec_tool",
    "sandbox_read_file",
    "sandbox_read_file_tool",
    "sandbox_reset",
    "sandbox_reset_tool",
    "sandbox_write_file",
    "sandbox_write_file_tool",
    "registry",
    "set_registry_for_tests",
    "tavily_search",
    "tavily_tool",
    "todo_tool",
    "todo_write",
]
