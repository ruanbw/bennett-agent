"""附件的存储与解析。

## 为什么先落临时文件再存对象

上传、校验、写对象存储需要同一串字节，而最坏情况下一次 10MB。全部读进内存的写法在
并发上传时会直接把单进程打爆（多 worker 各自一份）。这里流式写入临时文件，内存占用与
文件大小无关；写对象存储后再删临时文件。

## 对象键

`attachments/<user_id>/<attachment_id>.<ext>`：只由服务端生成的两段 UUID 与规范扩展名拼成，
用户文件名只进数据库的 `filename` 列。文件名里的 `../`、控制字符或超长中文永远碰不到键。

## 权限

所有查询都带 `user_id`：附件是用户私有的，管理员也看不到别人的文件。下载端点按
`(id, user_id)` 取行，再用行里的 `storage_key` 读对象——绝不让请求方提供键。
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import uuid
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import Attachment
from app.services.attachments.validators import (
    KIND_IMAGE,
    KIND_TEXT,
    SNIFF_BYTES,
    AttachmentValidationError,
    decode_text,
    detect_attachment,
    max_bytes_for,
)
from app.services.storage import ObjectNotFound, get_object_store

logger = logging.getLogger(__name__)

#: 附件对象键的固定前缀。与沙箱产物（`s3_prefix`）分开：两者的生命周期与回收策略不同，
#: 混在同一个前缀下会让「清理沙箱产物」的运维脚本误删聊天附件。
ATTACHMENT_KEY_PREFIX = "attachments"

#: 图片在上下文里的粗估 token。各家视觉编码器不同（OpenAI 低细节固定 85，高细节按瓦片），
#: 取 1600 覆盖常见「1024px 级别」图片；估算偏高是安全方向。
IMAGE_TOKENS_ESTIMATE = 1600


class AttachmentTooLarge(AttachmentValidationError):
    """文件超过该类别的字节上限。"""


class AttachmentQuotaExceeded(AttachmentValidationError):
    """用户的附件总量 / 条数超出配额。"""


class AttachmentInUseError(ValueError):
    """附件已被对话引用过，不能删除：删掉会让引用它的历史消息永久无法发送。"""


@dataclass(frozen=True)
class ResolvedAttachment:
    """一条可直接交给模型 / 拼进 prompt 的附件。"""

    id: uuid.UUID
    filename: str
    content_type: str
    kind: str
    size_bytes: int
    text: str | None = None
    data: bytes | None = None


def storage_key_for(user_id: uuid.UUID, attachment_id: uuid.UUID, extension: str) -> str:
    """生成对象键。两个 UUID 都由服务端生成，扩展名来自白名单（见 validators）。"""
    suffix = f".{extension}" if extension else ""
    return f"{ATTACHMENT_KEY_PREFIX}/{user_id}/{attachment_id}{suffix}"


async def create_attachment(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    filename: str,
    chunks: AsyncIterator[bytes],
) -> Attachment:
    """收下一个上传流：流式落盘 → 类型/大小校验 → 对象存储 → 建元数据行。

    `chunks` 是请求体的异步迭代器。抛 `AttachmentValidationError`（用户错误）、
    `StorageNotConfigured` / `ObjectStoreError`（部署问题）。
    """
    tmp_path = ""
    stored_key: str | None = None
    committed = False
    try:
        tmp_path, size, head = await _spool_to_temp(chunks)
        detected = detect_attachment(filename, head)

        limit = max_bytes_for(detected.kind)
        if size > limit:
            raise AttachmentTooLarge(
                f"文件超过上限 {limit / 1024:.0f} KB。"
                if detected.kind == KIND_TEXT
                else f"图片超过上限 {limit / (1024 * 1024):.0f} MB。"
            )
        await _enforce_quota(session, user_id, size)
        # 配额查询会让 SQLAlchemy 签出一条数据库连接，并持有到下一次 commit。后面是
        # ensure_bucket + put_file 的 S3 I/O，慢存储时一条上传能占住连接几十秒；20 个并发
        # 上传就能把连接池（10+10）耗光，把存储抖动放大成全站 500。这里先结束只读事务，
        # 元数据行在对象写成功之后再用第二个事务插入。
        await session.commit()
        token_estimate = IMAGE_TOKENS_ESTIMATE
        if detected.kind == KIND_TEXT:
            text = await _read_text_file(tmp_path)
            token_estimate = estimate_text_tokens(text)

        attachment_id = uuid.uuid4()
        stored_key = storage_key_for(user_id, attachment_id, detected.extension)
        store = get_object_store()
        await store.ensure_bucket()
        await store.put_file(stored_key, tmp_path, detected.content_type)

        record = Attachment(
            id=attachment_id,
            user_id=user_id,
            filename=detected.filename,
            content_type=detected.content_type,
            kind=detected.kind,
            size_bytes=size,
            token_estimate=token_estimate,
            storage_key=stored_key,
        )
        session.add(record)
        try:
            await session.commit()
        except SQLAlchemyError:
            await session.rollback()
            raise
        # 从这一刻起对象有了元数据行：即使后面的 refresh 失败也不能回删对象，
        # 否则数据库里会留下一条指向不存在对象的死链（用户每次预览都 503）。
        committed = True
        await session.refresh(record)
        logger.info(
            "附件已入库: id=%s user=%s kind=%s size=%d",
            record.id,
            user_id,
            record.kind,
            record.size_bytes,
        )
        return record
    except BaseException:
        # 只有「对象已写成功、元数据没落库」才需要回删；否则会留下永远无法被引用的孤儿对象。
        if stored_key is not None and not committed:
            await _delete_object_quietly(stored_key)
        raise
    finally:
        _unlink_quietly(tmp_path)


async def _enforce_quota(session: AsyncSession, user_id: uuid.UUID, incoming_size: int) -> None:
    """按用户限制附件总字节与条数。

    只查元数据（`size_bytes` 在上传时已经算好），不碰对象存储。并发上传时可能短暂超出
    一两个文件的大小——这是有意的取舍：为严格配额加行锁会让所有上传串行化，代价远大于
    「偶尔多占 10MB，下一轮回收/删除后自然回落」。
    """
    count, total = (
        await session.execute(
            select(func.count(Attachment.id), func.coalesce(func.sum(Attachment.size_bytes), 0)).where(
                Attachment.user_id == user_id
            )
        )
    ).one()
    if int(count) >= settings.attachment_max_files_per_user:
        raise AttachmentQuotaExceeded(
            f"附件数量已达上限（{settings.attachment_max_files_per_user} 个）。"
            "已被对话引用的附件不能删除；请删除尚未使用的附件，或联系管理员调高配额。"
        )
    total_mb = settings.attachment_max_total_bytes_per_user / (1024 * 1024)
    if int(total) + incoming_size > settings.attachment_max_total_bytes_per_user:
        raise AttachmentQuotaExceeded(
            f"附件总容量已达上限（{total_mb:.0f} MB）。"
            "已被对话引用的附件不能删除；请删除尚未使用的附件，或联系管理员调高配额。"
        )


async def _spool_to_temp(chunks: AsyncIterator[bytes]) -> tuple[str, int, bytes]:
    """把上传流写进临时文件，返回 `(路径, 字节数, 头部字节)`；调用方负责删除文件。

    超限时立刻中止并删除：先收完再判断等于允许任何人用超大 body 把磁盘写满。这里用
    `attachment_max_bytes` 作为绝对上限（文本的上限更小，等类型判定完再卡一道）。
    """
    head = b""
    size = 0
    path = ""
    # 绝对上限取两者较大值：类型要等头部到了才知道，若图片上限被配得比文本还小，
    # 用图片上限当硬上限会把合法文本提前拒掉。
    hard_limit = max(settings.attachment_max_bytes, settings.attachment_max_text_bytes)

    try:
        fd, path = await asyncio.to_thread(tempfile.mkstemp, prefix="bennett-attachment-", suffix=".bin")
        with os.fdopen(fd, "wb") as stream:
            async for chunk in chunks:
                if not chunk:
                    continue
                size += len(chunk)
                if size > hard_limit:
                    raise AttachmentTooLarge(f"文件超过上限 {hard_limit / (1024 * 1024):.0f} MB。")
                if len(head) < SNIFF_BYTES:
                    head += chunk[: SNIFF_BYTES - len(head)]
                await asyncio.to_thread(stream.write, chunk)
    except BaseException:
        _unlink_quietly(path)
        raise

    if size == 0:
        _unlink_quietly(path)
        raise AttachmentValidationError("文件是空的。")
    return path, size, head


async def _read_text_file(path: str) -> str:
    """整份解码一次，确认是 UTF-8 并返回文本。文件最大 256KB，代价可以忽略。"""
    data = await asyncio.to_thread(_read_file, path)
    return decode_text(data)


def estimate_text_tokens(text: str) -> int:
    """文本附件的 token 估算。

    复用对话预算的同一份估算器（按文字类型分档），而不是用字节数：UTF-8 中文一字
    三字节，按字节数会把 256KB 的文本估成 26 万 token（实际约 8.5 万），足以让一条
    128k 窗口的会话被误判超限。函数内 import 是为了避开模块级循环。
    """
    from app.services.token_budget import estimate_tokens

    return max(1, estimate_tokens(text))


def _read_file(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _unlink_quietly(path: str) -> None:
    """删除临时文件；失败只记 debug（不能盖掉真正的异常）。"""
    if not path:
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError:
        logger.debug("清理附件临时文件失败: %s", path, exc_info=True)


async def _delete_object_quietly(key: str) -> None:
    try:
        await get_object_store().delete(key)
    except Exception:  # noqa: BLE001 - 回滚是尽力而为，不能盖住原始异常
        logger.warning("回滚附件对象失败（将成为孤儿对象）: key=%s", key, exc_info=True)


async def get_attachment(session: AsyncSession, user_id: uuid.UUID, attachment_id: uuid.UUID) -> Attachment | None:
    """按 `(id, user_id)` 取元数据。双条件是硬性的：只按 id 查会让拿到别人 id 的人读到文件。"""
    return await session.scalar(select(Attachment).where(Attachment.id == attachment_id, Attachment.user_id == user_id))


async def delete_attachment(
    session: AsyncSession, *, user_id: uuid.UUID, attachment_id: uuid.UUID
) -> Attachment | None:
    """删除用户自己的一条**未使用**附件，释放配额；不存在或不属于当前用户都返回 `None`。

    按 `(id, user_id)` 双条件取行（同 `get_attachment`），不区分「不存在」与「不是你的」。
    已被聊天引用过（`used_at` 非空）的附件拒绝删除：历史消息还会按 id 回放它，
    删了之后每一轮都会因「附件不存在」失败，是一条永久死路。抛 `AttachmentInUseError`。
    删除顺序与孤儿回收（`db/maintenance.py:cleanup_unused_attachments`）一致：先删行并
    提交，再删对象——对象删除失败只记 warning 留下孤儿对象，不能让已成功的删除失败。
    返回被删行；行在 commit 后已过期，调用方只应判 `None` 与否，不要再读其属性。
    """
    record = await get_attachment(session, user_id, attachment_id)
    if record is None:
        return None
    if record.used_at is not None:
        raise AttachmentInUseError(
            "该附件已被对话引用，不能删除：删除会让引用它的历史消息永久无法发送。如要释放配额，请删除尚未使用的附件。"
        )
    storage_key = record.storage_key
    await session.delete(record)
    await session.commit()
    await _delete_object_quietly(storage_key)
    return record


async def resolve_attachment_rows(
    session: AsyncSession,
    user_id: uuid.UUID,
    attachment_ids: Iterable[uuid.UUID],
) -> dict[uuid.UUID, Attachment]:
    """取本轮引用到的全部附件元数据，并标记「已被使用」。

    缺任何一条都抛 `AttachmentValidationError`：静默跳过会让模型收到一条「带图」的
    用户消息却没有图，用户完全无法从回答里看出发生了什么。标记 used_at 用同一条
    UPDATE，避免逐行写；它只影响孤儿回收，不参与授权。
    """
    ids = list(dict.fromkeys(attachment_ids))
    if not ids:
        return {}
    # FOR UPDATE 与回收循环的 `DELETE ... WHERE used_at IS NULL` 串行：否则回收可以先按
    # 「未使用」选中这一行、删掉对象，再让本次 UPDATE 落空，用户刚发送的附件就永久读不到。
    # 锁只覆盖这次短事务；读对象存储在 commit 之后，不在锁内。
    rows = list((await session.scalars(select(Attachment).where(Attachment.id.in_(ids)).with_for_update())).all())
    owned = {row.id: row for row in rows if row.user_id == user_id}
    if len(owned) != len(ids):
        missing = len(ids) - len(owned)
        raise AttachmentValidationError(f"有 {missing} 个附件不存在或不属于当前账号，请重新上传后再发送。")

    await session.execute(
        update(Attachment)
        .where(Attachment.id.in_(list(owned)), Attachment.used_at.is_(None))
        .values(used_at=datetime.now(timezone.utc))
    )
    await session.commit()
    return owned


async def load_attachment_contents(rows: Iterable[Attachment]) -> dict[uuid.UUID, ResolvedAttachment]:
    """读取附件内容并解码。

    图片保持原始字节；文本在这里解码成 str（上传时已经验证过 UTF-8）。文本读取上限是
    `attachment_max_text_bytes`，图片是 `attachment_max_bytes`；用错上限会把一张正常图片
    判成「对象过大」。
    """
    store = get_object_store()
    resolved: dict[uuid.UUID, ResolvedAttachment] = {}
    for row in rows:
        try:
            if row.kind == KIND_IMAGE:
                data = await store.get_bytes(row.storage_key, max_bytes=settings.attachment_max_bytes)
                resolved[row.id] = ResolvedAttachment(
                    id=row.id,
                    filename=row.filename,
                    content_type=row.content_type,
                    kind=row.kind,
                    size_bytes=row.size_bytes,
                    data=data,
                )
            elif row.kind == KIND_TEXT:
                data = await store.get_bytes(row.storage_key, max_bytes=settings.attachment_max_text_bytes)
                resolved[row.id] = ResolvedAttachment(
                    id=row.id,
                    filename=row.filename,
                    content_type=row.content_type,
                    kind=row.kind,
                    size_bytes=row.size_bytes,
                    text=decode_text(data),
                )
            else:  # pragma: no cover - 库层 CHECK 兜住，这里只是不让未来新增类型静默丢失
                raise AttachmentValidationError(f"附件 {row.filename} 的类型暂不支持。")
        except AttachmentValidationError:
            raise
        except ObjectNotFound as exc:
            # 行还在、对象没了：重试同一条消息不会变好，必须让用户重新上传。
            raise AttachmentValidationError(f"附件 {row.filename} 已失效，请重新上传。") from exc
        # 对象存储的失败（未配置 / 网络 / 桶权限）原样上抛：这是可重试的部署问题，
        # 不能包装成「附件已失效，请重新上传」——用户重传同样会失败，而真正该做的是
        # 等存储恢复或找运维。
    return resolved


def estimate_attachment_tokens(row: Attachment) -> int:
    """单条附件的 token 估算（上传时算好、存在行上）。

    不在预算预检时读对象存储：为了估 token 先把几十 MB 图片拉下来，等于把守卫本身
    变成故障源。
    """
    return row.token_estimate


__all__ = [
    "ATTACHMENT_KEY_PREFIX",
    "IMAGE_TOKENS_ESTIMATE",
    "AttachmentQuotaExceeded",
    "AttachmentTooLarge",
    "ResolvedAttachment",
    "create_attachment",
    "delete_attachment",
    "estimate_attachment_tokens",
    "get_attachment",
    "load_attachment_contents",
    "resolve_attachment_rows",
    "storage_key_for",
]
