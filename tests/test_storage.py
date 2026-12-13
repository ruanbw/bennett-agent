"""对象存储读取上限（`app/services/storage/s3.py` 的 `get_bytes`）。

`get_bytes` 把整个对象读进内存，而键由前缀偏移出来的对象不由这一层控制：前缀漂移（指到别的
大对象）或对象被污染时，无上限的 `body.read()` 会把 API 进程的常驻内存顶到 OOM——是「一个坏
对象拖垮整个服务」的形态。同一层的 `opensandbox.get_file` 已经用 Range 挡住了同类风险。

**零基础设施**：这里只替换 boto3 client 与响应 body，不起任何服务。
"""

from __future__ import annotations

import pytest

from app.config import settings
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


# ---------------------------------------------------------------------
# 沙箱产物生命周期规则（`SANDBOX_ARTIFACT_RETENTION_DAYS`，默认关）
#
# 断言的要害只有一条：规则只能圈住沙箱产物前缀。空前缀是整桶规则，会把
# `attachments/` 下的聊天附件一起删——所以每个用例都逐条核对下发规则的前缀，
# 而不只是「调用了 put」。
# ---------------------------------------------------------------------
class FakeLifecycleError(Exception):
    """带 botocore 形状的 `response`，让 `_error_code` 能取到错误码。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeLifecycleClient:
    """只实现桶初始化与生命周期相关的四个操作，逐个记录调用。"""

    def __init__(
        self,
        *,
        existing_rules: list | None = None,
        get_exc: BaseException | None = None,
        put_exc: BaseException | None = None,
    ) -> None:
        # existing_rules=None 表示桶上从未配过生命周期（真实 S3 报 NoSuchLifecycleConfiguration）
        self._existing_rules = existing_rules
        self._get_exc = get_exc
        self._put_exc = put_exc
        self.head_calls: list[dict] = []
        self.create_calls: list[dict] = []
        self.get_calls: list[dict] = []
        self.put_calls: list[dict] = []

    def head_bucket(self, **kwargs):  # noqa: ANN003, ANN201
        self.head_calls.append(kwargs)
        return {}

    def create_bucket(self, **kwargs):  # noqa: ANN003, ANN201
        self.create_calls.append(kwargs)
        return {}

    def get_bucket_lifecycle_configuration(self, **kwargs):  # noqa: ANN003, ANN201
        self.get_calls.append(kwargs)
        if self._get_exc is not None:
            raise self._get_exc
        if self._existing_rules is None:
            raise FakeLifecycleError("NoSuchLifecycleConfiguration")
        return {"Rules": self._existing_rules}

    def put_bucket_lifecycle_configuration(self, **kwargs):  # noqa: ANN003, ANN201
        self.put_calls.append(kwargs)
        if self._put_exc is not None:
            raise self._put_exc
        return {}


def _install_lifecycle(
    monkeypatch,  # noqa: ANN001
    client: FakeLifecycleClient,
    *,
    retention_days: int = 30,
    prefix: str = "sandbox",
    create_bucket: bool = True,
) -> s3.S3ObjectStore:
    """装好假 client 与启动期配置；一次性标志经 monkeypatch 复位/还原，测试间不串扰。"""
    monkeypatch.setattr(s3, "get_client", lambda: client)
    monkeypatch.setattr(s3, "_artifact_lifecycle_attempted", False)
    monkeypatch.setattr(settings, "sandbox_artifact_retention_days", retention_days)
    monkeypatch.setattr(settings, "s3_prefix", prefix)
    monkeypatch.setattr(settings, "s3_create_bucket", create_bucket)
    return s3.S3ObjectStore(bucket="test-bucket")


def _put_rules(client: FakeLifecycleClient) -> list:
    assert len(client.put_calls) == 1, "每进程只应下发一次"
    return client.put_calls[0]["LifecycleConfiguration"]["Rules"]


async def test_retention_sets_a_prefixed_expiration_rule(monkeypatch):
    """下发规则必须用固定 id、透传天数，且前缀只能是产物前缀 `sandbox/`。"""
    client = FakeLifecycleClient(existing_rules=[])
    store = _install_lifecycle(monkeypatch, client, retention_days=30)

    await store.ensure_bucket()

    assert client.head_calls == [{"Bucket": "test-bucket"}]
    assert client.create_calls == []
    assert client.get_calls == [{"Bucket": "test-bucket"}]
    rules = _put_rules(client)
    assert rules == [
        {
            "ID": "bennett-sandbox-artifacts",
            "Filter": {"Prefix": "sandbox/"},
            "Status": "Enabled",
            "Expiration": {"Days": 30},
        }
    ]
    assert all(rule["Filter"]["Prefix"] for rule in rules), "绝不允许空前缀（等于整桶过期）"
    assert all(not rule["Filter"]["Prefix"].startswith("attachments") for rule in rules)


async def test_retention_prefix_follows_s3_prefix_setting(monkeypatch):
    """前缀来自 `S3_PREFIX` 而不是写死的 `sandbox`：改了前缀没反应等于规则圈错地方。"""
    client = FakeLifecycleClient(existing_rules=[])
    store = _install_lifecycle(monkeypatch, client, retention_days=7, prefix="my-sandbox")

    await store.ensure_bucket()

    rules = _put_rules(client)
    assert rules[0]["Filter"] == {"Prefix": "my-sandbox/"}
    assert rules[0]["Expiration"] == {"Days": 7}


async def test_retention_applies_even_when_bucket_creation_is_disabled(monkeypatch):
    """`S3_CREATE_BUCKET=false`（桶由 IaC 外部托管）时仍下发：保留天数 >0 本身就是显式 opt-in。

    此时不 `head_bucket`、不建桶——既有行为不变，只多一次进程级生命周期的读改写。
    """
    client = FakeLifecycleClient(existing_rules=[])
    store = _install_lifecycle(monkeypatch, client, create_bucket=False)

    await store.ensure_bucket()

    assert client.head_calls == [] and client.create_calls == []
    assert _put_rules(client)[0]["Filter"] == {"Prefix": "sandbox/"}


@pytest.mark.parametrize("create_bucket", [True, False])
async def test_zero_retention_makes_no_lifecycle_calls_at_all(monkeypatch, create_bucket):
    """默认关：天数 = 0 时不读不写生命周期，`ensure_bucket` 行为与改动前逐字一致。"""
    client = FakeLifecycleClient(existing_rules=[])
    store = _install_lifecycle(monkeypatch, client, retention_days=0, create_bucket=create_bucket)

    await store.ensure_bucket()

    assert client.get_calls == []
    assert client.put_calls == []
    if create_bucket:
        assert client.head_calls == [{"Bucket": "test-bucket"}]
    else:
        assert client.head_calls == [] and client.create_calls == []


async def test_lifecycle_is_attempted_once_per_process_not_per_ensure_call(monkeypatch):
    """附件上传每次都调 `ensure_bucket`，但生命周期下发每进程至多一次。

    用两个 `S3ObjectStore` 实例验证标志是模块级的：`get_object_store()` 每次都构造新实例，
    实例级标志挡不住跨实例的重复下发。
    """
    client = FakeLifecycleClient(existing_rules=[])
    _install_lifecycle(monkeypatch, client)

    await s3.S3ObjectStore(bucket="test-bucket").ensure_bucket()
    await s3.S3ObjectStore(bucket="test-bucket").ensure_bucket()
    await s3.S3ObjectStore(bucket="test-bucket").ensure_bucket()

    assert len(client.get_calls) == 1
    assert len(_put_rules(client)) == 1


async def test_existing_rules_are_preserved_and_own_rule_is_replaced(monkeypatch):
    """合并策略：其他前缀的规则逐字保留；本应用旧规则靠固定 id 被新规则替换，不堆叠。"""
    keep_logs = {"ID": "keep-logs", "Filter": {"Prefix": "logs/"}, "Status": "Enabled", "Expiration": {"Days": 90}}
    keep_attach = {
        "ID": "keep-attach",
        "Filter": {"Prefix": "attachments/"},
        "Status": "Disabled",
        "Expiration": {"Days": 365},
    }
    stale_own = {
        "ID": s3.ARTIFACT_LIFECYCLE_RULE_ID,
        "Filter": {"Prefix": "sandbox/"},
        "Status": "Enabled",
        "Expiration": {"Days": 7},
    }
    # 同前缀的他方规则：与新规则管同一批对象，保留它只会让下发失败或行为不可预测，一并替换掉。
    same_prefix_foreign = {
        "ID": "operator-sandbox",
        "Filter": {"Prefix": "sandbox/"},
        "Status": "Enabled",
        "Expiration": {"Days": 3},
    }
    client = FakeLifecycleClient(existing_rules=[keep_logs, stale_own, keep_attach, same_prefix_foreign])
    store = _install_lifecycle(monkeypatch, client, retention_days=30)

    await store.ensure_bucket()

    rules = _put_rules(client)
    assert rules[:2] == [keep_logs, keep_attach], "其他前缀的既有规则必须原样保留"
    assert len(rules) == 3
    own = [rule for rule in rules if rule["ID"] == s3.ARTIFACT_LIFECYCLE_RULE_ID]
    assert own == [
        {
            "ID": "bennett-sandbox-artifacts",
            "Filter": {"Prefix": "sandbox/"},
            "Status": "Enabled",
            "Expiration": {"Days": 30},
        }
    ]
    assert all(rule["Filter"]["Prefix"] for rule in rules), "合并后也不许出现空前缀"


async def test_unreadable_existing_config_degrades_without_putting(monkeypatch, caplog):
    """读已有配置失败（权限不足）只告警不抛，且**不下发**：put 是整表替换，盲发会抹掉他方规则。"""
    client = FakeLifecycleClient(get_exc=FakeLifecycleError("AccessDenied"))
    store = _install_lifecycle(monkeypatch, client)

    await store.ensure_bucket()  # 不抛

    assert len(client.get_calls) == 1
    assert client.put_calls == []
    assert any("生命周期" in record.getMessage() and "不阻断" in record.getMessage() for record in caplog.records)


async def test_unsupported_lifecycle_put_degrades_without_raising(monkeypatch, caplog):
    """下发被拒（如本地 RustFS 不完整支持该接口）同样只告警：桶与上传照常，只是不会自动过期。"""
    client = FakeLifecycleClient(existing_rules=[], put_exc=FakeLifecycleError("NotImplemented"))
    store = _install_lifecycle(monkeypatch, client)

    await store.ensure_bucket()  # 不抛

    assert len(client.put_calls) == 1
    assert any("控制台核对" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("prefix", ["", "attachments", "attachments/sub"])
async def test_dangerous_prefixes_never_issue_a_lifecycle_rule(monkeypatch, prefix):
    """空前缀（整桶）与附件前缀必须被守卫拦下：一次都不许读、写生命周期配置。"""
    client = FakeLifecycleClient(existing_rules=[])
    store = _install_lifecycle(monkeypatch, client, prefix=prefix)

    await store.ensure_bucket()  # 不抛

    assert client.get_calls == []
    assert client.put_calls == []
