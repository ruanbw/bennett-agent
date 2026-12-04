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


def test_resolution_failure_is_an_empty_list_not_an_exception():
    """解析失败放行（连也连不上），但不该把异常抛到调用点：那会让一次抖动变成 500。"""

    def _unresolvable(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise socket.gaierror("name resolution failed")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(socket, "getaddrinfo", _unresolvable)
        assert asyncio_run(resolve_addresses("no-such-host.invalid")) == []


def test_a_hanging_lookup_is_bounded(monkeypatch):
    """解析挂住必须有上限。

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

    assert asyncio_run(resolve_addresses("slow.example.com")) == []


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


def asyncio_run(coro):  # noqa: ANN001, ANN201
    import asyncio

    return asyncio.run(coro)
