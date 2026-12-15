"""附件：类型判定、schema 边界、token 估算与多模态历史转换。

零基础设施：validators / storage key / chat_history 都是纯函数，schema 是纯校验。
上传端到端需要 Postgres + 对象存储，由 `test_db_integration.py` 那类集成测试覆盖。
"""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError
from pydantic_ai.messages import BinaryContent, ModelRequest, UserPromptPart

from app.db import Attachment
from app.schemas.chat import AttachmentRef, ChatMessage, ChatRequest
from app.services.attachments import (
    AttachmentValidationError,
    ResolvedAttachment,
    decode_text,
    detect_attachment,
    estimate_attachment_tokens,
    storage_key_for,
)
from app.services.attachments.validators import disposition_filename
from app.services.chat_history import InvalidChatHistory, convert_chat_history
from app.services.token_budget import MESSAGE_OVERHEAD_TOKENS, estimate_message_tokens

PNG_HEAD = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8


def _ref() -> AttachmentRef:
    return AttachmentRef(id=uuid.uuid4())


def _resolved_image(attachment_id: uuid.UUID, data: bytes = PNG_HEAD) -> ResolvedAttachment:
    return ResolvedAttachment(
        id=attachment_id,
        filename="截图.png",
        content_type="image/png",
        kind="image",
        size_bytes=len(data),
        data=data,
    )


# ---------------------------------------------------------------------
# 类型判定
# ---------------------------------------------------------------------
def test_png_is_detected_by_magic_not_just_extension() -> None:
    detected = detect_attachment("截图.png", PNG_HEAD)
    assert detected.kind == "image"
    assert detected.content_type == "image/png"


def test_renamed_binary_is_rejected_even_if_extension_says_png() -> None:
    """`payload.exe` 改名成 `.png`：扩展名通过，魔数过不去。"""
    with pytest.raises(AttachmentValidationError, match="内容不是"):
        detect_attachment("photo.png", b"MZ\x90\x00" + b"\x00" * 8)


def test_text_is_accepted_and_normalized_to_plain_text() -> None:
    detected = detect_attachment("notes.md", "# 标题\n内容\n".encode())
    assert detected.kind == "text"
    assert detected.content_type == "text/plain"


def test_text_with_nul_bytes_is_rejected_as_binary() -> None:
    with pytest.raises(AttachmentValidationError, match="二进制"):
        detect_attachment("fake.txt", b"abc\x00def")


@pytest.mark.parametrize(
    "extension",
    [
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
    ],
)
def test_code_and_config_text_extensions_are_accepted(extension: str) -> None:
    detected = detect_attachment(f"main.{extension}", "第一行\nsecond line\n".encode())
    assert detected.kind == "text"
    assert detected.extension == extension
    assert detected.content_type == "text/plain"


@pytest.mark.parametrize("filename", ["main.py", "app.ts", "query.sql", "run.sh", "config.toml"])
def test_code_text_with_nul_bytes_is_still_rejected_as_binary(filename: str) -> None:
    with pytest.raises(AttachmentValidationError, match="二进制"):
        detect_attachment(filename, b"abc\x00def")


def test_code_text_with_high_control_ratio_is_still_rejected_as_binary() -> None:
    with pytest.raises(AttachmentValidationError, match="不是可读文本"):
        detect_attachment("run.sh", b"echo hi\n" + bytes([1, 2, 3, 4]) * 4)


@pytest.mark.parametrize(
    "filename", ["page.html", "page.htm", "logo.svg", ".env", "key.pem", "id.key", "server.cert", "cert.crt"]
)
def test_markup_and_secret_extensions_stay_rejected(filename: str) -> None:
    with pytest.raises(AttachmentValidationError, match="不支持的文件类型"):
        detect_attachment(filename, b"plain text\n")


def test_unsupported_extension_lists_what_is_supported() -> None:
    with pytest.raises(AttachmentValidationError, match="不支持的文件类型") as excinfo:
        detect_attachment("report.pdf", b"%PDF-1.7")
    assert "png" in str(excinfo.value)


def test_svg_is_not_accepted_as_an_image() -> None:
    """SVG 是带脚本的 XML；内联成图片或文本都不安全，直接从白名单排除。"""
    with pytest.raises(AttachmentValidationError):
        detect_attachment("logo.svg", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")


def test_non_utf8_text_is_rejected_with_actionable_message() -> None:
    with pytest.raises(AttachmentValidationError, match="UTF-8"):
        decode_text("中文".encode("gbk"))


def test_empty_file_is_rejected() -> None:
    with pytest.raises(AttachmentValidationError, match="空"):
        detect_attachment("empty.txt", b"")


def test_disposition_filename_cannot_inject_headers() -> None:
    assert "\r" not in disposition_filename('a"b\r\nc.txt')
    assert '"' not in disposition_filename('a"b.txt')


# ---------------------------------------------------------------------
# 对象键与 token 估算
# ---------------------------------------------------------------------
def test_storage_key_uses_server_generated_ids_only() -> None:
    user_id = uuid.uuid4()
    attachment_id = uuid.uuid4()
    key = storage_key_for(user_id, attachment_id, "png")
    assert key == f"attachments/{user_id}/{attachment_id}.png"
    # 用户文件名不参与拼键：这里根本没有传入文件名的入口。
    assert ".." not in key and key.count("/") == 2


def test_token_estimate_is_conservative_for_images_and_text() -> None:
    image = Attachment(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        filename="a.png",
        content_type="image/png",
        kind="image",
        size_bytes=5_000_000,
        token_estimate=1600,
        storage_key="attachments/x/y.png",
    )
    text = Attachment(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        filename="a.txt",
        content_type="text/plain",
        kind="text",
        size_bytes=1_000,
        token_estimate=400,
        storage_key="attachments/x/y.txt",
    )
    assert estimate_attachment_tokens(image) == 1600
    assert estimate_attachment_tokens(text) == 400


# ---------------------------------------------------------------------
# schema 边界
# ---------------------------------------------------------------------
def test_user_message_may_be_attachments_only() -> None:
    message = ChatMessage(role="user", content="", attachments=[_ref()])
    assert len(message.attachments) == 1


def test_assistant_message_cannot_carry_attachments() -> None:
    with pytest.raises(ValidationError, match="只有 user 消息"):
        ChatMessage(role="assistant", content="回答", attachments=[_ref()])


def test_per_message_attachment_limit_is_enforced() -> None:
    with pytest.raises(ValidationError, match="附件不能超过"):
        ChatMessage(role="user", content="看图", attachments=[_ref() for _ in range(7)])


def test_per_request_attachment_limit_is_enforced() -> None:
    """单条上限挡不住总量：9 轮各 6 个附件必须在请求入口被拒。"""
    messages = []
    for index in range(5):
        messages.append(ChatMessage(role="user", content=f"第 {index} 轮", attachments=[_ref() for _ in range(6)]))
        messages.append(ChatMessage(role="assistant", content="收到"))
    messages[-2] = ChatMessage(role="user", content="最后一轮", attachments=[_ref()])

    with pytest.raises(ValidationError, match="本次请求引用的附件不能超过"):
        ChatRequest(messages=messages)


def test_attachment_tokens_are_counted_by_the_context_budget() -> None:
    """服务层把估算写在消息上；预算必须真的加进去，否则多模态历史对上下文守卫不可见。"""
    message = ChatMessage(role="user", content="", attachments=[_ref()])
    message.attachment_tokens = 1600

    assert estimate_message_tokens(message) == MESSAGE_OVERHEAD_TOKENS + 1600


def test_attachment_id_must_be_a_uuid() -> None:
    with pytest.raises(ValidationError):
        AttachmentRef(id="not-a-uuid")  # type: ignore[arg-type]


# ---------------------------------------------------------------------
# 多模态历史转换
# ---------------------------------------------------------------------
def test_image_attachment_becomes_binary_content() -> None:
    attachment_id = uuid.uuid4()
    message = ChatMessage(role="user", content="看图", attachments=[AttachmentRef(id=attachment_id)])

    prompt, history = convert_chat_history([message], attachments={attachment_id: _resolved_image(attachment_id)})

    assert history == []
    assert isinstance(prompt, list)
    assert prompt[0] == "看图"
    binary = prompt[1]
    assert isinstance(binary, BinaryContent)
    assert binary.media_type == "image/png"
    assert binary.data == PNG_HEAD


def test_attachments_only_message_has_no_empty_text_part() -> None:
    attachment_id = uuid.uuid4()
    message = ChatMessage(role="user", content="", attachments=[AttachmentRef(id=attachment_id)])

    prompt, _ = convert_chat_history([message], attachments={attachment_id: _resolved_image(attachment_id)})

    assert isinstance(prompt, list)
    assert len(prompt) == 1
    assert isinstance(prompt[0], BinaryContent)


def test_text_attachment_is_inlined_with_filename_delimiters() -> None:
    attachment_id = uuid.uuid4()
    message = ChatMessage(role="user", content="总结一下", attachments=[AttachmentRef(id=attachment_id)])
    resolved = ResolvedAttachment(
        id=attachment_id,
        filename="日志.log",
        content_type="text/plain",
        kind="text",
        size_bytes=12,
        text="第一行\n第二行",
    )

    prompt, _ = convert_chat_history([message], attachments={attachment_id: resolved})

    assert isinstance(prompt, str)
    assert "总结一下" in prompt
    assert "【附件：日志.log】" in prompt
    assert "第一行\n第二行" in prompt
    assert "【附件结束：日志.log】" in prompt


def test_historical_image_is_replayed_not_dropped() -> None:
    """第一轮的图片在第二轮仍要发给模型，否则「继续基于这张图」必然失忆。"""
    attachment_id = uuid.uuid4()
    first = ChatMessage(role="user", content="这张图是什么", attachments=[AttachmentRef(id=attachment_id)])
    second = ChatMessage(role="assistant", content="一只猫")
    third = ChatMessage(role="user", content="它什么颜色")

    _, history = convert_chat_history(
        [first, second, third],
        attachments={attachment_id: _resolved_image(attachment_id)},
    )

    assert len(history) == 2
    first_request = history[0]
    assert isinstance(first_request, ModelRequest)
    prompt_part = first_request.parts[0]
    assert isinstance(prompt_part, UserPromptPart)
    assert isinstance(prompt_part.content, list)
    assert isinstance(prompt_part.content[1], BinaryContent)


def test_missing_attachment_aborts_instead_of_silently_dropping() -> None:
    message = ChatMessage(role="user", content="看图", attachments=[_ref()])

    with pytest.raises(InvalidChatHistory, match="不存在或已失效"):
        convert_chat_history([message], attachments={})


def test_attachment_on_non_empty_history_requires_content_map() -> None:
    """调用方忘了传附件内容：必须报错，不能把附件静默略过。"""
    message = ChatMessage(role="user", content="看图", attachments=[_ref()])

    with pytest.raises(InvalidChatHistory, match="附件不可用"):
        convert_chat_history([message])


# ---------------------------------------------------------------------
# 上传编排（对象存储用替身）
# ---------------------------------------------------------------------
class _FakeStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []

    async def ensure_bucket(self) -> None:  # noqa: D401 - 替身
        return None

    async def put_file(self, key: str, path: str, content_type: str) -> None:
        from pathlib import Path

        self.objects[key] = Path(path).read_bytes()

    async def delete(self, key: str) -> None:
        self.deleted.append(key)
        self.objects.pop(key, None)


class _FakeSession:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def refresh(self, obj: object) -> None:
        return None

    async def execute(self, statement: object) -> object:  # noqa: ARG002 - 配额查询替身
        class _Result:
            def one(self) -> tuple[int, int]:
                return (0, 0)

        return _Result()


async def _chunks(data: bytes):
    # 分两块，验证流式拼接而不是「只读第一块」。
    midpoint = max(1, len(data) // 2)
    yield data[:midpoint]
    yield data[midpoint:]


@pytest.mark.asyncio
async def test_create_attachment_puts_bytes_into_object_store(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.attachments import service as attachment_service

    store = _FakeStore()
    monkeypatch.setattr(attachment_service, "get_object_store", lambda: store)
    session = _FakeSession()

    record = await attachment_service.create_attachment(
        session,  # type: ignore[arg-type]
        user_id=uuid.uuid4(),
        filename="截图.png",
        chunks=_chunks(PNG_HEAD),
    )

    assert record.kind == "image"
    assert record.content_type == "image/png"
    assert record.size_bytes == len(PNG_HEAD)
    assert record.token_estimate == 1600
    assert store.objects[record.storage_key] == PNG_HEAD
    # 对象键只由服务端 id 拼成：文件名绝不进键。
    assert "截图" not in record.storage_key
    assert session.added == [record]


@pytest.mark.asyncio
async def test_text_token_estimate_is_not_byte_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """中文 UTF-8 一字三字节：按字节估会把 256KB 估成 26 万 token，128k 窗口必被误判超限。"""
    from app.services.attachments import service as attachment_service

    monkeypatch.setattr(attachment_service, "get_object_store", lambda: _FakeStore())
    text = "中文内容" * 25  # 100 个汉字

    record = await attachment_service.create_attachment(
        _FakeSession(),  # type: ignore[arg-type]
        user_id=uuid.uuid4(),
        filename="笔记.txt",
        chunks=_chunks(text.encode()),
    )

    assert record.size_bytes == 300
    assert record.token_estimate == 100


@pytest.mark.asyncio
async def test_create_attachment_rejects_invalid_image_magic(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.attachments import service as attachment_service

    store = _FakeStore()
    monkeypatch.setattr(attachment_service, "get_object_store", lambda: store)

    with pytest.raises(AttachmentValidationError):
        await attachment_service.create_attachment(
            _FakeSession(),  # type: ignore[arg-type]
            user_id=uuid.uuid4(),
            filename="fake.png",
            chunks=_chunks(b"MZ\x90\x00" + b"\x00" * 20),
        )
    assert store.objects == {}


@pytest.mark.asyncio
async def test_create_attachment_rejects_non_utf8_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.attachments import service as attachment_service

    store = _FakeStore()
    monkeypatch.setattr(attachment_service, "get_object_store", lambda: store)

    with pytest.raises(AttachmentValidationError, match="UTF-8"):
        await attachment_service.create_attachment(
            _FakeSession(),  # type: ignore[arg-type]
            user_id=uuid.uuid4(),
            filename="旧编码.txt",
            chunks=_chunks("中文".encode("gbk")),
        )
    # 校验失败不能落对象：否则桶里会留下一个用户永远不知道的文件。
    assert store.objects == {}


# ---------------------------------------------------------------------
# 上传预检 / 孤儿回收 / 对象丢失
# ---------------------------------------------------------------------
async def test_upload_precheck_uses_the_larger_of_image_and_text_limits(monkeypatch):
    """预检不能只按图片上限判：文本是独立配置，调小图片上限会误杀合法文本。"""
    import uuid
    from types import SimpleNamespace

    from fastapi import HTTPException
    from starlette.requests import Request

    from app.api import attachments as api_module
    from app.config import settings as app_settings

    async def fake_create(*_args, **_kwargs):
        raise RuntimeError("reached-service")

    monkeypatch.setattr(app_settings, "attachment_max_bytes", 1 * 1024 * 1024)
    monkeypatch.setattr(app_settings, "attachment_max_text_bytes", 4 * 1024 * 1024)
    monkeypatch.setattr(api_module, "create_attachment", fake_create)

    def request_with(length: int) -> Request:
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/attachments",
                "headers": [(b"content-length", str(length).encode())],
                "query_string": b"",
            }
        )

    user = SimpleNamespace(id=uuid.uuid4())

    # 3MB 的文本：超过图片上限（1MB），但在文本上限（4MB）之内 → 必须交给服务层判定
    with pytest.raises(RuntimeError, match="reached-service"):
        await api_module.upload_attachment(request_with(3 * 1024 * 1024), "notes.log", user=user, session=None)

    # 5MB 超过两者中较大的上限 → 在读 body 之前 413
    with pytest.raises(HTTPException) as excinfo:
        await api_module.upload_attachment(request_with(5 * 1024 * 1024), "big.log", user=user, session=None)
    assert excinfo.value.status_code == 413


async def test_orphan_sweep_deletes_rows_before_objects(monkeypatch):
    """回收必须先原子删行、再删对象。

    旧顺序是先 SELECT、删对象、再无条件删行；聊天侧在中间写 `used_at` 时，刚发送的
    附件会被连对象带行一起删掉。这里锁住两点：删除语句带 `used_at IS NULL`，
    且 commit 发生在对象删除之前。
    """
    from app.db import maintenance

    events: list[str] = []

    class _Result:
        def scalars(self):
            return self

        def all(self):
            return ["attachments/u/a.png"]

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc_info):
            return False

        async def execute(self, statement):
            events.append("delete-rows")
            sql = str(statement)
            assert "used_at IS NULL" in sql
            assert "RETURNING" in sql
            return _Result()

        async def commit(self):
            events.append("commit")

    class _Store:
        async def delete(self, key):
            events.append(f"delete-object:{key}")

    monkeypatch.setattr(maintenance, "async_session_maker", lambda: _Session())
    monkeypatch.setattr(maintenance, "get_object_store", lambda: _Store())

    removed = await maintenance.cleanup_unused_attachments(24)

    assert removed == 1
    assert events == ["delete-rows", "commit", "delete-object:attachments/u/a.png"]


async def test_missing_object_is_reported_as_invalid_attachment(monkeypatch):
    """对象没了不是「存储暂时不可用」：重试不会变好，必须让用户重新上传。"""
    from types import SimpleNamespace

    from app.services.attachments import service as attachment_service
    from app.services.storage import ObjectNotFound

    class _MissingStore:
        async def get_bytes(self, *_args, **_kwargs):
            raise ObjectNotFound("对象不存在")

    monkeypatch.setattr(attachment_service, "get_object_store", lambda: _MissingStore())
    row = SimpleNamespace(
        id=uuid.uuid4(),
        filename="gone.png",
        content_type="image/png",
        kind="image",
        size_bytes=10,
        storage_key="attachments/u/gone.png",
    )

    with pytest.raises(AttachmentValidationError, match="重新上传"):
        await service_load([row])


async def service_load(rows):
    from app.services.attachments import load_attachment_contents

    return await load_attachment_contents(rows)


# ---------------------------------------------------------------------
# 删除附件（释放配额）
# ---------------------------------------------------------------------
def _statement_bind_values(statement) -> list[object]:  # noqa: ANN001 - 替身按语句取绑定值
    clause = statement.whereclause
    clauses = list(getattr(clause, "clauses", [clause]))
    values: list[object] = []
    for expr in clauses:
        right = getattr(expr, "right", None)
        value = getattr(right, "value", None)
        if value is not None:
            values.append(value)
    return values


class _DeleteFakeSession:
    """附件删除替身：`scalar` 按双条件绑定值匹配行，配额查询从剩余行现算。"""

    def __init__(self, rows) -> None:  # noqa: ANN001 - 替身
        self.rows = list(rows)
        self.deleted: list[object] = []
        self.commits = 0
        self.events: list[str] = []

    async def scalar(self, statement):  # noqa: ANN001 - 替身
        values = _statement_bind_values(statement)
        for row in self.rows:
            if row.id in values and row.user_id in values:
                return row
        return None

    async def delete(self, obj) -> None:  # noqa: ANN001 - 替身
        self.deleted.append(obj)
        self.rows.remove(obj)
        self.events.append("delete-row")

    async def commit(self) -> None:
        self.commits += 1
        self.events.append("commit")

    async def execute(self, statement):  # noqa: ANN001 - 配额查询替身
        values = _statement_bind_values(statement)
        user_id = values[0] if values else None
        mine = [row for row in self.rows if row.user_id == user_id]
        count = len(mine)
        total = sum(row.size_bytes for row in mine)

        class _Result:
            def one(self) -> tuple[int, int]:
                return (count, total)

        return _Result()


class _DeleteEventStore(_FakeStore):
    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self._events = events

    async def delete(self, key: str) -> None:
        self._events.append("delete-object")
        await super().delete(key)


def _attachment_row(user_id: uuid.UUID, size_bytes: int = 1000) -> Attachment:
    attachment_id = uuid.uuid4()
    return Attachment(
        id=attachment_id,
        user_id=user_id,
        filename="a.png",
        content_type="image/png",
        kind="image",
        size_bytes=size_bytes,
        token_estimate=1600,
        storage_key=f"attachments/{user_id}/{attachment_id}.png",
    )


async def test_delete_own_attachment_frees_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import settings as app_settings
    from app.services.attachments import service as attachment_service

    user_id = uuid.uuid4()
    keep = _attachment_row(user_id, 600)
    gone = _attachment_row(user_id, 400)
    session = _DeleteFakeSession([keep, gone])
    store = _DeleteEventStore(session.events)
    store.objects = {keep.storage_key: b"keep", gone.storage_key: b"gone"}
    monkeypatch.setattr(attachment_service, "get_object_store", lambda: store)
    monkeypatch.setattr(app_settings, "attachment_max_files_per_user", 2)
    monkeypatch.setattr(app_settings, "attachment_max_total_bytes_per_user", 800)

    # 删前条数已满（2 >= 2）：配额拒绝。
    with pytest.raises(attachment_service.AttachmentQuotaExceeded) as quota_error:
        await attachment_service._enforce_quota(session, user_id, 1)  # type: ignore[arg-type]
    # 已使用附件不能删除，配额文案不能继续叫用户「删除不再需要的附件」。
    assert "已被对话引用的附件不能删除" in str(quota_error.value)
    assert "尚未使用" in str(quota_error.value)
    before_count = len(session.rows)
    before_total = sum(row.size_bytes for row in session.rows)

    deleted = await attachment_service.delete_attachment(session, user_id=user_id, attachment_id=gone.id)  # type: ignore[arg-type]

    assert deleted is not None
    assert deleted.storage_key == gone.storage_key
    assert session.rows == [keep]
    assert before_count - len(session.rows) == 1
    assert before_total - sum(row.size_bytes for row in session.rows) == gone.size_bytes
    assert store.deleted == [gone.storage_key]
    assert gone.storage_key not in store.objects
    assert keep.storage_key in store.objects
    # 先删行并提交、再删对象（与孤儿回收一致）。
    assert session.events == ["delete-row", "commit", "delete-object"]
    # 删后配额统计下降，重新放行。
    await attachment_service._enforce_quota(session, user_id, 1)  # type: ignore[arg-type]


async def test_delete_other_users_attachment_touches_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.attachments import service as attachment_service

    owner_id = uuid.uuid4()
    row = _attachment_row(owner_id)
    session = _DeleteFakeSession([row])
    store = _FakeStore()
    store.objects = {row.storage_key: b"data"}
    monkeypatch.setattr(attachment_service, "get_object_store", lambda: store)

    result = await attachment_service.delete_attachment(session, user_id=uuid.uuid4(), attachment_id=row.id)  # type: ignore[arg-type]

    assert result is None
    assert session.rows == [row]
    assert session.deleted == []
    assert session.commits == 0
    assert store.deleted == []
    assert store.objects[row.storage_key] == b"data"


async def test_delete_missing_attachment_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.attachments import service as attachment_service

    session = _DeleteFakeSession([])
    store = _FakeStore()
    monkeypatch.setattr(attachment_service, "get_object_store", lambda: store)

    result = await attachment_service.delete_attachment(session, user_id=uuid.uuid4(), attachment_id=uuid.uuid4())  # type: ignore[arg-type]

    assert result is None
    assert session.rows == []
    assert session.deleted == []
    assert session.commits == 0
    assert store.deleted == []


async def test_delete_used_attachment_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """已被聊天引用的附件不能删：删了之后历史消息每轮都会因「附件不存在」永久失败。"""
    from datetime import datetime, timezone

    from app.services.attachments import service as attachment_service

    user_id = uuid.uuid4()
    row = _attachment_row(user_id)
    row.used_at = datetime.now(timezone.utc)
    session = _DeleteFakeSession([row])
    store = _FakeStore()
    store.objects = {row.storage_key: b"data"}
    monkeypatch.setattr(attachment_service, "get_object_store", lambda: store)

    with pytest.raises(attachment_service.AttachmentInUseError, match="已被对话引用"):
        await attachment_service.delete_attachment(session, user_id=user_id, attachment_id=row.id)  # type: ignore[arg-type]

    assert session.rows == [row]
    assert session.deleted == []
    assert session.commits == 0
    assert store.deleted == []
    assert store.objects[row.storage_key] == b"data"


async def test_delete_attachment_endpoint_rejects_used_attachment_with_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.api import attachments as api_module
    from app.services.attachments import service as attachment_service

    user_id = uuid.uuid4()
    used = _attachment_row(user_id)
    used.used_at = datetime.now(timezone.utc)
    session = _DeleteFakeSession([used])
    store = _FakeStore()
    store.objects = {used.storage_key: b"data"}
    monkeypatch.setattr(attachment_service, "get_object_store", lambda: store)
    user = SimpleNamespace(id=user_id)

    with pytest.raises(HTTPException) as excinfo:
        await api_module.delete_attachment(used.id, user=user, session=session)  # type: ignore[arg-type]

    assert excinfo.value.status_code == 409
    assert "已被对话引用" in str(excinfo.value.detail)
    assert used in session.rows
    assert session.deleted == []
    assert session.commits == 0
    assert store.deleted == []


async def test_delete_attachment_endpoint_status_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.api import attachments as api_module
    from app.services.attachments import service as attachment_service

    user_id = uuid.uuid4()
    mine = _attachment_row(user_id)
    others = _attachment_row(uuid.uuid4())
    session = _DeleteFakeSession([mine, others])
    store = _FakeStore()
    store.objects = {mine.storage_key: b"mine", others.storage_key: b"other"}
    monkeypatch.setattr(attachment_service, "get_object_store", lambda: store)
    user = SimpleNamespace(id=user_id)

    response = await api_module.delete_attachment(mine.id, user=user, session=session)  # type: ignore[arg-type]
    assert response.status_code == 204
    assert mine not in session.rows
    assert others in session.rows

    # 已删除、别人的、不存在的都返回 404（不可区分），且不误删别人的行与对象。
    for attachment_id in (mine.id, others.id, uuid.uuid4()):
        with pytest.raises(HTTPException) as excinfo:
            await api_module.delete_attachment(attachment_id, user=user, session=session)  # type: ignore[arg-type]
        assert excinfo.value.status_code == 404
    assert others in session.rows
    assert others.storage_key in store.objects
