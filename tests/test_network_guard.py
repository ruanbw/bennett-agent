"""出站地址判定（`app/services/network_guard.py`）的行为锁。

这一层的调用点覆盖所有出站路径（建提供商、拉模型、每轮对话的 `_build_target`、MCP server），
所以它的两种失效都很贵：误放行是 SSRF，误拒绝是「所有对话都失败」。用例按这两侧对称地钉。

`tests/test_admin.py` 从 HTTP 层看同一个守卫；这里测它自己的解析与分类。
"""

from __future__ import annotations

import ipaddress
import socket

import pytest

from app.services import network_guard
from app.services.network_guard import (
    DNS_RESOLVE_TIMEOUT_SECONDS,
    OutboundResolutionError,
    UnsafeOutboundTargetError,
    reject_unsafe_target,
    resolve_addresses,
)


def _addr(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    return ipaddress.ip_address(text)


def test_literal_ip_is_returned_without_a_lookup(monkeypatch):
    """字面量不该走解析：多一次系统调用，且解析器挂了会误伤正常地址。"""

    def _explode(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("字面量 IP 不该触发 DNS 解析")

    monkeypatch.setattr(socket, "getaddrinfo", _explode)

    assert asyncio_run(resolve_addresses("127.0.0.1")) == [_addr("127.0.0.1")]
    assert asyncio_run(resolve_addresses("::1")) == [_addr("::1")]


def test_decimal_ipv4_is_resolved_and_recognized(monkeypatch):
    """`http://2130706433/` 在解析层等价于 127.0.0.1：只认点分十进制会漏掉它。"""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))],
    )

    assert asyncio_run(resolve_addresses("2130706433")) == [_addr("127.0.0.1")]


def test_resolution_failure_fails_closed():
    """解析失败必须抛 `OutboundResolutionError`，不能返回空列表。

    返回空列表时 `reject_unsafe_target` 的循环一次都不跑，等于放行：攻击者控制的域名只要
    让守卫这一次解析 SERVFAIL、再让连接那一次解析到内网地址，守卫就形同不存在（DNS rebinding）。
    """

    def _unresolvable(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise socket.gaierror("name resolution failed")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(socket, "getaddrinfo", _unresolvable)
        with pytest.raises(OutboundResolutionError):
            asyncio_run(resolve_addresses("no-such-host.invalid"))


def test_empty_resolution_result_fails_closed(monkeypatch):
    """解析「成功」但没给出任何地址同样是「无法判定」，不是「安全」。

    这一条是不返回空列表的另一半：只要 `resolve_addresses` 可以返回 `[]`，判定循环就有
    一条一次都不跑的路径。
    """
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [])

    with pytest.raises(OutboundResolutionError):
        asyncio_run(resolve_addresses("empty.example.com"))


def test_resolution_error_is_an_unsafe_target_error():
    """调用点普遍只 `except UnsafeOutboundTargetError`：新异常必须是它的子类，否则漏网。"""
    assert issubclass(OutboundResolutionError, UnsafeOutboundTargetError)


def test_a_hanging_lookup_is_bounded(monkeypatch):
    """解析挂住必须有上限，并且超时后失败关闭。

    没有超时的时候，解析器不可达会让**每一轮对话**都卡在 `_build_target` 上（首字延迟直接吃满），
    并发一高还会把默认线程池占满，把不相关的 `to_thread` 一起堵住。
    """
    monkeypatch.setattr(network_guard, "DNS_RESOLVE_TIMEOUT_SECONDS", 0.05)

    def _hang(*_args, **_kwargs):  # noqa: ANN002, ANN003
        # `to_thread` 在另一个线程里跑，这里必须真睡；`wait_for` 只会让调用方不再等。
        import time

        time.sleep(1.0)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", _hang)

    # 只断言「超时后失败关闭」，不断言墙钟时间：`asyncio.run` 收尾时会
    # `shutdown_default_executor()`，仍要等那个 1 秒的线程跑完，测出来的时长不代表超时预算。
    with pytest.raises(OutboundResolutionError):
        asyncio_run(resolve_addresses("slow.example.com"))


def test_reject_unsafe_target_propagates_resolution_failure(monkeypatch):
    """端到端：解析失败不许被 `reject_unsafe_target` 吞掉，否则守卫又变成失败开口。"""

    def _unresolvable(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise socket.gaierror("Temporary failure in name resolution")

    monkeypatch.setattr(socket, "getaddrinfo", _unresolvable)

    with pytest.raises(UnsafeOutboundTargetError):
        asyncio_run(reject_unsafe_target("http://attacker-controlled.example/v1"))


def test_literal_targets_are_judged_without_dns(monkeypatch):
    """字面量 IP 不受新判据影响：它们不经解析，直接进分类。

    否则一次解析器故障会把「配置里写死的 192.168.1.10 网关」也判成无法判定。
    """

    def _explode(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("字面量 IP 不该触发 DNS 解析")

    monkeypatch.setattr(socket, "getaddrinfo", _explode)

    # 元数据地址：仍然按元数据族拒绝
    with pytest.raises(UnsafeOutboundTargetError):
        asyncio_run(reject_unsafe_target("http://169.254.169.254/v1"))
    # 公网字面量：正常放行（不受解析失败影响）
    asyncio_run(reject_unsafe_target("http://93.184.216.34/v1"))


def test_timeout_budget_is_short_enough_for_the_hot_path():
    """这个常量挂在每轮对话的路径上，超过两秒就等于给首字延迟设了个下限。"""
    assert 0 < DNS_RESOLVE_TIMEOUT_SECONDS <= 5


@pytest.mark.parametrize(
    "host",
    [
        "169.254.169.254",  # AWS/OpenStack IMDS
        "100.100.100.200",  # 阿里云
        "[fd00:ec2::254]",  # AWS IPv6 IMDS（URL 里的 IPv6 必须带方括号）
        "[64:ff9b::a9fe:a9fe]",  # NAT64 里内嵌的 169.254.169.254
        "[::ffff:169.254.169.254]",  # IPv4-mapped
        "[fd00:ec2::254%eth0]",  # 带 zone id：scope id 参与哈希/相等比较，不剥就被放行
        "[::ffff:a9fe:a9fe]",  # IPv4-mapped 的十六进制写法
        "[::ffff:0:a9fe:a9fe]",  # IPv4-translated：`ipv4_mapped` 认不出，外层 is_global=True
    ],
)
def test_metadata_targets_are_rejected_in_every_configuration(host):
    """元数据族不看 `PROVIDER_BLOCK_PRIVATE_TARGETS`：它是盲 SSRF 里唯一不需要凭据的攻击面。

    方括号不是排版问题：`urlsplit("http://::1/")` 的 hostname 不是 `::1`，不带方括号的 IPv6
    目标根本走不到分类这一步（会当成畸形地址放行），所以这组用例同时锁住「写法规矩」。
    """
    from app.services.network_guard import UnsafeOutboundTargetError, reject_unsafe_target

    with pytest.raises(UnsafeOutboundTargetError):
        asyncio_run(reject_unsafe_target(f"http://{host}/v1"))


def test_private_targets_are_allowed_unless_strict_mode_is_on(monkeypatch):
    """默认放行内网：本机 LiteLLM 网关与自建 vLLM 是文档里的主要用法。"""
    from app.config import settings
    from app.services.network_guard import UnsafeOutboundTargetError, reject_unsafe_target

    monkeypatch.setattr(settings, "provider_block_private_targets", False)
    asyncio_run(reject_unsafe_target("http://192.168.1.10:8000/v1"))

    monkeypatch.setattr(settings, "provider_block_private_targets", True)
    with pytest.raises(UnsafeOutboundTargetError):
        asyncio_run(reject_unsafe_target("http://192.168.1.10:8000/v1"))


# ---------------------------------------------------------------------
# zone id / IPv4-translated：分类层的两条绕过路径
# ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "fd00:ec2::254%eth0",
        "fe80::1%en0",
        "::ffff:a9fe:a9fe",
        "::ffff:0:a9fe:a9fe",
    ],
)
def test_zone_id_and_translated_forms_are_classified_as_metadata(text):
    """这两个形态以前都能过：scope id 让相等比较失败，IPv4-translated 的 `ipv4_mapped` 是 None。

    `fd00:ec2::254%eth0` 是链路本地/ULA 地址的正常写法（运维手填 zone id 很常见）；
    `::ffff:0:a9fe:a9fe` 的外层 `is_global` 还是 True——只看外层就是放行 169.254.169.254。
    """
    assert network_guard._is_metadata_range(_addr(text)) is True


def test_zone_id_stripping_does_not_widen_the_metadata_set():
    """剥 zone id 只为了比较，不能把普通公网地址也判成元数据族。"""
    assert network_guard._is_metadata_range(_addr("93.184.216.34")) is False
    assert network_guard._is_metadata_range(_addr("2606:4700:4700::1111")) is False
    # 带 zone id 的公网地址（写法古怪但合法）同样不该被当成元数据
    assert network_guard._is_metadata_range(_addr("2606:4700:4700::1111%eth0")) is False


def test_public_targets_are_still_allowed(monkeypatch):
    """补完这两条判据后，正常出站必须照旧放行（误拒绝等于所有对话都失败）。"""

    def _explode(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("字面量 IP 不该触发 DNS 解析")

    monkeypatch.setattr(socket, "getaddrinfo", _explode)

    asyncio_run(reject_unsafe_target("http://93.184.216.34/v1"))
    asyncio_run(reject_unsafe_target("http://[2606:4700:4700::1111]/v1"))


def asyncio_run(coro):  # noqa: ANN001, ANN201
    import asyncio

    return asyncio.run(coro)


async def test_malformed_ipv6_is_reported_as_an_unsafe_target_not_value_error():
    """少写一个 `]` 时 urlsplit 抛 ValueError；管理接口只翻译守卫异常，漏出去就是 500。"""
    with pytest.raises(UnsafeOutboundTargetError, match="格式不合法"):
        await reject_unsafe_target("http://[::1")


async def test_missing_hostname_is_rejected_instead_of_stored():
    """`http://` 能通过 schema 前缀校验，但永远不可用；入库只会得到一个每次调用都失败的提供商。"""
    with pytest.raises(UnsafeOutboundTargetError, match="缺少主机名"):
        await reject_unsafe_target("http://")
