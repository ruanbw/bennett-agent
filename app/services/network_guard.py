"""出站地址判定：URL 解析出来的地址能不能连。

抽成叶子模块（只依赖标准库）而不是留在 `model_service` 包里，是因为调用方不止提供商：
MCP server 也是运维手填的出站目标，而 `app/services/model_service/__init__.py` 会一路拉进
litellm / registry / provider_sync（实测首次导入 1.4 秒），工具层不该为了一次地址检查付这个代价。

判定口径（两条，与提供商那条完全一致）：

1. 元数据族（链路本地 / 未指定 / 组播 / 云厂商元数据地址）**任何配置下都拒绝**——
   它是盲 SSRF 里唯一不需要先拿到凭据的攻击面；
2. 环回 / 私有 / 保留段只在 `settings.provider_block_private_targets` 开启时拒绝：
   本机 LiteLLM 网关、自建 vLLM、本地 MCP server 常在同机或内网，默认一刀切会拦掉
   文档里的主要用法。
"""

import asyncio
import ipaddress
import logging
import socket
from urllib.parse import urlsplit

from app.config import settings

logger = logging.getLogger(__name__)


class UnsafeOutboundTargetError(RuntimeError):
    """目标地址不允许出站。消息是给运维看的，不含解析细节以外的内容。"""


#: 云厂商元数据地址。它们不都是链路本地：只靠 `is_link_local` 会漏掉 AWS IPv6 IMDS（ULA）
#: 与阿里云的 100.100.100.200（CGNAT），而默认模式下私网又是放行的。
CLOUD_METADATA_ADDRESSES: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("100.100.100.200"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)

#: 域名解析的预算（秒）。`getaddrinfo` 是唯一没有自带超时的出站调用：解析器不可达、
#: 或回退到 DNS-over-TCP 时会阻塞数秒到几十秒。而它在**每轮对话**的热点路径上
#: （`registry._build_target` 每次都调）且跑在默认线程池里——挂住既吃掉首字延迟，
#: 也会把 `min(32, cpu+4)` 个线程占满，连带堵住其它 `to_thread` 调用。
DNS_RESOLVE_TIMEOUT_SECONDS = 3.0

#: NAT64 前缀（RFC 6052 / RFC 8215）：最后 32 位是内嵌的 IPv4。
_NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


def _embedded_ipv4(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | None:
    """取出 IPv6 地址里内嵌的 IPv4（若存在）：只判外层 IPv6 会得出错误结论。
    `64:ff9b::a9fe:a9fe` 的 `is_global` 是 True，放行它等于允许访问 169.254.169.254。
    """
    if not isinstance(address, ipaddress.IPv6Address):
        return None

    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address.sixtofour is not None:
        return address.sixtofour
    if address.teredo is not None:
        # teredo 返回 (server, client)，服务端地址是实际可达的那一跳
        return address.teredo[0]

    packed = int(address)
    for network in _NAT64_NETWORKS:
        if address in network:
            return ipaddress.IPv4Address(packed & 0xFFFFFFFF)
    # IPv4-compatible ::a.b.c.d（:: 与 ::1 除外）同样按内嵌 IPv4 处理。
    if (packed >> 32) == 0 and packed not in (0, 1):
        return ipaddress.IPv4Address(packed & 0xFFFFFFFF)
    return None


def _classify_addresses(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """外层地址 + 内嵌 IPv4（若有）一起参与判定。"""
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [address]
    embedded = _embedded_ipv4(address)
    if embedded is not None:
        addresses.append(embedded)
    return addresses


def _is_metadata_range(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """元数据族：任何配置下都不接受的出站目标（链路本地 / 未指定 / 组播 / 云元数据地址）。
    内嵌 IPv4 也要拆开判，它是盲 SSRF 里唯一不需要先拿到凭据的攻击面。
    """
    for candidate in _classify_addresses(address):
        if candidate in CLOUD_METADATA_ADDRESSES:
            return True
        if candidate.is_link_local or candidate.is_unspecified or candidate.is_multicast:
            return True
    return False


def _is_internal_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """环回 / 私有 / 保留段：只在严格模式下拒绝。用 `is_global` 取反，比逐类判断更难漏。
    默认不启用：本机 LiteLLM 网关与自建 vLLM 常在内网，一刀切会拦掉文档里的主要用法。
    """
    embedded = _embedded_ipv4(address)
    if embedded is not None:
        return not embedded.is_global
    return not address.is_global


async def resolve_addresses(host: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """把主机名解析成 IP 列表；字面量 IP 直接返回，解析失败或超时返回空列表。

    不能只认字面量：十进制写法（`http://2130706433/`）在解析层等价于 127.0.0.1。

    解析失败与超时都按「无法判定」返回空列表、放行，与既有口径一致：解析不出来时连也连不上，
    在这里拒绝只会把一次解析抖动变成「所有对话都失败」——失败关闭要留给确定的内网/元数据地址，
    不留给「这次没答上来」。

    已知残余（两处，都是这一层修不了的）：一是 `wait_for` 只让**调用方**不再等，
    `getaddrinfo` 仍在线程池里跑到操作系统放弃，连续的慢解析依然会占线程；二是判定与连接
    之间仍隔着一次解析（TOCTOU），真要堵住得在传输层连到「刚才校验过的那个 IP」。
    """
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass

    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, host, None),
            timeout=DNS_RESOLVE_TIMEOUT_SECONDS,
        )
    except (TimeoutError, asyncio.TimeoutError):
        logger.warning("域名解析超时，按「无法判定」放行 (host=%s, %.1fs)", host, DNS_RESOLVE_TIMEOUT_SECONDS)
        return []
    except OSError:
        return []

    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        # 带 scope id 的 IPv6（fe80::1%en0）不是 ip_address 能直接吃的写法
        literal = str(info[4][0]).split("%", 1)[0]
        try:
            addresses.append(ipaddress.ip_address(literal))
        except ValueError:
            continue
    return addresses


async def reject_unsafe_target(base_url: str) -> None:
    """出站前检查目标地址，命中则抛 `UnsafeOutboundTargetError`。

    调用点必须覆盖全部出站路径（建/改提供商、拉模型、`_build_target` 的对话出站、MCP server），
    少一处就能被绕过。
    """
    host = urlsplit(base_url).hostname
    if not host:
        # 缺主机名/畸形地址：让 httpx 报它自己的错。
        return

    for address in await resolve_addresses(host):
        if _is_metadata_range(address):
            raise UnsafeOutboundTargetError(f"出站地址不允许指向链路本地或未指定地址（{address}）")
        if settings.provider_block_private_targets and _is_internal_address(address):
            raise UnsafeOutboundTargetError(f"出站地址不允许指向内网地址（{address}）")
