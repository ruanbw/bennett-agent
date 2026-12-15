"""聊天附件接口：上传原件、按 id 读取与删除。

## 为什么是原始 body，不是 multipart

`multipart/form-data` 需要一个额外依赖（python-multipart）并多一层解析，而这里只需要
「一串字节 + 一个文件名」。前端直接 `fetch(url, {body: file})`，文件名走查询参数，
请求体就是原文件本身——流式读取、大小上限、魔数嗅探都能在这一层完成。

## 权限边界

三个端点都在 `current_active_user` 之下，且查询一律带 `user_id`：附件是用户私有的，
管理员也看不到别人的文件。下载不让请求方提供对象键，只接受附件 id，键从数据库行里取。

## 错误码

- 400：文件本身不合法（类型、编码、空文件）——用户改文件即可；
- 404：附件不存在，或不属于当前用户（不区分两者，避免探测）；
- 409：上传配额超限，或要删除的附件已被对话引用（删了会让历史消息永久失败）；
- 413：超过单文件上限；
- 503：对象存储不可用——运维问题，不是用户的错。
"""

from __future__ import annotations

import logging
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.rate_limit import make_limiter, too_many
from app.config import settings
from app.db import User, get_async_session
from app.services.attachments import (
    KIND_IMAGE,
    AttachmentInUseError,
    AttachmentQuotaExceeded,
    AttachmentTooLarge,
    AttachmentValidationError,
    create_attachment,
    get_attachment,
)
from app.services.attachments import delete_attachment as delete_attachment_record
from app.services.attachments.validators import disposition_filename
from app.services.auth import current_active_user
from app.services.storage import ObjectNotFound, ObjectStoreError, StorageNotConfigured, get_object_store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/attachments", tags=["attachments"])

#: 上传限流器。与对话限流分开命名空间（键前缀 `attachment:`），否则两个功能共享同一份
#: 每分钟配额——发 10 条消息之后连图都传不上去。
_limiter: object | None = None


def get_attachment_limiter():  # noqa: ANN201
    """取上传限流器；配额变化时重建（让测试改 settings 后立即生效）。"""
    global _limiter
    _limiter = make_limiter(_limiter, max(settings.attachment_rate_limit_per_minute, 1))
    return _limiter


async def enforce_attachment_rate_limit(user: User = Depends(current_active_user)) -> None:  # noqa: B008
    """按账号限制上传次数。配额为 0 时直接放行，但登录要求仍然成立。"""
    if settings.attachment_rate_limit_per_minute <= 0:
        return
    limiter = get_attachment_limiter()
    allowed, retry_after = await limiter.acheck(f"attachment:user:{user.id}")
    if not allowed:
        raise too_many(retry_after, limit=limiter.limit)


class AttachmentRead(BaseModel):
    """上传成功的回执。附件在聊天里只按 `id` 引用，其余字段用于 UI 展示。"""

    id: uuid.UUID
    name: str
    content_type: str
    size: int
    kind: str


def _to_read(record) -> AttachmentRead:  # noqa: ANN001 - ORM 行，避免在 API 层 import 具体模型
    return AttachmentRead(
        id=record.id,
        name=record.filename,
        content_type=record.content_type,
        size=record.size_bytes,
        kind=record.kind,
    )


@router.post(
    "",
    response_model=AttachmentRead,
    status_code=status.HTTP_201_CREATED,
    summary="上传聊天附件（原件写入对象存储）",
    dependencies=[Depends(enforce_attachment_rate_limit)],
)
async def upload_attachment(
    request: Request,
    filename: str = Query(..., min_length=1, max_length=300, description="原始文件名（仅用于展示与类型判定）"),
    user: User = Depends(current_active_user),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> AttachmentRead:
    """接收原始请求体并落对象存储。

    先看 `Content-Length`：声明超限就一个字节都不读，省掉一次无意义的磁盘写入。没有
    声明长度（分块传输）时由服务层边写边计数，超限立刻中止。
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            # 预检只能用一个「类型未知时也不会误杀」的上限：图片与文本是两条独立配置，
            # 只按图片上限判会把合法的更大的文本提前 413。per-kind 的精确判定在服务层
            # 读完魔数之后做。
            declared_limit = max(settings.attachment_max_bytes, settings.attachment_max_text_bytes)
            if int(declared) > declared_limit:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail=f"附件超过单文件上限 {declared_limit / (1024 * 1024):.0f} MB。",
                )
        except ValueError:
            pass  # 非法长度交给后续流式读取与框架处理

    try:
        record = await create_attachment(
            session,
            user_id=user.id,
            filename=filename,
            chunks=request.stream(),
        )
    except AttachmentTooLarge as exc:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)) from exc
    except AttachmentQuotaExceeded as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except AttachmentValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except StorageNotConfigured as exc:
        logger.error("附件上传失败：对象存储未配置", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="附件存储暂不可用，请稍后重试或联系管理员。",
        ) from exc
    except ObjectStoreError as exc:
        logger.error("附件上传失败：对象存储错误", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="附件存储暂不可用，请稍后重试。",
        ) from exc

    return _to_read(record)


@router.get(
    "/{attachment_id}",
    summary="读取附件原件（按登录用户鉴权）",
    response_class=Response,
)
async def download_attachment(
    attachment_id: uuid.UUID,
    user: User = Depends(current_active_user),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> Response:
    """返回附件字节。

    直接代理而不是给预签名直链：`<img src>` 一旦跳到对象存储域，浏览器就不再带应用
    的 cookie，私有桶要么开公共读、要么给每个缩略图单独换链接。附件最大 10MB，代理
    的带宽成本可控，换来的是「一条 URL + 会话 cookie」这一种访问模型。

    `Content-Disposition` 用 `inline`：用户点开图片/文本应当直接预览；文件名按 RFC 5987
    编码，中文名不会变成乱码。
    """
    record = await get_attachment(session, user.id, attachment_id)
    if record is None:
        # 不区分「不存在」与「不是你的」：两种都返回 404，避免用 id 探测别人的附件。
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="附件不存在")

    max_bytes = settings.attachment_max_bytes if record.kind == KIND_IMAGE else settings.attachment_max_text_bytes
    try:
        data = await get_object_store().get_bytes(record.storage_key, max_bytes=max_bytes)
    except ObjectNotFound as exc:
        # 对象已经不在桶里（生命周期规则、桶迁移、回收竞态）：重试不会变好。
        logger.warning("附件对象已丢失: id=%s", attachment_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="附件不存在或已失效，请重新上传。",
        ) from exc
    except (StorageNotConfigured, ObjectStoreError) as exc:
        logger.error("附件下载失败: id=%s", attachment_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="附件存储暂不可用。",
        ) from exc

    encoded_name = quote(disposition_filename(record.filename), safe="")
    return Response(
        content=data,
        media_type=record.content_type,
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{encoded_name}",
            # 内容按 id 不可变，可以缓存；`private` 防止共享缓存把私有附件发给别人。
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete(
    "/{attachment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除自己的聊天附件（释放配额）",
)
async def delete_attachment(
    attachment_id: uuid.UUID,
    user: User = Depends(current_active_user),  # noqa: B008
    session: AsyncSession = Depends(get_async_session),  # noqa: B008
) -> Response:
    """删除一条尚未使用的附件并释放配额。

    不存在与不属于当前用户一律 404（同下载端点，避免用 id 探测别人的附件）。
    已被对话引用（`used_at` 非空）的附件回 409：历史消息还按 id 回放它，删掉后
    每一轮都会因「附件不存在」失败。404 与 409 的区分不变：先按归属取行，再判引用。
    对象删除失败只在服务层记 warning，不影响 204：行已经删掉，桶里至多留孤儿对象。
    """
    try:
        deleted = await delete_attachment_record(session, user_id=user.id, attachment_id=attachment_id)
    except AttachmentInUseError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if deleted is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="附件不存在")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
