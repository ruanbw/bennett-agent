"""S3 兼容对象存储实现（本地 RustFS / 云上 S3、OSS、COS 的 S3 端点）。

用 boto3：同步调用丢 to_thread，与仓库其他阻塞调用同一套并发模型；aioboto3 会把 botocore 钉版本、与 litellm 冲突。
默认 path-style（自建网关只认 `endpoint/bucket/key`）；client 线程安全，全局复用一个惰性单例。
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from app.config import settings
from app.services.storage.base import (
    ObjectNotFound,
    ObjectStoreError,
    StorageNotConfigured,
    _validate_key,
    sanitize_display_name,
)

logger = logging.getLogger(__name__)

#: 进程内惰性单例：每次新建 client 都会重新加载服务模型并重建连接池。
_client: Any = None

#: `us-east-1` 不能传 `CreateBucketConfiguration`，传了会被拒为 `InvalidLocationConstraint`。
_DEFAULT_REGION = "us-east-1"

#: `get_bytes` 的默认上限（64MB）。整对象读进内存的接口必须有个上限：键漂移（前缀写错指到别的大对象）
#: 或对象被污染时，无上限的 `body.read()` 会直接把 API 进程的常驻内存顶上去直到 OOM——
#: 这是「一个坏对象拖垮整个服务」的形态。真实调用方都只读小对象，64MB 足够宽松。
DEFAULT_MAX_BYTES = 64 * 1024 * 1024

#: 未声明 `Content-Length` 时的分块大小。分块是为了能在超限那一刻停下并关掉 body，
#: 而不是先收完整个流再判长度（那就等于没有上限）。
_READ_CHUNK_BYTES = 1024 * 1024

#: 沙箱产物生命周期规则的固定 id。靠 id 幂等覆盖：重启再下发时替换本应用这一条，
#: 而不是每次多堆一条；合并时也靠它认出「哪条是自己的」。
ARTIFACT_LIFECYCLE_RULE_ID = "bennett-sandbox-artifacts"

#: 聊天附件的键前缀，字面量与 `app/services/attachments/service.py:ATTACHMENT_KEY_PREFIX` 相同。
#: 不 import 它：附件层反过来 import 本包的 `get_object_store`，在存储层再 import 附件层会成环；
#: 这里只需要「产物前缀绝不能与附件前缀重叠」这一条守卫的边界值。
_ATTACHMENT_KEY_PREFIX = "attachments"

#: 沙箱产物生命周期规则在本进程是否已尝试下发过（成功或失败都算，见 `_ensure_artifact_lifecycle_once`）。
#: 必须是**模块级**而不是实例级：`get_object_store()` 每次都构造新 `S3ObjectStore`，实例标志挡不住
#: 每次附件上传都直达本路径的重复下发。`reset_object_store` 一并清零（测试改配置后重新下发）。
_artifact_lifecycle_attempted = False


def _require_credentials() -> None:
    """凭据缺失时尽早失败，并说清缺什么。

    不给默认值：RustFS 的默认凭据是公开的，静默兜底会让忘了配 .env 的部署变成谁都能读写。
    """
    missing = [
        name
        for name, value in (
            ("S3_ACCESS_KEY", settings.s3_access_key),
            ("S3_SECRET_KEY", settings.s3_secret_key),
            ("S3_BUCKET", settings.s3_bucket),
        )
        if not (value or "").strip()
    ]
    if missing:
        raise StorageNotConfigured(
            f"对象存储未配置：缺少 {', '.join(missing)}。"
            "本地开发请确认 .env 里的 S3_* 与 docker compose 的 rustfs 服务一致。"
        )


def _build_client() -> Any:  # noqa: ANN401 - boto3 client 没有可用的类型桩
    _require_credentials()

    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url or None,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        config=Config(
            signature_version="s3v4",
            connect_timeout=settings.s3_connect_timeout,
            read_timeout=settings.s3_read_timeout,
            retries={"max_attempts": 3, "mode": "standard"},
            s3={
                "addressing_style": "path" if settings.s3_use_path_style else "auto",
                # 新版 SDK 默认加 CRC 校验头，部分自建网关（MinIO/RustFS）对 `x-amz-checksum-*`
                # 支持不完整会 400；完整性已由入库时算过的 sha256 保证。
                "payload_signing_enabled": False,
            },
        ),
    )


def get_client() -> Any:  # noqa: ANN401
    """取（或创建）共享 boto3 client。"""
    global _client
    if _client is None:
        _client = _build_client()
    return _client


def reset_object_store() -> None:
    """丢弃缓存的 client（测试改配置后调用）。

    一并清零产物生命周期的一次性标志：保留天数这类启动期配置被测试改过之后，
    新一轮 `ensure_bucket` 必须能重新下发，而不是被本进程早先的一次尝试挡住。
    """
    global _client, _artifact_lifecycle_attempted
    _client = None
    _artifact_lifecycle_attempted = False


def _artifact_lifecycle_prefix() -> str | None:
    """沙箱产物的生命周期前缀：`{S3_PREFIX}/`，默认 `sandbox/`；不合法时返回 `None`。

    形状出处（两处必须一致）：产物键由
    `app/services/sandbox/artifacts.py:_artifact_key` 拼成
    `{S3_PREFIX}/{user_id}/{lease_id}/{filename}`（`S3_PREFIX` 即 `settings.s3_prefix`，两端去 `/`），
    所以以 `{S3_PREFIX}/` 为前缀正好圈住全部产物键，尾 `/` 又保证段边界（如 `sandbox2/…` 不中招）。
    聊天附件在另一前缀 `attachments/`（`app/services/attachments/service.py:storage_key_for`）。

    返回 `None` 的情形全部是「再下发就可能删掉附件」：前缀为空等于 S3 的整桶规则（空 Prefix 匹配
    桶内一切对象，包括 `attachments/…`）；前缀与附件前缀相等或以其为祖先同理。空前缀在产物键里是
    合法的（键变成 `{user_id}/…`，见 `_artifact_key`），但那种部署根本划不出「只过期产物」的范围，
    所以这里宁可跳过并告警、把这条规则关掉，而不是发出整桶规则——整桶过期删附件是事故级错误，
    绝不能让它默认发生、前缀配成什么都照发。前缀段的合法性复用 `_validate_key`（与产物键同一套校验）。
    """
    raw = settings.s3_prefix.strip("/")
    if not raw:
        return None
    if raw == _ATTACHMENT_KEY_PREFIX or raw.startswith(f"{_ATTACHMENT_KEY_PREFIX}/"):
        return None
    try:
        _validate_key(f"{raw}/probe")
    except ValueError:
        return None
    return f"{raw}/"


def _rule_prefix(rule: Any) -> str | None:  # noqa: ANN401 - boto3 返回的规则是无类型 dict
    """从一条已有生命周期规则里取 `Filter.Prefix`；取不到（无 Filter、只有 Tag 等）返回 `None`。"""
    if not isinstance(rule, dict):
        return None
    filter_ = rule.get("Filter")
    if not isinstance(filter_, dict):
        return None
    prefix = filter_.get("Prefix")
    return prefix if isinstance(prefix, str) else None


def _merge_artifact_lifecycle_rule(existing: Any, prefix: str, days: int) -> list[dict[str, Any]]:
    """把本应用的过期规则合并进已有规则列表，返回将要下发的完整列表。

    合并策略（`put_bucket_lifecycle_configuration` 是**整表替换**，不是增量追加）：
    - 已有规则中 id 不是本应用固定 id、且前缀不是产物前缀的，逐字保留（别的系统/运维在同一桶上配的
      其他前缀规则不许被应用顺手抹掉）；
    - id 是本应用的旧规则丢弃、由末尾的本应用新规则取代（靠固定 id 幂等覆盖，改天数靠重启下发）；
    - id 不是本应用但前缀与产物前缀**完全相同**的他方规则也丢弃：两个规则管同一批对象时底层存储
      可能拒收重叠规则（或只认其中一个），「保留它再加一条」多半是下发失败；
    - 其余一切原样保留，包括没有 Prefix 的规则（那条可能是运维的整桶规则，应用无权替他改）。
    """
    ours: dict[str, Any] = {
        "ID": ARTIFACT_LIFECYCLE_RULE_ID,
        "Filter": {"Prefix": prefix},
        "Status": "Enabled",
        "Expiration": {"Days": days},
    }
    preserved: list[dict[str, Any]] = []
    if isinstance(existing, list):
        for rule in existing:
            if not isinstance(rule, dict):
                continue
            if rule.get("ID") == ARTIFACT_LIFECYCLE_RULE_ID:
                continue
            if _rule_prefix(rule) == prefix:
                continue
            preserved.append(rule)
    return [*preserved, ours]


def _apply_artifact_lifecycle(client: Any, bucket: str, prefix: str, days: int) -> None:  # noqa: ANN401
    """同步下发一条产物过期规则（由 `_ensure_artifact_lifecycle_once` 用 `asyncio.to_thread` 调用）。

    读已有配置是为了合并：读不到**桶**不等于「没有规则」——`NoSuchLifecycleConfiguration`（桶上
    从未配过生命周期）才按空配置继续，其余失败（权限、网络）原样抛出由调用方告警并**放弃下发**，
    绝不在「不知道现有什么」时发一条只含自己的规则把别人的规则整表覆盖掉。
    """
    try:
        response = client.get_bucket_lifecycle_configuration(Bucket=bucket)
    except Exception as exc:  # noqa: BLE001 - 与上同一口径：上层只当「下发失败」处理
        if _error_code(exc) != "NoSuchLifecycleConfiguration":
            raise
        existing: Any = []
    else:
        existing = response.get("Rules") if isinstance(response, dict) else None
    rules = _merge_artifact_lifecycle_rule(existing, prefix, days)
    client.put_bucket_lifecycle_configuration(
        Bucket=bucket,
        LifecycleConfiguration={"Rules": rules},
    )


class S3ObjectStore:
    """`ObjectStore` 的 S3 实现。所有 boto3 调用都在线程池里执行。

    这里不给调用方的键**再拼**前缀：键由调用方拼好——沙箱产物用 `S3_PREFIX`
    （`app/services/sandbox/artifacts.py`），聊天附件固定用 `attachments/`
    （`app/services/attachments/service.py`）。这一层再拼一次会得到 `sandbox/sandbox/…`。
    唯一的例外是产物生命周期规则：它不拼键，只按同样的 `S3_PREFIX` 推导的只读匹配前缀
    （见 `_artifact_lifecycle_prefix`）下发过期规则，附件与产物才各有各的回收策略。
    """

    def __init__(self, bucket: str | None = None) -> None:
        self.bucket = bucket or settings.s3_bucket

    # -- 内部：把同步调用卸载到线程池 ---------------------------------
    async def _call(self, operation: str, **kwargs: Any) -> Any:  # noqa: ANN401
        """执行一次 boto3 调用，把 botocore 异常翻译成本项目自己的异常。

        `ClientError` 的报文是 JSON 字符串，冒到 HTTP 层就是看不懂的 500；原文进日志，对外只给能行动的描述。
        """
        client = get_client()

        def run() -> Any:  # noqa: ANN401
            return getattr(client, operation)(**kwargs)

        try:
            return await asyncio.to_thread(run)
        except StorageNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一归类后再抛出
            code = _error_code(exc)
            logger.warning("对象存储操作失败: %s (code=%s)", operation, code, exc_info=True)
            if code in {"NoSuchKey", "NotFound"}:
                raise ObjectNotFound(f"对象不存在（{operation}）") from exc
            if code in {"NoSuchBucket", "404"}:
                raise ObjectStoreError(
                    f"桶 {self.bucket!r} 不存在：请先创建（或设 S3_CREATE_BUCKET=true 让服务自建）。"
                ) from exc
            if code in {"AccessDenied", "403", "InvalidAccessKeyId", "SignatureDoesNotMatch"}:
                raise ObjectStoreError("对象存储拒绝访问：请检查 S3_ACCESS_KEY / S3_SECRET_KEY 与桶策略。") from exc
            raise ObjectStoreError(f"对象存储不可用（{operation} 失败，code={code}）。") from exc

    async def ensure_bucket(self) -> None:
        """确保桶存在（按 `S3_CREATE_BUCKET`），并在保留天数 >0 时下发产物生命周期规则。

        调用频率决定了下发方式：启动（`app/server.py:_ensure_object_storage`）调一次，
        **每次附件上传**（`app/services/attachments/service.py:create_attachment`）也调一次。
        既有实现**没有**「已初始化就不查」的进程内短路：建桶开关开启时每次调用都 `head_bucket`。
        所以生命周期规则不能每次跟随——它由模块级一次性标志 `_artifact_lifecycle_attempted`
        挡住，每进程只尝试一次（见 `_ensure_artifact_lifecycle_once`）。
        保留天数 = 0（默认）时下发路径在发任何请求之前就返回，本方法的既有行为逐字不变：
        建桶开关关闭时立刻返回，开启时只有 `head_bucket`（及必要时建桶）。
        """
        if settings.s3_create_bucket:
            client = get_client()

            def run() -> None:
                try:
                    client.head_bucket(Bucket=self.bucket)
                    return
                except Exception as exc:  # noqa: BLE001 - 只在「不存在」时继续建桶
                    if _error_code(exc) not in {"404", "NoSuchBucket"}:
                        raise
                kwargs: dict[str, Any] = {"Bucket": self.bucket}
                if settings.s3_region and settings.s3_region != _DEFAULT_REGION:
                    kwargs["CreateBucketConfiguration"] = {"LocationConstraint": settings.s3_region}
                client.create_bucket(**kwargs)
                logger.info("已创建对象存储桶: %s", self.bucket)

            try:
                await asyncio.to_thread(run)
            except Exception as exc:  # noqa: BLE001
                code = _error_code(exc)
                # 「已被自己/他人建出来」等于桶已存在：不再抛错，继续往下走生命周期下发。
                if code not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
                    logger.warning("确保桶存在失败: bucket=%s code=%s", self.bucket, code, exc_info=True)
                    raise ObjectStoreError(f"确保桶 {self.bucket!r} 存在失败（code={code}）。") from exc

        # 建桶开关关闭时桶由 IaC/外部托管：保留天数 >0 是运维显式 opt-in，下发照样在这里发生，
        # 只是本进程只试一次；天数 = 0 时这行在任何存储请求之前返回，与开关关闭时的旧行为一致。
        await self._ensure_artifact_lifecycle_once()

    async def _ensure_artifact_lifecycle_once(self) -> None:
        """每进程至多尝试一次：只对沙箱产物前缀下发桶生命周期过期规则，失败只告警不抛。

        降级的含义（与产物端点「存储不可用就降级成空列表」、导出「失败只告警继续销毁」
        是同一种宽容取向）：规则没下发成的这个进程生命周期内，桶本身、附件上传、产物导出、
        下载全都照常，唯一区别是产物不会按 `SANDBOX_ARTIFACT_RETENTION_DAYS` 天被对象存储
        自动删除——它们会一直留着直到运维在控制台补规则或修权限后重启（重启清零一次性标志）。
        读已有配置失败时尤其不能硬发：`put_bucket_lifecycle_configuration` 是整表替换，
        只含本应用一条的下发会把别人配的规则一并抹掉，所以读失败 = 放弃下发（见
        `_apply_artifact_lifecycle`）。

        一次性标志在第一次 `await` **之前**置位：同一事件循环里的并发 `ensure_bucket` 调用
        在检查与置位之间不让出控制权，不会双双下发；失败也置位，是为了避免每次附件上传都对
        明显不行的存储（权限不足、不支持该接口的网关）重发一次并刷一条告警。代价就是上面说的
        「本进程内不再重试」，重启恢复。
        """
        global _artifact_lifecycle_attempted

        days = settings.sandbox_artifact_retention_days
        if days <= 0:
            return
        if _artifact_lifecycle_attempted:
            return
        _artifact_lifecycle_attempted = True

        prefix = _artifact_lifecycle_prefix()
        if prefix is None:
            logger.warning(
                "跳过沙箱产物生命周期规则：S3_PREFIX=%r 为空或与附件前缀重叠，"
                "按此下发等于整桶过期（会删 attachments/ 下的附件）。请把 S3_PREFIX 配成非空、"
                "且不在 attachments/ 之下的前缀；产物本身不受影响，只是不会自动过期。",
                settings.s3_prefix,
            )
            return

        try:
            client = get_client()
            await asyncio.to_thread(_apply_artifact_lifecycle, client, self.bucket, prefix, days)
        except Exception as exc:  # noqa: BLE001 - 降级：见 docstring，不阻断启动/上传
            logger.warning(
                "设置沙箱产物生命周期规则失败（不阻断启动与上传；本进程内不再重试，"
                "产物不会按 %d 天自动过期，请在对象存储控制台核对规则或补齐权限后重启）: "
                "bucket=%s prefix=%s code=%s",
                days,
                self.bucket,
                prefix,
                _error_code(exc),
                exc_info=True,
            )
            return
        logger.info(
            "已设置沙箱产物生命周期规则: bucket=%s prefix=%s days=%d rule=%s",
            self.bucket,
            prefix,
            days,
            ARTIFACT_LIFECYCLE_RULE_ID,
        )

    async def put_file(self, key: str, path: str, content_type: str) -> None:
        # `upload_file` 会自动选单次 PUT 或分片上传（>8MB），比手写 put_object 稳，也不会单请求超时。
        # 下载时给附件名（而不是键里的 uuid），否则用户看到的是一串十六进制。
        disposition_name = _quote_filename(sanitize_display_name(Path(path).name))
        await self._call(
            "upload_file",
            Filename=str(Path(path)),
            Bucket=self.bucket,
            Key=key,
            ExtraArgs={
                "ContentType": content_type,
                "ContentDisposition": f"attachment; filename*=UTF-8''{disposition_name}",
            },
        )

    async def get_bytes(self, key: str, *, max_bytes: int = DEFAULT_MAX_BYTES) -> bytes:  # noqa: ANN401
        """读取整个对象，超过 `max_bytes` 时抛 `ObjectStoreError`。

        先看 `ContentLength`：声明超限就一个字节都不读（脏对象连带宽都不该占）。
        未声明长度（部分网关的分块响应缺这个头）时按块读，一旦累计超限立刻中止并关 body——
        无上限的 `body.read()` 在键漂移或对象被污染时会让 API 进程 OOM，而同一层的
        `opensandbox.get_file` 已经用 Range 挡住了同类风险。

        残余：声明长度很小、实际流更长时，读回来的数据才暴露真相。这里在读完后再判一次长度，
        至少不会把它当合法结果返回（代价是这段时间的内存已经花掉了）。
        """
        response = await self._call("get_object", Bucket=self.bucket, Key=key)
        body = response["Body"]
        try:
            declared = response.get("ContentLength")
            if declared is not None:
                size = int(declared)
                if size > max_bytes:
                    raise ObjectStoreError(
                        f"对象过大：{key!r} 声明 {size} 字节，超过上限 {max_bytes} 字节，已拒绝读取。"
                    )
                data = await asyncio.to_thread(body.read)
                if len(data) > max_bytes:
                    raise ObjectStoreError(f"对象过大：{key!r} 实际返回 {len(data)} 字节，超过上限 {max_bytes} 字节。")
                return data

            def read_capped() -> bytes:
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = body.read(_READ_CHUNK_BYTES)
                    if not chunk:
                        return b"".join(chunks)
                    total += len(chunk)
                    if total > max_bytes:
                        # 中止：已读的部分直接丢掉，不返回截断结果（截断的 JSON/归档只会在下游炸）
                        raise ObjectStoreError(f"对象过大：{key!r} 未声明长度，读取超过上限 {max_bytes} 字节，已中止。")
                    chunks.append(chunk)

            return await asyncio.to_thread(read_capped)
        finally:
            # 异常路径也要关 body：不关会占着连接池里的连接，直到连接被回收。
            await asyncio.to_thread(body.close)

    async def delete(self, key: str) -> None:
        # S3 的 DeleteObject 对不存在的键返回 204，天然幂等
        await self._call("delete_object", Bucket=self.bucket, Key=key)

    async def exists(self, key: str) -> bool:
        client = get_client()

        def run() -> bool:
            try:
                client.head_object(Bucket=self.bucket, Key=key)
                return True
            except Exception as exc:  # noqa: BLE001
                if _error_code(exc) in {"404", "NoSuchKey", "NotFound"}:
                    return False
                raise

        try:
            return await asyncio.to_thread(run)
        except Exception as exc:  # noqa: BLE001
            raise ObjectStoreError("检查对象是否存在失败。") from exc

    async def stat_size(self, key: str) -> int | None:
        client = get_client()

        def run() -> int | None:
            try:
                response = client.head_object(Bucket=self.bucket, Key=key)
            except Exception as exc:  # noqa: BLE001
                if _error_code(exc) in {"404", "NoSuchKey", "NotFound"}:
                    return None
                raise
            size = response.get("ContentLength")
            return int(size) if size is not None else None

        try:
            return await asyncio.to_thread(run)
        except Exception as exc:  # noqa: BLE001
            raise ObjectStoreError("读取对象大小失败。") from exc

    async def presigned_get_url(self, key: str, expires_in: int) -> str:
        client = get_client()
        try:
            return await asyncio.to_thread(
                client.generate_presigned_url,
                "get_object",
                Params={"Bucket": self.bucket, "Key": key},
                ExpiresIn=expires_in,
            )
        except Exception as exc:  # noqa: BLE001
            raise ObjectStoreError("生成下载链接失败。") from exc

    async def health(self) -> tuple[bool, str]:
        """就绪探针：只 head 一次桶。

        不 list 对象：几十万个键在权限与性能上都是负担，而探针只回答「凭据有效且桶可达」。
        """
        try:
            client = get_client()
        except StorageNotConfigured:
            return False, "not_configured"
        try:
            await asyncio.to_thread(client.head_bucket, Bucket=self.bucket)
        except Exception as exc:  # noqa: BLE001
            return False, _error_code(exc) or type(exc).__name__
        return True, ""


def _error_code(exc: BaseException) -> str:
    """从 botocore 的 `ClientError` 里取错误码；其他异常退回异常类名。"""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error = response.get("Error")
        if isinstance(error, dict):
            return str(error.get("Code") or "")
        metadata = response.get("ResponseMetadata")
        if isinstance(metadata, dict) and metadata.get("HTTPStatusCode"):
            return str(metadata["HTTPStatusCode"])
    return type(exc).__name__


def _quote_filename(name: str) -> str:
    """按 RFC 5987 编码 Content-Disposition 里的文件名。"""
    from urllib.parse import quote

    return quote(name, safe="")


def get_object_store() -> S3ObjectStore:
    """取共享的对象存储实例（无状态，可安全复用）。"""
    return S3ObjectStore()
