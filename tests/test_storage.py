"""对象存储读取上限（`app/services/storage/s3.py` 的 `get_bytes`）。

`get_bytes` 把整个对象读进内存，而键由前缀偏移出来的对象不由这一层控制：前缀漂移（指到别的
大对象）或对象被污染时，无上限的 `body.read()` 会把 API 进程的常驻内存顶到 OOM——是「一个坏
对象拖垮整个服务」的形态。同一层的 `opensandbox.get_file` 已经用 Range 挡住了同类风险。

**零基础设施**：这里只替换 boto3 client 与响应 body，不起任何服务。
"""

from __future__ import annotations

import pytest

from app.services.storage import s3
from app.services.storage.base import ObjectStoreError


class FakeBody:
    """`StreamingBody` 的最小替身：记录读了多少字节、有没有被关掉。"""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._offset = 0
        self.closed = False
        self.read_calls = 0
        self.bytes_read = 0

    def read(self, amt: int | None = None) -> bytes:
        self.read_calls += 1
        # 无参调用 = 读到底（boto3 的 `StreamingBody.read()` 就是这个语义）
        chunk = self._data[self._offset :] if amt is None else self._data[self._offset : self._offset + amt]
        self._offset += len(chunk)
        self.bytes_read += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


class FakeClient:
    """只实现 `get_object`：本文件的规则不涉及别的操作。"""

    def __init__(self, response: dict) -> None:
        self._response = response
        self.calls: list[dict] = []

    def get_object(self, **kwargs):  # noqa: ANN003, ANN201
        self.calls.append(kwargs)
        return self._response


def _install(monkeypatch, *, data: bytes, content_length: int | None):  # noqa: ANN001, ANN202
    """把 boto3 client 换成替身，返回 `(store, body, client)`。"""
    body = FakeBody(data)
    response: dict = {"Body": body}
    if content_length is not None:
        response["ContentLength"] = content_length

    client = FakeClient(response)
    monkeypatch.setattr(s3, "get_client", lambda: client)
    return s3.S3ObjectStore(bucket="test-bucket"), body, client


# ---------------------------------------------------------------------
# 默认上限
# ---------------------------------------------------------------------
def test_default_limit_is_finite_and_generous():
    """默认上限必须是有限的固定值：`get_bytes` 的调用方不传参数，保护就靠这个默认值。"""
    assert s3.DEFAULT_MAX_BYTES == 64 * 1024 * 1024


# ---------------------------------------------------------------------
# 声明了 ContentLength：超限一个字节都不读
# ---------------------------------------------------------------------
async def test_declared_length_over_limit_is_rejected_without_reading(monkeypatch):
    """声明超限就直接拒：脏对象连带宽都不该占，更不该先把内存花掉再报错。"""
    store, body, _client = _install(monkeypatch, data=b"x" * 5000, content_length=5000)

    with pytest.raises(ObjectStoreError) as excinfo:
        await store.get_bytes("sandbox/a.bin", max_bytes=1024)

    assert "过大" in str(excinfo.value)
    assert body.read_calls == 0, "声明超限时不该发生任何读取"
    assert body.closed is True, "body 必须被关闭，否则连接池里的连接会被占着"


async def test_declared_length_within_limit_returns_the_bytes(monkeypatch):
    """上限内的对象行为不变：读取路径不能被上限改造坏掉。"""
    payload = b"hello world"
    store, body, client = _install(monkeypatch, data=payload, content_length=len(payload))

    assert await store.get_bytes("sandbox/a.bin") == payload
    assert body.closed is True
    assert client.calls == [{"Bucket": "test-bucket", "Key": "sandbox/a.bin"}]


async def test_explicit_max_bytes_is_honoured(monkeypatch):
    """调用方传更小的 `max_bytes` 时同样按它拒；上限是参数而不是写死的常量。"""
    store, _body, _client = _install(monkeypatch, data=b"x" * 100, content_length=100)

    with pytest.raises(ObjectStoreError):
        await store.get_bytes("sandbox/a.bin", max_bytes=10)


# ---------------------------------------------------------------------
# 未声明 ContentLength：按块读，超限即中止
# ---------------------------------------------------------------------
async def test_undeclared_length_over_limit_aborts_the_read(monkeypatch):
    """未声明长度时不能「先收完再判长度」——那就等于没有上限。

    这里把分块大小调小，好验证它真的在读的过程中就停下：读到的字节数远小于对象大小。
    """
    monkeypatch.setattr(s3, "_READ_CHUNK_BYTES", 4)
    store, body, _client = _install(monkeypatch, data=b"x" * 1000, content_length=None)

    with pytest.raises(ObjectStoreError) as excinfo:
        await store.get_bytes("sandbox/a.bin", max_bytes=10)

    assert "中止" in str(excinfo.value)
    assert body.closed is True
    # 累计到超过上限那一刻就停：最多读到「上限 + 一个块」
    assert body.bytes_read <= 10 + 4
    assert body.bytes_read < 1000, "没有在超限时中止，等于把整个对象读进了内存"


async def test_undeclared_length_within_limit_returns_the_bytes(monkeypatch):
    """分块读取不能改变小对象的语义。"""
    monkeypatch.setattr(s3, "_READ_CHUNK_BYTES", 4)
    store, body, _client = _install(monkeypatch, data=b"abcdefgh", content_length=None)

    assert await store.get_bytes("sandbox/a.bin") == b"abcdefgh"
    assert body.closed is True


async def test_body_is_closed_even_when_the_upstream_call_fails(monkeypatch):
    """`_call` 失败时没有 body 可关，但也不该留下未关闭的资源或吞掉错误码。"""

    def _explode(**kwargs):  # noqa: ANN003, ANN202
        raise RuntimeError("网络断了")

    client = FakeClient({})
    client.get_object = _explode  # type: ignore[method-assign]
    monkeypatch.setattr(s3, "get_client", lambda: client)

    with pytest.raises(ObjectStoreError) as excinfo:
        await s3.S3ObjectStore(bucket="test-bucket").get_bytes("sandbox/a.bin")

    assert "get_object" in str(excinfo.value)
