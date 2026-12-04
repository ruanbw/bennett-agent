"""出站地址守卫（提供商侧的门面）。

判定逻辑在 `app/services/network_guard.py`：它是叶子模块，MCP 这类不该拉进 litellm 的调用方
直接用它。本模块只做两件事，保持提供商侧的历史语义不变：

1. 把 `UnsafeOutboundTargetError` 翻译成 `ProviderFetchError`——管理接口按它映射 400/502；
2. 明文 http 传输 API Key 的告警（只对提供商成立，MCP 没有 API Key 这回事）。

**新增出站路径时不要只抄这里**：调用 `network_guard.reject_unsafe_target` 即可，判定只有一份。
"""

import logging
from urllib.parse import urlsplit

from app.services.model_service.errors import ProviderFetchError
from app.services.network_guard import (
    CLOUD_METADATA_ADDRESSES,
    UnsafeOutboundTargetError,
    _is_internal_address,
    _is_metadata_range,
    reject_unsafe_target,
    resolve_addresses,
)

logger = logging.getLogger(__name__)

__all__ = ["CLOUD_METADATA_ADDRESSES", "_is_metadata_range", "reject_private_target"]


async def reject_private_target(base_url: str) -> None:
    """出站前检查目标地址，命中则抛 `ProviderFetchError`。

    消息是给管理员看的：只回地址类别，不回上游响应原文（那里可能带内网拓扑）。
    """
    try:
        await reject_unsafe_target(base_url)
    except UnsafeOutboundTargetError as exc:
        raise ProviderFetchError(str(exc)) from exc


async def _warn_plaintext_key_over_public_http(
    base_url: str,
    *,
    provider_name: str,
    has_api_key: bool,
) -> None:
    """`http://` 且主机解析为公网地址时，提示 API Key 会以明文经过公网。

    只告警不拒绝；只要有一个解析结果是内网就不下结论——管理员可能在 VPN 后面。

    解析失败（`UnsafeOutboundTargetError` 族，含 `OutboundResolutionError`）在这里必须
    直接 return：这个函数的产出只有一条日志，它判断不了「是不是公网」不代表提供商不能用。
    让「没法下结论」把提供商创建整个拦掉是另一种错误——真正的拒绝发生在
    `reject_private_target`（建/改提供商、每次出站都会调），一处守卫拦一次就够了。
    """
    if not has_api_key:
        return

    parsed = urlsplit(base_url)
    if parsed.scheme != "http" or not parsed.hostname:
        return

    try:
        addresses = await resolve_addresses(parsed.hostname)
    except UnsafeOutboundTargetError:
        # 解析失败/无结果：告警判定拿不到结论，交给 reject_private_target 那条路径拒绝。
        logger.debug("明文 http 告警跳过：无法解析主机名 (host=%s)", parsed.hostname)
        return
    if any(_is_internal_address(address) for address in addresses):
        return

    logger.warning(
        "提供商 %s 的 Base URL 使用明文 http 且指向公网地址 %s，API Key 将以明文经过公网传输；建议改用 https",
        provider_name,
        parsed.hostname,
    )
