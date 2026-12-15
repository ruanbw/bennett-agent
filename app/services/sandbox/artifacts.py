"""销毁前把 workspace 导出到对象存储：机器可以重建，用户算出来的结果不行。
导出失败也要继续销毁（否则对象存储抖一下就永久占着内存）；导出必须有硬上限，超限退化成清单。
清单先写、归档后写：归档超预算或读不回来时，清单就是这次导出的产物，不能跟大文件一起被放弃。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import uuid

from app.config import settings
from app.services.sandbox.base import SandboxError, SandboxProvider
from app.services.sandbox.lease import LeaseView
from app.services.storage import ObjectStoreError, get_object_store
from app.services.storage.base import _validate_key

logger = logging.getLogger(__name__)

#: 每次导出在沙箱内的归档路径前缀。必须带本次调用的随机后缀：同一个租约并发 export-now
#: （或与回收导出重叠）共用一个固定路径会互相写坏同一个 gzip，最后还可能把损坏的归档当成功上传。
ARCHIVE_PATH_PREFIX = "/tmp/bennett-workspace-"

#: 清单最多列多少条。它只是给用户的线索，不是完整索引。
MAX_MANIFEST_ENTRIES = 200


def _new_archive_path() -> str:
    """本次导出专用的归档路径：并发调用各写各的，不会截断/交错彼此的 tar 流。"""
    return f"{ARCHIVE_PATH_PREFIX}{uuid.uuid4().hex}.tar.gz"


async def export_workspace(provider: SandboxProvider, lease: LeaseView, *, workdir: str) -> str | None:
    """把 workspace 打包上传，返回对象存储 key；失败返回 None。
    `provider_ref` 为空（还在 provisioning）时直接返回 None：没有机器可导出。
    """
    if not lease.provider_ref:
        return None

    from app.services.sandbox.base import owner_tag

    owner = owner_tag(lease.user_id)
    limit = max(1, settings.sandbox_artifact_max_bytes)
    archive_path = _new_archive_path()

    try:
        size = await _workspace_size(provider, lease.provider_ref, workdir, owner, archive_path)
    except SandboxError as exc:
        logger.warning("沙箱产物：读取体积失败 (lease=%s)：%s", lease.id, exc)
        return None

    if size is None or size > limit:
        # 太大或量不出来都只导清单：把「读不到」当成「很小」正是会把控制面读爆的那一次。
        return await _export_manifest(provider, lease, workdir, owner, size=size, over_limit=True)

    # 清单先落盘：它体积恒定，归档超预算或读不回来时用户至少还能看到「有什么」。
    try:
        manifest = await _export_manifest(provider, lease, workdir, owner, size=size)
    except SandboxError as exc:
        logger.warning("沙箱产物：写清单失败，继续尝试归档 (lease=%s)：%s", lease.id, exc)
        manifest = None

    return await _export_archive(
        provider, lease, workdir, owner, size=size, fallback=manifest, archive_path=archive_path
    )


async def _workspace_size(
    provider: SandboxProvider, ref: str, workdir: str, owner: str, archive_path: str
) -> int | None:
    result = await provider.exec(
        ref,
        f"du -sb --exclude={archive_path} {workdir} 2>/dev/null | cut -f1",
        timeout_s=30,
        workdir=workdir,
        owner_tag=owner,
    )
    text = (result.stdout or "").strip().splitlines()
    if not text:
        return None
    try:
        return int(text[0].strip())
    except ValueError:
        return None


async def _export_manifest(
    provider: SandboxProvider,
    lease: LeaseView,
    workdir: str,
    owner: str,
    *,
    size: int | None,
    over_limit: bool = False,
) -> str | None:
    """导出文件清单：「有总比没有好」的降级路径，也是归档超预算时的唯一产物。"""
    result = await provider.exec(
        ref=lease.provider_ref or "",
        command=(
            f"find {workdir} -type f -printf '%s\\t%p\\n' 2>/dev/null | sort -rn | head -n {MAX_MANIFEST_ENTRIES}"
        ),
        timeout_s=60,
        workdir=workdir,
        owner_tag=owner,
    )
    header = (
        "工作目录超过导出上限，以下只是文件清单（按大小降序）。\n"
        if over_limit
        else "工作目录文件清单（按大小降序）。\n"
    )
    if size is not None:
        header += f"总量约 {size} 字节。\n"
    body = header + (result.stdout or "")

    key = _artifact_key(lease, "manifest.txt")
    return await _upload(key, body.encode(), "text/plain; charset=utf-8")


async def _export_archive(
    provider: SandboxProvider,
    lease: LeaseView,
    workdir: str,
    owner: str,
    *,
    size: int,
    fallback: str | None,
    archive_path: str,
) -> str | None:
    ref = lease.provider_ref or ""
    try:
        packed = await provider.exec(
            ref,
            # `-C workdir .`：归档里是相对路径，解包不会把宿主绝对路径带进去。
            f"tar czf {archive_path} -C {workdir} . 2>/dev/null && stat -c%s {archive_path}",
            timeout_s=120,
            workdir=workdir,
            owner_tag=owner,
        )
        if packed.exit_code not in (0, None) or packed.timed_out:
            logger.warning("沙箱产物：打包失败 (lease=%s) exit=%s", lease.id, packed.exit_code)
            return fallback

        # 压缩后通常更小；给 1.5 倍余量，但最终仍由配置上限兜住。
        budget = min(settings.sandbox_artifact_max_bytes, int(size * 1.5) + 1024 * 1024)
        archive_size = _parse_size(packed.stdout)
        if archive_size is not None and archive_size > budget:
            # 归档超出读回预算：清单已经落盘，它就是这次导出的产物。
            logger.info("沙箱产物：归档 %d 字节超过预算 %d，只保留清单 (lease=%s)", archive_size, budget, lease.id)
            return fallback
        try:
            blob = await provider.get_file(ref, archive_path, max_bytes=budget, owner_tag=owner)
        except SandboxError as exc:
            logger.warning("沙箱产物：取回归档失败 (lease=%s)：%s", lease.id, exc)
            return fallback

        uploaded = await _upload(_artifact_key(lease, "workspace.tar.gz"), blob, "application/gzip")
        return uploaded or fallback
    finally:
        await _remove_archive(provider, ref, archive_path, owner, workdir)


async def _remove_archive(provider: SandboxProvider, ref: str, archive_path: str, owner: str, workdir: str) -> None:
    """删掉本次导出在沙箱里留下的归档。清理失败只告警：导出／销毁结果不能被它改写。"""
    try:
        await provider.exec(ref, f"rm -f {archive_path}", timeout_s=30, workdir=workdir, owner_tag=owner)
    except Exception:  # noqa: BLE001 - 清理是尽力而为，见 docstring
        logger.warning("沙箱产物：清理归档失败 (path=%s)", archive_path, exc_info=True)


def _parse_size(stdout: str | None) -> int | None:
    """`stat -c%s` 的输出；拿不到或不是整数时返回 None（当作未知，交给 `get_file` 的上限判定）。"""
    text = (stdout or "").strip().splitlines()
    if not text:
        return None
    try:
        return int(text[0].strip())
    except ValueError:
        return None


async def _upload(key: str, data: bytes, content_type: str) -> str | None:
    """上传字节。对象存储未配置或抖动时只告警——销毁不能被它挡住。"""
    # `get_object_store()` 只构造实例、不碰凭据，缺配置的异常要到第一次调用才抛
    # （`StorageNotConfigured` 是 `ObjectStoreError` 的子类，由下面的分支接住）。
    store = get_object_store()

    directory = None
    try:
        # 接口只收本地路径，所以落一次临时文件，用后即删。
        # 文件名必须就是最终的下载名：`put_file` 用 `Path(path).name` 拼 Content-Disposition，
        # 用 `mkstemp` 的临时名会让用户把 `workspace.tar.gz` 下载成 `sbx-artifact-XXXX`。
        directory = tempfile.mkdtemp(prefix="sbx-artifact-")
        path = os.path.join(directory, key.rsplit("/", 1)[-1])
        with open(path, "wb") as handle:
            handle.write(data)
        await store.put_file(key, path, content_type)
        return key
    except (ObjectStoreError, OSError) as exc:
        logger.warning("沙箱产物：上传失败 (key=%s)：%s", key, exc)
        return None
    finally:
        if directory:
            await asyncio.to_thread(shutil.rmtree, directory, ignore_errors=True)


def _artifact_key(lease: LeaseView, filename: str) -> str:
    """对象键：`{S3_PREFIX}/{user_id}/{lease_id}/{filename}`。
    带 lease_id 是因为同一会话会重建多次环境（`sandbox_reset`），否则后一次导出会覆盖前一次。
    前缀在这里拼而不是在 `S3ObjectStore` 里：键只有这一个生产者，两处各拼一次会变成
    `sandbox/sandbox/…`，而 `S3_PREFIX` 必须真的生效——按前缀授权的最小权限桶策略依赖它。
    生成后立刻 `_validate_key`：自建网关/反代可能把桶挂成本地目录，`../` 与空段会写到桶外。
    """
    prefix = settings.s3_prefix.strip("/")
    name = f"{lease.user_id}/{lease.id}/{filename}"
    key = f"{prefix}/{name}" if prefix else name
    _validate_key(key)
    return key
