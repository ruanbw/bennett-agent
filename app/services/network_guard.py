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

第 1 条之外还有一条**不依赖判定结果**的规则：解析不出来（超时 / SERVFAIL / 空答案）也算
不安全（见 `OutboundResolutionError`）。放行「无法判定」等于让攻击者控制的域名靠一次
DNS 抖动绕过前两条。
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


class OutboundResolutionError(UnsafeOutboundTargetError):
    """解析不出目标的地址，因此无法判定它是否安全——按不安全处理（失败关闭）。

    为什么单独一个子类：判定失败的语义是「我不知道」，不是「它是内网」。调用方要把
    这两件事分开表达（换个文案、换个 HTTP 状态），但**都不能放行**。子类让
    「按不安全处理」成为默认行为（父类已经被所有调用点当作拒绝信号），同时保留
    区分能力——只 `except UnsafeOutboundTargetError` 的调用点不会漏掉它。
    """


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

#: IPv4-translated 前缀（`::ffff:0:a.b.c.d`，SIIT / RFC 2765 的翻译形态）。
#: 它长得像 IPv4-mapped 但**不是**：`ipv4_mapped` 对它是 None，且外层 `is_global` 为 True，
#: 只判外层就等于放行 `::ffff:0:a9fe:a9fe` → 169.254.169.254。内嵌 IPv4 同样在最后 32 位。
_IPV4_TRANSLATED_NETWORK = ipaddress.ip_network("::ffff:0:0:0/96")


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
    # IPv4-translated `::ffff:0:a.b.c.d`：`ipv4_mapped` 认不出它，而它的 `is_global` 是 True。
    if address in _IPV4_TRANSLATED_NETWORK:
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


def _strip_zone_id(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """剥掉 IPv6 的 scope id（`fd00:ec2::254%eth0` → `fd00:ec2::254`）。

    scope id 参与哈希与相等比较（`IPv6Address('fd00:ec2::254%eth0') != IPv6Address('fd00:ec2::254')`
    且 hash 不同），所以带着它去和 `CLOUD_METADATA_ADDRESSES` 比**永远不等**，
    一个 `%eth0` 后缀就能把元数据地址放行——而运维写 zone id 是链路本地地址的正常写法。
    `ip_address()` 对不带 zone 的写法是幂等的，所以这里无条件重建。
    """
    try:
        return ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:  # pragma: no cover - 入参已经是 ip_address 构造过的对象
        return address


def _is_metadata_range(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """元数据族：任何配置下都不接受的出站目标（链路本地 / 未指定 / 组播 / 云元数据地址）。
    内嵌 IPv4 也要拆开判，它是盲 SSRF 里唯一不需要先拿到凭据的攻击面。
    """
    for raw in _classify_addresses(address):
        # 判定前统一剥 zone id：见 `_strip_zone_id`，不剥就等于给元数据拦截留了一个后缀绕过。
        candidate = _strip_zone_id(raw)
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
    """把主机名解析成 IP 列表；字面量 IP 直接返回，解析不出来则抛 `OutboundResolutionError`。

    不能只认字面量：十进制写法（`http://2130706433/`）在解析层等价于 127.0.0.1。

    解析失败、超时、结果为空一律**失败关闭**（抛 `OutboundResolutionError`），不再返回空列表：

    - 老口径是「解析不出来 = 连也连不上，放行」。这个推理有一步漏洞：判定与连接各解析一次
      （见下面的 TOCTOU 说明），攻击者控制域名时可以让守卫这一次解析超时/SERVFAIL（放行），
      再让连接那一次解析成功返回 `169.254.169.254` 或内网地址——DNS rebinding 的经典形态，
      解析失败本身就是可被主动制造的状态，不是「这次没答上来」的中立事件。
    - OWASP SSRF Cheat Sheet 的立场也是把解析失败当作需要调查的失败（fail closed），因为
      「无法判定」与「安全」在代码里长得一模一样，放行等于让攻击者手里的开关直接生效。

    代价是已知的：解析器抖动会让相应的出站请求失败（而不是静默放行），所以这条路径必须把
    错误文案写成「无法解析目标地址」而不是「目标是内网地址」，否则运维会去查错误的方向。

    已知残余（两处，都是这一层修不了的）：

    1. `wait_for` 只让**调用方**不再等，`getaddrinfo` 仍在线程池里跑到操作系统放弃，连续的
       慢解析依然会占线程（失败关闭至少把这些请求变成「有日志的失败」而不是静默放行）。
    2. **TOCTOU 窗口仍在**：判定与真正连接之间仍隔着一次解析，本次改动只保证「判定失败时
       不放行」，堵不住「判定成功、连接时解析到别的地址」。彻底堵住要把校验过的 IP 钉给传输层
       （连接字面量 IP + SNI/Host 头），属于传输层改造，不在本次范围内。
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
    except (TimeoutError, asyncio.TimeoutError) as exc:
        logger.warning(
            "域名解析超时，按「无法判定」拒绝 (host=%s, %.1fs)；判定与连接各解析一次，"
            "放行会让攻击者用可控的解析失败绕过地址校验",
            host,
            DNS_RESOLVE_TIMEOUT_SECONDS,
        )
        raise OutboundResolutionError(
            f"无法解析出站目标的主机名（解析超时 {DNS_RESOLVE_TIMEOUT_SECONDS:.1f}s，host={host}），按不安全目标拒绝"
        ) from exc
    except OSError as exc:
        logger.warning("域名解析失败，按「无法判定」拒绝 (host=%s): %s", host, exc)
        raise OutboundResolutionError(f"无法解析出站目标的主机名（host={host}）: {exc}") from exc

    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        # 带 scope id 的 IPv6（fe80::1%en0）不是 ip_address 能直接吃的写法
        literal = str(info[4][0]).split("%", 1)[0]
        try:
            addresses.append(ipaddress.ip_address(literal))
        except ValueError:
            continue
    if not addresses:
        # 解析「成功」但没有任何可判定的地址（空答案 / 全是畸形条目）：同样按无法判定处理，
        # 否则下面那个 for 循环一次都不跑，守卫等于悄悄放行。
        logger.warning("域名解析没有返回可判定的地址，按「无法判定」拒绝 (host=%s)", host)
        raise OutboundResolutionError(f"出站目标的主机名没有解析出任何地址（host={host}），按不安全目标拒绝")
    return addresses


async def reject_unsafe_target(base_url: str) -> None:
    """出站前检查目标地址，命中则抛 `UnsafeOutboundTargetError`。

    解析失败不在这里兜底：`resolve_addresses` 抛的 `OutboundResolutionError`（父类就是
    `UnsafeOutboundTargetError`）**原样上抛**——失败关闭。这里若 `except` 一把再放行，
    等于把上面那份「解析失败也要失败关闭」的判据又打开一次。

    调用点必须覆盖全部出站路径（建/改提供商、拉模型、`_build_target` 的对话出站、MCP server），
    少一处就能被绕过。
    """
    try:
        host = urlsplit(base_url).hostname
    except ValueError as exc:
        # 畸形 IPv6（少写一个 `]`）会让 urlsplit 直接抛 ValueError；它不是
        # UnsafeOutboundTargetError，管理接口只翻译后者，于是变成 500。
        raise UnsafeOutboundTargetError(f"出站目标地址格式不合法：{base_url!r}") from exc
    if not host:
        # 缺主机名的地址永远不可用，入库只会得到一个每次调用都失败的提供商。
        raise UnsafeOutboundTargetError(f"出站目标缺少主机名：{base_url!r}")

    for address in await resolve_addresses(host):
        if _is_metadata_range(address):
            raise UnsafeOutboundTargetError(f"出站地址不允许指向链路本地或未指定地址（{address}）")
        if settings.provider_block_private_targets and _is_internal_address(address):
            raise UnsafeOutboundTargetError(f"出站地址不允许指向内网地址（{address}）")
