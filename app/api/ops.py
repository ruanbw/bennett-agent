"""运维端点：健康检查与指标导出；指标端点免登录但默认关闭（`METRICS_ENABLED=false`）。
`/health` 是存活（不碰 DB/上游，失败就该重启），`/health/ready` 是就绪，只把
`READINESS_REQUIRED_DEPENDENCIES`（默认 database）的失败判 503，其余降级为 `degraded`。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Response, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import text

from app.config import settings
from app.db import audit_provider_key_decryption, engine
from app.services.metrics import METRICS_SERIES_DROPPED_TOTAL, metrics
from app.services.redis_client import redis_health_detail
from app.services.storage import StorageNotConfigured, get_object_store

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ops"])

#: 每一项就绪检查的预算（秒）。四项**并发**跑，所以探针最坏也就在这个量级；
#: 串行的话最坏是四项相加，探针自己的 `timeoutSeconds`（通常 3~5s）会先到，
#: 于是「依赖真挂了」与「探针跑不完」在监控上无法区分。
READY_CHECK_TIMEOUT_SECONDS = 2.0

#: 兼容旧名字（文档与外部脚本引用过）。语义已从「数据库超时」扩成「每项超时」。
READY_DB_TIMEOUT_SECONDS = READY_CHECK_TIMEOUT_SECONDS

#: `required` 判定里算「通过」的状态。`disabled` 必须算通过：那一项本来就没启用
#: （例如没开沙箱时的对象存储），把它当成失败会让整站永久 503，而响应体里写着
#: `disabled`——看起来像「没启用」，不像故障。
_REQUIRED_PASSING = frozenset({"ok", "disabled"})


@router.get(
    "/health",
    summary="存活探针（不触碰数据库与上游）",
    include_in_schema=False,
)
async def health() -> dict[str, object]:
    """进程是否还能处理请求（不查任何依赖）。
    真去 ping 数据库会让 liveness 在数据库抖动时触发重启，而重启解决不了它、只会丢掉在途请求；
    就绪判定看 `/health/ready`。
    """
    from app.version import APP_VERSION

    return {"status": "ok", "version": APP_VERSION}


def required_dependencies() -> frozenset[str]:
    """本次部署把哪些依赖视为必需。
    未知名字忽略并告警：写错一个词不该让启动失败，也不能静默当成「不用检查」——那会让该摘流的实例继续接流量。
    """
    known = {"database", "redis", "storage", "provider_keys"}
    raw = (settings.readiness_required_dependencies or "").split(",")
    items = {item.strip().lower() for item in raw if item.strip()}
    unknown = items - known
    if unknown:
        logger.warning("READINESS_REQUIRED_DEPENDENCIES 含未知项，已忽略: %s", ", ".join(sorted(unknown)))
    return frozenset(items & known)


@router.get(
    "/health/ready",
    summary="就绪探针（数据库 / Redis / 对象存储）",
    include_in_schema=False,
)
async def health_ready(response: Response) -> dict[str, object]:
    """逐项探测依赖，按配置决定是否把实例摘出负载均衡。
    不检查上游模型：模型挂了不该摘掉整个实例（那样连历史会话都看不了）；必需依赖失败返回 503，
    非必需失败只降级为 `degraded`（仍 200），理由见模块 docstring。
    """
    required = required_dependencies()

    # 四项并发：串行时最坏耗时是相加，而对象存储的 `head_bucket` 读超时是 60s×3 次重试，
    # 能把探针拖到分钟级——编排器只会看到「探针超时」，看不出是存储慢。
    names = ("database", "redis", "storage", "provider_keys")
    results = await asyncio.gather(
        _bounded("database", _database_health),
        _bounded("redis", lambda: redis_health_detail(timeout=READY_CHECK_TIMEOUT_SECONDS)),
        _bounded("storage", _storage_health),
        _bounded("provider_keys", _provider_keys_health),
    )
    checks: dict[str, dict[str, object]] = dict(zip(names, results, strict=True))
    failed_required = [name for name in required if str(checks[name].get("status")) not in _REQUIRED_PASSING]
    if failed_required:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        overall = "not_ready"
    elif any(str(check.get("status")) not in {"ok", "disabled"} for check in checks.values()):
        overall = "degraded"
    else:
        overall = "ready"

    return {"status": overall, "required": sorted(required), **checks}


async def _bounded(
    name: str,
    check: Callable[[], Awaitable[dict[str, object]]],
) -> dict[str, object]:
    """在预算内跑一项检查，并把任何失败收敛成一条结果（探针不该抛给编排器）。

    超时记 `unavailable` 而不是「健康」：那是「这次没答上来」，不是「这项没问题」。
    用 `wait_for` 而不是 `asyncio.timeout`：后者是 3.11 才有的，本项目最低支持 3.10。
    """
    try:
        return await asyncio.wait_for(check(), timeout=READY_CHECK_TIMEOUT_SECONDS)
    except (TimeoutError, asyncio.TimeoutError):
        logger.warning("readiness 检查超时（%s 在 %.1fs 内无响应）", name, READY_CHECK_TIMEOUT_SECONDS)
        return {"status": "unavailable", "reason": "timeout"}
    except Exception:  # noqa: BLE001 - 任何故障都归成「这项不可用」
        logger.warning("readiness 检查失败：%s 不可用", name, exc_info=True)
        return {"status": "unavailable", "reason": "unavailable"}


async def _database_health() -> dict[str, object]:
    """`SELECT 1`：只验「连得上、能执行」，不查业务表。"""
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))
    return {"status": "ok"}


async def _provider_keys_health() -> dict[str, object]:
    """提供商的 API Key 是否都还能解密：换过 `AUTH_SECRET` 后只表现为「上游 401 + 后台显示未设置」。
    不参与 `required` 判定：它只影响对话，算成不健康会让「只有模型调用失败」的实例被整体摘流。
    """
    try:
        broken = await audit_provider_key_decryption()
    except Exception:  # noqa: BLE001 - 探针不该把异常抛给编排器
        logger.warning("readiness 检查失败：API Key 解密自检异常", exc_info=True)
        return {"status": "unknown", "reason": "error"}
    if broken:
        # 只报数量，不报主键：这个端点免登录（编排器探针不带凭据），而提供商 id 是库里的
        # 主键——原样回显等于给匿名访客一份可枚举的内部对象清单。具体是哪几条只进启动日志
        # （`server._warn_if_provider_keys_are_undecryptable`，只有运维看得到）。
        return {"status": "degraded", "reason": "undecryptable", "providers_undecryptable": len(broken)}
    return {"status": "ok"}


async def _storage_health() -> dict[str, object]:
    """对象存储探测（服务沙箱产物导出）。未开沙箱时显式报告 `disabled`，而不是假装 ok。"""
    if not settings.sandbox_enabled:
        return {"status": "disabled"}
    try:
        ok, reason = await get_object_store().health()
    except StorageNotConfigured:
        return {"status": "unavailable", "reason": "not_configured"}
    except Exception:  # noqa: BLE001 - 探针不该把异常抛给编排器
        logger.warning("readiness 检查失败：对象存储不可用", exc_info=True)
        return {"status": "unavailable", "reason": "error"}
    return {"status": "ok"} if ok else {"status": "unavailable", "reason": reason}


@router.get(
    "/api/metrics",
    summary="进程内指标（Prometheus 文本格式）",
    response_class=PlainTextResponse,
    include_in_schema=False,
)
async def metrics_endpoint() -> Response:
    """导出计数器与延迟直方图；关闭时（`METRICS_ENABLED=false`）返回 404 而不是 403。
    免登录端点默认关闭：多开一个就多一分侦察面；404 比「存在但你不能看」泄露得更少。
    """
    if not settings.metrics_enabled:
        return Response(status_code=status.HTTP_404_NOT_FOUND)

    lines: list[str] = []
    # `# TYPE` 每个指标名只能出现一次，且必须在它的全部样本之前：同名指标有多个标签组合时，
    # 逐条样本各写一行 TYPE 会让 Prometheus 直接判整份 exposition 无效（dup TYPE）。
    # `snapshot()` 已按 name 排序，所以「name 变了」就等于「换了一个指标」。
    current_name: str | None = None
    for sample in metrics.snapshot():
        if sample.name != current_name:
            current_name = sample.name
            lines.append(f"# TYPE {sample.name} {_metric_kind(sample)}")
        lines.extend(_render_sample(sample))

    # 被丢弃的样本数直接从这里渲染，不走 `metrics.increment`：那条计数器自己也要占一条序列，
    # 满额时它连「自己被丢了」都记不下来。只输出非零项——全零的条目会让看板充满噪声。
    dropped = metrics.dropped_counts()
    if dropped:
        lines.append(f"# TYPE {METRICS_SERIES_DROPPED_TOTAL} counter")
        for metric_name, count in sorted(dropped.items()):
            lines.append(
                f'{METRICS_SERIES_DROPPED_TOTAL}{{metric="{_escape_label_value(metric_name)}"}} '
                f"{_format_float(float(count))}"
            )

    body = "\n".join(lines) + "\n" if lines else ""
    return PlainTextResponse(content=body, media_type="text/plain; version=0.0.4; charset=utf-8")


def _metric_kind(sample) -> str:  # noqa: ANN001 - MetricSample
    """指标类型：带桶的是直方图，其余是计数器（注册表里一个名字只可能是其中一种）。"""
    return "histogram" if sample.buckets is not None else "counter"


def _render_sample(sample) -> list[str]:  # noqa: ANN001 - MetricSample
    """把一条样本渲染成样本行（不含 `# TYPE`：那由调用方按指标名输出一次）。"""
    label_text = _format_labels(sample.labels)

    if sample.buckets is not None:
        lines = []
        for bound, count in sample.buckets:
            bound_text = "+Inf" if bound == float("inf") else _format_float(bound)
            lines.append(f"{sample.name}_bucket{_format_labels({**sample.labels, 'le': bound_text})} {count}")
        lines.append(f"{sample.name}_count{label_text} {sample.count}")
        lines.append(f"{sample.name}_sum{label_text} {_format_float(sample.sum_seconds)}")
        return lines

    return [f"{sample.name}{label_text} {_format_float(sample.value or 0.0)}"]


def _format_labels(labels: dict[str, str]) -> str:
    """渲染标签串；没有标签时返回空串（`name 1` 而不是 `name{} 1`）。"""
    if not labels:
        return ""
    inner = ",".join(f'{name}="{_escape_label_value(value)}"' for name, value in sorted(labels.items()))
    return "{" + inner + "}"


def _escape_label_value(value: str) -> str:
    """按 exposition 规范转义标签值里的反斜杠、引号与换行。"""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_float(value: float) -> str:
    """整数值不带小数点（`2` 而不是 `2.0`）：两种写法都合法，但读数时更干净。"""
    if value != value:  # NaN
        return "NaN"
    if value == float("inf"):
        return "+Inf"
    if value == int(value):
        return str(int(value))
    return repr(value)


__all__ = ["READY_CHECK_TIMEOUT_SECONDS", "READY_DB_TIMEOUT_SECONDS", "router"]
