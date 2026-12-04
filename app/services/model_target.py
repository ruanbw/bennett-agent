"""一次模型调用的解析结果：上游是谁、用哪套凭据、路由键是什么。
放这里是为了避开 `model_service` ↔ `agent_factory` 的循环导入；`key` 是对外路由键 `{slug}/{model_id}`。
"""

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ModelTarget:
    """已解析的模型调用目标。

    `auth_style` / `extra_headers` 必须带上：不带就只能靠 `Authorization: Bearer` 这一种鉴权，
    而 Azure（`api-key`）、Anthropic（`x-api-key`）、Gemini（`x-goog-api-key`）配好了也是 401。
    两者都取不可变类型（`tuple` 而非 `dict`）：`ModelTarget` 进 `lru_cache` 的键，可哈希才能缓存。
    """

    key: str
    upstream_model: str
    provider_name: str
    base_url: str
    api_key: str | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    reasoning: bool | None = None
    fallback: "ModelTarget | None" = None
    #: API Key 放进哪个请求头：bearer / none / x-api-key / x-goog-api-key / api-key。
    auth_style: str = "bearer"
    #: 随请求固定携带的头（如 Anthropic 的 `anthropic-version`），已排序的 `(名, 值)` 元组。
    extra_headers: tuple[tuple[str, str], ...] = ()


def build_auth_headers(
    api_key: str | None,
    auth_style: str = "bearer",
    extra_headers: Mapping[str, str] | tuple[tuple[str, str], ...] = (),
) -> dict[str, str]:
    """组装出站请求头：固定头在前，API Key 按 `auth_style` 放进对应位置。

    放在这里（而不是留在 `model_service.provider_sync`）是因为有两条出站链路：同步模型列表
    （`provider_sync`）与对话（`agent_factory.build_provider`）。两边各写一份的结果就是
    「测试连接通过、对话 401」——鉴权头对不对必须只有一处定义。
    `auth_style="none"` 表示这个网关不收凭据：即使库里误存了 key 也不能发出去。
    """
    headers = {str(key): str(value) for key, value in dict(extra_headers).items()}
    if api_key and auth_style != "none":
        if auth_style == "x-api-key":
            headers["x-api-key"] = api_key
        elif auth_style == "x-goog-api-key":
            headers["x-goog-api-key"] = api_key
        elif auth_style == "api-key":
            # Azure OpenAI：不收 `Authorization: Bearer`，头名就是 `api-key`
            headers["api-key"] = api_key
        else:
            headers["Authorization"] = f"Bearer {api_key}"
    return headers
