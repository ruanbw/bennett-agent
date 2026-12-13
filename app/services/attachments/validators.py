"""附件类型判定：扩展名与内容双匹配。

只看扩展名，`payload.exe` 改名成 `photo.png` 会被当成图片写进存储并交给模型；只看内容，
纯文本 / Markdown 没有魔数，浏览器也常把一切非标准类型报成 `application/octet-stream`。
所以两边都查，任一不匹配就拒绝。

图片只接受模型上游普遍支持的四种栅格格式（PNG / JPEG / GIF / WebP）。**不接受 SVG**：
它是可执行脚本的 XML，浏览器直接打开就能在应用源下跑，而作为附件它没有任何上游会当图片
去理解。PDF / Office 文档也不在这里：它们需要解析器或上游的文件接口，属于下一层能力。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.config import settings
from app.services.storage import sanitize_display_name

KIND_IMAGE = "image"
KIND_TEXT = "text"

#: 嗅探时读取的头部字节数：四种图片魔数都落在前 12 字节内。
SNIFF_BYTES = 512

#: 图片扩展名 → 规范 MIME。判定以内容为准，扩展名只用来确认「用户和我理解的是同一种」。
IMAGE_MIME_BY_EXTENSION: dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}

#: 文本附件允许的扩展名。都是「纯文本，内联进 prompt 不会误导模型」的类型，
#: 代码与配置类扩展名同样是纯文本内联，不改变内容校验（嗅探 + UTF-8 解码仍逐项查）；
#: HTML / SVG 明确排除：它们的文本形态是标记语言，内联后模型会把标签当内容读。
TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        "txt",
        "md",
        "markdown",
        "csv",
        "json",
        "log",
        "yml",
        "yaml",
        "xml",
        "tsv",
        "py",
        "ts",
        "tsx",
        "js",
        "jsx",
        "mjs",
        "cjs",
        "go",
        "rs",
        "java",
        "c",
        "h",
        "cpp",
        "cc",
        "hpp",
        "cs",
        "rb",
        "php",
        "swift",
        "kt",
        "kts",
        "scala",
        "sql",
        "sh",
        "bash",
        "zsh",
        "toml",
        "ini",
        "cfg",
        "conf",
        "vue",
    }
)

#: 展示名里允许的字符数。与 `sanitize_display_name` 的上限一致，超长时由它截断。
_MAX_NAME_CHARS = 200

#: 控制字符（除换行/制表）占比超过这个比例就按二进制处理。与旧上传校验同一条经验：
#: GBK 中文的字节都 ≥0x80，不能按「可打印 ASCII 占比」判，否则正常中文文本会被误杀。
_BINARY_CONTROL_RATIO = 0.05


class AttachmentValidationError(ValueError):
    """附件不合法（类型、大小、内容与声明不符）。消息可直接给用户看。"""


@dataclass(frozen=True)
class DetectedAttachment:
    kind: str
    extension: str
    content_type: str
    filename: str


def extension_of(filename: str) -> str:
    """小写扩展名（不含点）；没有扩展名时返回空串。"""
    _, _, suffix = (filename or "").rpartition(".")
    return suffix.strip().lower()


def max_bytes_for(kind: str) -> int:
    """该类别的单文件字节上限。"""
    return settings.attachment_max_bytes if kind == KIND_IMAGE else settings.attachment_max_text_bytes


def detect_attachment(filename: str, head: bytes) -> DetectedAttachment:
    """判定附件类别并归一化 MIME；不合法时抛 `AttachmentValidationError`。

    `head` 只需要前 `SNIFF_BYTES` 字节。返回的 `filename` 已清洗，可直接展示与落库。
    """
    display_name = sanitize_display_name(filename)
    if len(display_name) > _MAX_NAME_CHARS:
        display_name = display_name[:_MAX_NAME_CHARS]
    extension = extension_of(display_name)
    if not head:
        raise AttachmentValidationError("文件是空的。")

    image_mime = IMAGE_MIME_BY_EXTENSION.get(extension)
    if image_mime is not None:
        if _detect_image_mime(head) != image_mime:
            raise AttachmentValidationError(
                f"扩展名是 .{extension}，但内容不是 {image_mime} 图片。请选择真实的图片文件。"
            )
        return DetectedAttachment(
            kind=KIND_IMAGE,
            extension=extension,
            content_type=image_mime,
            filename=display_name,
        )

    if extension in TEXT_EXTENSIONS:
        if b"\x00" in head:
            raise AttachmentValidationError("扩展名是文本格式，但内容包含二进制数据。")
        if _looks_binary(head):
            raise AttachmentValidationError("扩展名是文本格式，但内容不是可读文本。")
        return DetectedAttachment(
            kind=KIND_TEXT,
            extension=extension,
            content_type="text/plain",
            filename=display_name,
        )

    supported = ", ".join(sorted({*IMAGE_MIME_BY_EXTENSION, *TEXT_EXTENSIONS}))
    raise AttachmentValidationError(f"不支持的文件类型 .{extension or '（无扩展名）'}。支持：{supported}。")


def _detect_image_mime(head: bytes) -> str | None:
    """按魔数返回图片 MIME；认不出返回 None。"""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _looks_binary(head: bytes) -> bool:
    """控制字符占比过高即视为二进制；只看 ASCII 控制字符（理由见模块 docstring）。"""
    if not head:
        return False
    control = sum(1 for byte in head if byte < 32 and byte not in (9, 10, 13))
    return control / len(head) > _BINARY_CONTROL_RATIO


def decode_text(data: bytes) -> str:
    """把文本附件解码成 str；不是合法 UTF-8 时抛用户能理解的错误。

    GBK / Latin-1 文本不在这里嗅探编码：猜错编码会把内容变成乱码再交给模型，而用户
    完全无法从回答里看出「我的文件被读错了」。明确要求 UTF-8 是更诚实的边界。
    """
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AttachmentValidationError("文本附件必须是 UTF-8 编码；请另存为 UTF-8 后重新上传。") from exc


#: 下载头里不允许出现的字符（引号 / 反斜杠 / 换行）。文件名只用于 `filename*=UTF-8''`，
#: 但仍然兜一道，避免旧客户端或代理按原始头解析时被注入额外头。
_UNSAFE_DISPOSITION = re.compile(r'["\\\r\n]')


def disposition_filename(filename: str) -> str:
    """清洗后的文件名，供 `Content-Disposition` 使用。"""
    return _UNSAFE_DISPOSITION.sub("_", sanitize_display_name(filename))
