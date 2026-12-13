"""工具执行审计的中央接线：统一执行包装点记执行结局，审批暂缓在闸门处置。

流映射（先摸清再选点）：

- **预授权直行 / 续跑批准**在 `ApprovalGate.before_tool_execute` 定（`app/runtime/approval.py`）：
  无需审批走放行分支、`ctx.tool_call_approved is True` 走批准分支。本 capability 的
  `before_tool_execute` 排在闸门之后，读同一判据把来源写进按 `tool_call_id` 索引的
  ContextVar 暂存，`wrap_tool_execute` 再取它落行——来源以闸门的决定为准，不在这里重判风险。
- **实际执行**统一过 `cap.wrap_tool_execute` 链 → `toolset.call_tool`：内置工具走
  FunctionToolset、MCP 工具走 MCP toolset，两者同属非 output 工具、同一套钩子。
  本 capability 在装配顺序中排在 `ToolErrorIsolation` **外侧**（见 `agent_factory`），
  所以它看到的是隔离层处理后的终态：成功返回、超时被改写成的 `ToolFailed`、
  MCP/工具抛的 `ToolFailedError`、要求模型重试的 `ToolRetryError`、以及尚未被
  `on_tool_execute_error` 降级的普通异常——每种结局恰好经过这里一次，记一行。
- **本轮暂缓（deferred）**由闸门在抛 `ApprovalRequired` 前记（执行尚未发生，
  本 capability 的 `before` 那时还没被调用到），不在这里重复记。
- **续跑拒绝（denied）**在决定被消费处记（`app/services/approval_flow.py` 的
  `record_denied_tool_audits`，由聊天流在组装续跑结果后调用）：工具从不执行，
  永远到不了这一层。

规则（避免同一调用双记）：真执行的调用只在这一层记**一行**——来源（preauthorized/
approved）与结果（success/error）同行；批准决定不在续跑消费处另记一行，否则一次批准
执行会被记成两行、执行失败无从分辨是「批准行」还是「失败行」。
参数只进服务层的哈希与键名提取（见 `app/services/tool_audit.py`），这一层不碰入参值。
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextvars import ContextVar
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition

from app.runtime.approval import tool_risk_level_str
from app.runtime.permissions import AgentRunDeps

logger = logging.getLogger(__name__)


#: 本轮已定来源、待执行包装落行的调用（tool_call_id → approval_source）。
#: ContextVar 是 task-local 的；`before` 与 `wrap` 在同一调用链里先后执行，
#: 并行工具调用各持一份按 id 索引的暂存。没有收集器时（测试直调钩子）退回
#: `ctx.tool_call_approved` 现判，见 `_source_for`。
_sources: ContextVar[dict[str, str] | None] = ContextVar("tool_audit_sources", default=None)


def _stash() -> dict[str, str]:
    current = _sources.get()
    if current is None:
        current = {}
        _sources.set(current)
    return current


def _source_for(ctx: Any, call: ToolCallPart) -> str:  # noqa: ANN401 - ctx 是 RunContext 或测试替身
    """这次执行的来源：优先闸门后 `before` 暂存的决定，其次看 `ctx.tool_call_approved`。

    暂存缺失只发生在测试直调 `wrap_tool_execute`（没走 `before`）时；那时按同一判据现判，
    仍然与闸门一致（判据就一条：`tool_call_approved is True`）。
    """
    stashed = _stash().get(call.tool_call_id)
    if stashed is not None:
        return stashed
    return "approved" if getattr(ctx, "tool_call_approved", None) is True else "preauthorized"


async def _record(
    ctx: Any,  # noqa: ANN401
    *,
    call: ToolCallPart,
    tool_def: ToolDefinition,
    args: Any,  # noqa: ANN401
    result_status: str,
    started: float,
) -> None:
    """在当前作用域落一行执行审计；best-effort，失败只告警，绝不改写执行结果。

    身份从 ContextVar 作用域解析（见 `record_scoped_tool_audit`）：审计 capability 没有
    显式 user 参数，这是它与闸门共用的唯一身份通道。服务层函数本身已吞数据库异常，
    这里再包一层是防哈希/解析等意外——审计的任何失败都不能变成工具失败。
    """
    try:
        # 函数内 import：runtime 不在 import 期拉起服务层与数据库栈（与 catalog 的延迟导入同理），
        # 也让测试可以对服务层模块打桩。
        from app.services.tool_audit import record_scoped_tool_audit

        await record_scoped_tool_audit(
            tool_name=call.tool_name,
            risk_level=tool_risk_level_str(tool_def),
            approval_source=_source_for(ctx, call),
            args=args,
            result_status=result_status,
            duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
        )
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - 审计失败不取代工具的成败（见上）
        logger.warning("工具执行审计记录失败 (tool=%s)", call.tool_name, exc_info=True)


class ToolAuditCapability(AbstractCapability[AgentRunDeps]):
    """在统一执行包装点记每次真执行的结局（来源 × 成功/失败 × 耗时）。

    不替代也不改动审批闸门与异常隔离的任何行为：`before` 只暂存来源后原样放行参数，
    `wrap` 原样透传结果与异常。装配顺序必须是 `[ApprovalGate, ToolAudit, ToolErrorIsolation]`
    ——排在隔离层外侧才能看到它改写后的终态（见模块 docstring）。
    """

    async def before_tool_execute(
        self,
        ctx: RunContext[AgentRunDeps],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: Any,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        # 闸门已放行才到这里（先判据的那一层排在前面）：此刻的决定就是来源。
        _stash()[call.tool_call_id] = "approved" if ctx.tool_call_approved is True else "preauthorized"
        return args

    async def wrap_tool_execute(
        self,
        ctx: RunContext[AgentRunDeps],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: Any,  # noqa: ANN401
        handler: Any,  # noqa: ANN401 - pydantic-ai 的 WrapToolExecuteHandler
    ) -> Any:  # noqa: ANN401
        started = time.perf_counter()
        try:
            result = await handler(args)
        except asyncio.CancelledError:
            # 取消不是工具失败：不落行（与 guard 的边界一致，CancelledError 不经隔离层）。
            raise
        except Exception:
            # 隔离层已在内侧处理过的终态原样穿过这里（ToolFailed / ToolFailedError /
            # ToolRetryError / 未降级的普通异常），都是「这次执行没成」；记 error 后原样上抛，
            # 让外层（tool_manager 的 on_tool_execute_error 与失败结果组装）按原语义收尾。
            await _record(ctx, call=call, tool_def=tool_def, args=args, result_status="error", started=started)
            raise
        else:
            await _record(ctx, call=call, tool_def=tool_def, args=args, result_status="success", started=started)
        finally:
            _stash().pop(call.tool_call_id, None)
        return result


__all__ = ["ToolAuditCapability"]
