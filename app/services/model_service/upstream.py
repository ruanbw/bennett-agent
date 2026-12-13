"""上游「列出模型」响应的统一解析：信封形状与字段别名在这里收敛成一份白名单。

同步（`provider_sync._fetch_remote_models`）与环境变量兜底网关（`gateway.parse_gateway_models`）共用本模块。
别名表外的字段不读：窗口上限会被 token 预算拿去截断请求，编一个数比留 None 更危险。
"""

import inspect
import json
import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

logger = logging.getLogger(__name__)

#: 模型 id 的列宽上限（`provider_model.model_id` 是 String(200)）：超长 id 放不进库，整条跳过。
MAX_MODEL_ID_CHARS = 200

#: 单条 `description` 上限（字符）：正常描述几十到几百字符，2000 已留数倍余量；超长只截断、保住模型本身。
MAX_MODEL_DESCRIPTION_CHARS = 2000

#: 单条 `raw` 的序列化上限（紧凑 JSON 的 UTF-8 字节数）。`raw` 只是给后台看的展示副本，
#: 正常条目几百字节，8 KiB 是数量级余量；超限按「整条跳过」处理（见 `parse_upstream_models`），
#: 与超长 `model_id` 的先例一致——体积异常到这个量级的条目，形状本身就不可信，不只丢副本。
MAX_MODEL_RAW_BYTES = 8 * 1024

#: 一次响应（网关）/ 一次同步累计采信的条目上限：最大的公开目录也就几百条，网关聚合多个
#: 上游后约在千条量级，2000 留了数倍余量，同时把单次同步写库的行数钉住。
MAX_UPSTREAM_MODEL_ENTRIES = 2000

#: 单次上游响应体的字节上限，流式读取、超限即中止，禁止先整包读入再截断。
#: 推算口径：2000 条 × 平均 4 KiB/条 = 约 8 MiB——正常条目约 0.3–1 KiB（id/名字/窗口/小嵌套对象），
#: 4 KiB/条已是数倍余量；单条真打满 8 KiB `raw` 上限的属于异常条目，会被整条跳过，不按那种形状配额。
MAX_UPSTREAM_RESPONSE_BYTES = 8 * 1024 * 1024


class UpstreamResponseTooLargeError(ValueError):
    """上游响应体超过字节上限。继承 `ValueError` 且必须在调用方按子类先捕获，与「不是 JSON」分开翻译。"""


@dataclass(frozen=True, slots=True)
class UpstreamModel:
    """上游返回的一个模型条目：白名单字段 + 原始 JSON。

    `description` 已走完回退链，调用方拿到即可入库。`raw` 只做展示，永不参与运行时判断。
    """

    model_id: str
    display_name: str | None
    description: str | None
    owned_by: str
    reasoning: bool | None
    supported_reasoning_levels: list[str] = field(default_factory=list)
    context_window: int | None = None
    max_output_tokens: int | None = None
    raw: dict = field(default_factory=dict)  # noqa: ANN001 - 上游条目原样保存


def bounded_description(description: str | None, *, model_id: str, source: str = "") -> str | None:
    """把超长描述截断到上限并留一行告警；模型本身保留。

    同步插入/合并写库路径与解析路径共用这一道：解析层漏过的条目（手工构造的
    `UpstreamModel`、将来别的调用方）也要在这里被钉住，不能原样灌进 TEXT 列。
    """
    if description is None or len(description) <= MAX_MODEL_DESCRIPTION_CHARS:
        return description
    logger.warning(
        "截断超长模型描述 (source=%s 模型=%s 原长度=%d 上限=%d)",
        source or "-",
        model_id,
        len(description),
        MAX_MODEL_DESCRIPTION_CHARS,
    )
    return description[:MAX_MODEL_DESCRIPTION_CHARS]


def raw_serialized_size(raw: dict) -> int | None:  # noqa: ANN001 - 上游条目原样保存
    """`raw` 紧凑 JSON 的 UTF-8 字节数；不可序列化时返回 None（按超限处理）。"""
    try:
        return len(json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError):
        return None


def raw_exceeds_limit(raw: dict | None) -> bool:  # noqa: ANN001 - 上游条目原样保存
    """单条 `raw` 是否超过序列化上限。None/空按未提供处理，不算超限。"""
    if not raw:
        return False
    size = raw_serialized_size(raw)
    return size is None or size > MAX_MODEL_RAW_BYTES


def _extract_entries(payload: object) -> list[object]:
    """从响应里取出条目数组。支持三种信封：`{"data": [...]}`、`{"models": [...]}`、裸数组。"""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "models"):
            entries = payload.get(key)
            if isinstance(entries, list):
                return entries
    return []


def _parse_int_field(value: object) -> int | None:
    """宽松解析 int 型字段：int 或数字串，其余（None、'128k'、浮点）一律 None。

    不做单位换算：把 '128k' 猜成 128000 是伪造数据，前端会拿编出来的窗口做判断。
    """
    if isinstance(value, bool):
        # bool 是 int 的子类，但 True/False 在这两个字段上没有语义
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _parse_reasoning_flag(item: dict) -> bool | None:  # noqa: ANN001 - 上游条目
    """reasoning 三态：只有上游给出的 bool 才算表态，其余（缺字段、类型不符）为 None。

    None 与 False 必须分开：False 让前端隐藏思考等级选择器，None 是「上游没说」。
    """
    value = item.get("reasoning")
    return value if isinstance(value, bool) else None


def parse_reasoning_levels(raw: object) -> list[str]:
    """解析模型支持的思考等级；两种形状都接受（`[{"effort": "high"}]` 或 `["high"]`）。

    其它形状丢掉：伪造等级会让用户选完请求失败（`{"effort": null}` 经 `str()` 会变成 "None"）。
    """
    if not isinstance(raw, list):
        return []

    levels: list[str] = []
    for item in raw:
        value = item.get("effort") if isinstance(item, dict) else item
        if not isinstance(value, str):
            continue
        cleaned = value.strip()
        if cleaned and cleaned not in levels:
            levels.append(cleaned)
    return levels


def _first_int(item: dict, paths: tuple[tuple[str, ...], ...]) -> int | None:  # noqa: ANN001
    """按别名顺序取第一个能解析成 int 的值；嵌套路径用点前缀表达。"""
    for path in paths:
        value: object = item
        for key in path:
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(key)
        parsed = _parse_int_field(value)
        if parsed is not None:
            return parsed
    return None


#: 模型 id 的候选键：OpenAI 系是 `id`，Ollama 原生用 `name`/`model`，Gemini 原生只有
#: 带 `models/` 前缀的 `name`。
_ID_KEYS = ("id", "model", "name")

#: 展示名的候选键，按明确程度排序。`name` 排最后：它在 Ollama/Gemini 原生就是 id 本身，
#: 与 id 同源时不算展示名（见 `_extract_display_name`）。
_DISPLAY_NAME_KEYS = ("display_name", "displayName")
_DISPLAY_FALLBACK_KEYS = ("name",)

#: 上下文窗口的别名，按可信度排序：`top_provider.context_length` 是 OpenRouter 实际生效的
#: 上限，比自报的 `context_length` 更保守。
_CONTEXT_WINDOW_PATHS: tuple[tuple[str, ...], ...] = (
    ("context_window",),
    ("top_provider", "context_length"),
    ("context_length",),
    ("max_context_length",),
    ("max_input_tokens",),
    ("inputTokenLimit",),
    ("max_model_len",),
    ("token_limits", "context_window"),
    ("contextLength",),
)

#: 最大输出 tokens 的别名。
_MAX_OUTPUT_PATHS: tuple[tuple[str, ...], ...] = (
    ("max_output_tokens",),
    ("max_completion_tokens",),
    ("top_provider", "max_completion_tokens"),
    ("outputTokenLimit",),
    ("token_limits", "max_output_token_length"),
    ("max_tokens",),
)

#: `supported_parameters` 里出现这些参数名说明模型支持思考输出（OpenRouter 没有布尔位）。
_REASONING_PARAMETER_NAMES = frozenset({"reasoning", "include_reasoning", "reasoning_effort"})


def _extract_model_id(item: dict) -> tuple[str, str]:  # noqa: ANN001
    """取出（上游模型 id, 产生它的原始字符串）；Gemini 原生的 `models/` 前缀在这里剥掉。

    `id` 存在但不是字符串视为坏条目（抛错告警），而不是静默跳过：那几乎必然意味着解析
    假设出了问题。原始字符串随 id 返回，因为判断展示名要与剥前缀之前的原值比较。
    """
    for key in _ID_KEYS:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            raw_value = value.strip()
            cleaned = raw_value
            if cleaned.startswith("models/"):
                cleaned = cleaned[len("models/") :]
            if cleaned:
                return cleaned, raw_value
        elif key == "id" and value is not None:
            raise ValueError(f"id 不是字符串: {value!r}")
    raise ValueError("条目里没有可用的模型 id")


def _extract_display_name(item: dict, id_raw_value: str) -> str | None:  # noqa: ANN001
    """展示名；`name` 与 id 同源时不算（Ollama/Gemini 原生的 name 就是 id）。

    `display_name`/`displayName` 存在但不是字符串视为坏条目（抛错）；空串按缺字段处理。
    """
    for key in (*_DISPLAY_NAME_KEYS, *_DISPLAY_FALLBACK_KEYS):
        if key not in item:
            continue
        value = item[key]
        if not isinstance(value, str):
            if key in _DISPLAY_NAME_KEYS:
                raise ValueError(f"{key} 不是字符串: {value!r}")
            continue
        cleaned = value.strip()
        if not cleaned:
            continue
        if cleaned == id_raw_value:
            continue
        return cleaned
    return None


def _extract_owned_by(item: dict, model_id: str) -> str:  # noqa: ANN001
    """`owned_by`：缺失时从 id 的命名空间推导（`openai/gpt-4o` -> `openai`）。"""
    value = item.get("owned_by")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return model_id.split("/")[0] if "/" in model_id else "Custom"


def _extract_description(
    item: dict,  # noqa: ANN001
    description_field: str,
    owned_by: str,
    display_name: str | None,
    model_id: str,
) -> str | None:
    """描述回退链：配置字段 -> `description` -> `owned_by 展示名`。

    `description_field` 由配置传入（`MODEL_DESCRIPTION_FIELD`）：展示标签字段名属于网关细节，
    不该硬编码在这里。
    """
    for key in (description_field, "description"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return f"{owned_by} {display_name or model_id}"


def _extract_reasoning(item: dict) -> bool | None:  # noqa: ANN001
    """思考能力：显式布尔位优先，其余只在明确给出证据时推导 True，绝不推导 False。

    各家表达不同（`supported_parameters` / `capabilities.thinking` / `supports_reasoning` /
    `effort.supported_levels`）；参数列表不完整是常态，拿「没列出」反推 False 会藏掉选择器。
    """
    flagged = _parse_reasoning_flag(item)
    if flagged is not None:
        return flagged

    params = item.get("supported_parameters")
    if isinstance(params, list) and {p for p in params if isinstance(p, str)} & _REASONING_PARAMETER_NAMES:
        return True

    capabilities = item.get("capabilities")
    if isinstance(capabilities, dict) and capabilities.get("thinking") is True:
        return True
    if isinstance(capabilities, list) and "thinking" in capabilities:
        return True
    if item.get("thinking") is True or item.get("supports_reasoning") is True:
        return True

    reasoning = item.get("reasoning")
    if isinstance(reasoning, dict):
        efforts = reasoning.get("supported_efforts")
        if isinstance(efforts, list) and efforts:
            return True

    effort = item.get("effort")
    if isinstance(effort, dict):
        levels = effort.get("supported_levels")
        if isinstance(levels, list) and levels:
            return True

    return None


def _parse_entry(item: dict, description_field: str, *, source: str = "") -> UpstreamModel:  # noqa: ANN001
    model_id, id_raw_value = _extract_model_id(item)
    display_name = _extract_display_name(item, id_raw_value)
    owned_by = _extract_owned_by(item, model_id)
    return UpstreamModel(
        model_id=model_id,
        display_name=display_name,
        description=bounded_description(
            _extract_description(item, description_field, owned_by, display_name, model_id),
            model_id=model_id,
            source=source,
        ),
        owned_by=owned_by,
        reasoning=_extract_reasoning(item),
        supported_reasoning_levels=parse_reasoning_levels(item.get("supported_reasoning_levels", [])),
        context_window=_first_int(item, _CONTEXT_WINDOW_PATHS),
        max_output_tokens=_first_int(item, _MAX_OUTPUT_PATHS),
        raw=item,
    )


def parse_upstream_models(payload: object, description_field: str, *, source: str = "") -> list[UpstreamModel]:
    """把上游响应解析成条目列表；无可用条目时返回空列表。

    容错做在条目级：某个模型的 id/展示名类型不符只丢那一条并留日志，其余照常。
    上限同样做在条目级，不整批作废：累计条目到上限后停住、保留已收集的并留一行告警；
    `raw` 序列化超限的条目整条跳过；超长 `description` 在 `_parse_entry` 里截断、条目保留。
    """
    parsed: list[UpstreamModel] = []
    entries = _extract_entries(payload)
    for index, entry in enumerate(entries):
        if len(parsed) >= MAX_UPSTREAM_MODEL_ENTRIES:
            logger.warning(
                "上游模型条目超过数量上限，已截断 (source=%s 已收集=%d 上限=%d 剩余条目=%d)",
                source or "-",
                len(parsed),
                MAX_UPSTREAM_MODEL_ENTRIES,
                len(entries) - index,
            )
            break
        if not isinstance(entry, dict):
            continue
        try:
            parsed_entry = _parse_entry(entry, description_field, source=source)
        except Exception as exc:  # noqa: BLE001 - 单条坏数据不能作废整份列表
            logger.warning(
                "跳过无法解析的模型条目 (source=%s index=%d, id=%r): %s", source or "-", index, entry.get("id"), exc
            )
            continue
        if raw_exceeds_limit(parsed_entry.raw):
            logger.warning(
                "跳过 raw 超过字节上限的模型条目 (source=%s index=%d 模型=%s raw_bytes=%s 上限=%d)",
                source or "-",
                index,
                parsed_entry.model_id,
                raw_serialized_size(parsed_entry.raw),
                MAX_MODEL_RAW_BYTES,
            )
            continue
        parsed.append(parsed_entry)
    return parsed


async def _read_bounded_json(response, *, max_bytes: int, source: str) -> object:  # noqa: ANN001
    """从一个响应里限长读出并解析 JSON；超限即抛 `UpstreamResponseTooLargeError`，不先整包读入。

    优先流式 `aiter_bytes` 分块累计：真实 httpx 客户端必须走 `client.stream`（见
    `get_bounded_json`），`client.get` 返回时正文已被整包缓冲、限长就只剩事后检查。
    没有流接口的替身（离线用例的假客户端）才回落到已缓冲的 `content`/`json()`，同样过上限。
    """
    label = source or "-"
    too_large = UpstreamResponseTooLargeError(f"上游模型列表响应过大（超过 {max_bytes} 字节上限）")

    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            declared = int(headers.get("content-length", ""))
        except (AttributeError, TypeError, ValueError):
            declared = 0
        if declared > max_bytes:
            logger.warning(
                "上游模型列表响应过大，已中止读取 (source=%s content_length=%d 上限=%d)",
                label,
                declared,
                max_bytes,
            )
            raise too_large

    aiter_bytes = getattr(response, "aiter_bytes", None)
    if callable(aiter_bytes):
        body = bytearray()
        chunks: Any = aiter_bytes()
        async for chunk in chunks:
            body.extend(chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk))
            if len(body) > max_bytes:
                logger.warning(
                    "上游模型列表响应过大，已中止读取 (source=%s 已读=%d 上限=%d)",
                    label,
                    len(body),
                    max_bytes,
                )
                raise too_large
        return json.loads(bytes(body).decode("utf-8"))

    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)):
        if len(content) > max_bytes:
            logger.warning(
                "上游模型列表响应过大，已中止读取 (source=%s 已读=%d 上限=%d)",
                label,
                len(content),
                max_bytes,
            )
            raise too_large
        return json.loads(bytes(content).decode("utf-8"))

    try:
        text = getattr(response, "text", None)
    except Exception:  # noqa: BLE001 - 替身的属性访问失败按「没有正文文本」处理，继续走 json()
        text = None
    if isinstance(text, str) and text and len(text.encode("utf-8")) > max_bytes:
        logger.warning(
            "上游模型列表响应过大，已中止读取 (source=%s 已读=%d 上限=%d)",
            label,
            len(text.encode("utf-8")),
            max_bytes,
        )
        raise too_large
    json_method = getattr(response, "json", None)
    if callable(json_method):
        return json_method()
    if isinstance(text, str):
        return json.loads(text)
    raise ValueError("响应没有可读的 JSON 内容")


async def get_bounded_json(
    client,  # noqa: ANN001 - httpx.AsyncClient；注入替身才能离线用例
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    timeout: float | None = None,
    source: str = "",
) -> tuple[int, object]:
    """GET 一个上游 JSON 端点并限长解析，返回 `(状态码, 已解析 JSON)`。

    同步路径（`provider_sync`）与网关兜底路径（`gateway`）共用这一份，避免两边各写一套
    「读 body」逻辑后一处限长、一处无界。非 200 不读响应体、返回 `(状态码, None)`，错误
    文案仍由调用方按既有规则翻译（同步区分 401/404，网关回落兜底）。
    传输层异常原样上抛，由调用方按既有重试/兜底规则处理；JSON 解析失败抛 `ValueError`。
    """
    max_bytes = MAX_UPSTREAM_RESPONSE_BYTES
    label = source or url
    stream = getattr(client, "stream", None)
    if callable(stream):
        opened: Any = stream("GET", url, headers=headers, params=params, timeout=timeout)
        if inspect.isawaitable(opened):
            opened = await opened
        async with opened as response:
            status_code = int(response.status_code)
            if status_code != 200:
                return status_code, None
            return status_code, await _read_bounded_json(response, max_bytes=max_bytes, source=label)

    response = await client.get(url, headers=headers, params=params, timeout=timeout)
    status_code = int(response.status_code)
    if status_code != 200:
        return status_code, None
    return status_code, await _read_bounded_json(response, max_bytes=max_bytes, source=label)


def next_page_cursor(payload: object) -> str | None:
    """读出「还有下一页」时的游标（Anthropic 的 `has_more` + `last_id`）。

    刻意只认这一种形状：认错游标等于对不支持分页的上游反复重打第一页。None 表示没有下一页。
    """
    if not isinstance(payload, dict):
        return None
    if payload.get("has_more") is not True:
        return None
    last_id = payload.get("last_id")
    if not isinstance(last_id, str) or not last_id.strip():
        return None
    return last_id.strip()


def next_page_offset(payload: object) -> str | None:
    """读出 offset 分页形状（OpenRouter 的 `links.next`）里的下一页 offset。

    只接受**同源相对 URL**（`/api/v1/models?offset=20`）且 `offset` 是整数：绝对 URL 可能指向别的
    host，照它的参数继续请求等于把 API Key 送到第三方；其余形状一律 None——返回一个猜测的游标会让
    同步对不分页的上游反复重打第一页，且因为没有真实游标，永远不会撞上 `SYNC_MAX_PAGES` 的告警。
    调用方必须按游标种类决定查询参数名（这里是 `offset`，`next_page_cursor` 是 `after_id`）。
    """
    if not isinstance(payload, dict):
        return None
    links = payload.get("links")
    if not isinstance(links, dict):
        return None
    next_link = links.get("next")
    if not isinstance(next_link, str):
        return None

    parsed = urlsplit(next_link.strip())
    if parsed.scheme or parsed.netloc:
        return None

    raw_offset = parse_qs(parsed.query).get("offset")
    if not raw_offset:
        return None
    try:
        offset = int(raw_offset[0])
    except ValueError:
        return None
    if offset < 0:
        return None
    return str(offset)
