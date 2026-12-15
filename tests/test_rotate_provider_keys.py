"""密钥轮换脚本：三处密文（model_provider / app_setting / user.totp_secret）都要被重加密。

脚本不参与服务运行，但它是「删掉上一把密钥」之前唯一的安全检查；漏掉一处，运维按文档
走完流程就会永久丢失那一条凭据。这里用假 session 锁住收集与写回的语句形状。
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path

from app.config.secret_box import SecretDecryptError

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "rotate_provider_keys", PROJECT_ROOT / "scripts" / "rotate_provider_keys.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # dataclass 解析注解时会按 `cls.__module__` 反查 sys.modules；不登记会直接 AttributeError。
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _FakeSecretBox:
    PREFIX = "enc:"

    @staticmethod
    def current_key_id() -> str:
        return "new"

    @staticmethod
    def key_id_of(raw: str) -> str:
        return raw.split(":")[1]

    @staticmethod
    def decrypt_secret(raw: str) -> str:
        if "broken" in raw:
            raise SecretDecryptError("上一把密钥不在")
        return raw.split(":")[2]

    @staticmethod
    def encrypt_secret(plaintext: str) -> str:
        return f"enc:new:{plaintext}"


class _Result:
    def __init__(self, rows=None, rowcount=1) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def all(self):
        return self._rows


class _Session:
    def __init__(self, module, *, provider_rows, setting_rows, user_rows=None, rowcounts=None) -> None:
        self.module = module
        self.provider_rows = provider_rows
        self.setting_rows = setting_rows
        self.user_rows = user_rows or []
        self.rowcounts = list(rowcounts or [])
        self.executed = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return False

    async def execute(self, statement, params=None):
        self.executed.append((str(statement), params))
        sql = str(statement)
        if sql.startswith("SELECT id, name, api_key"):
            return _Result(self.provider_rows)
        if sql.startswith("SELECT key, value FROM app_setting"):
            return _Result(self.setting_rows)
        if sql.startswith('SELECT id, totp_secret FROM "user"'):
            return _Result(self.user_rows)
        rowcount = self.rowcounts.pop(0) if self.rowcounts else 1
        return _Result(rowcount=rowcount)

    async def commit(self):
        self.committed = True


def _install(monkeypatch, module, session):
    monkeypatch.setattr(module, "secret_box", _FakeSecretBox)
    monkeypatch.setattr(module, "async_session_maker", lambda: session)


async def test_collect_reencrypts_provider_and_system_config_secrets(monkeypatch):
    module = _load_script()
    provider_id = uuid.uuid4()
    session = _Session(
        module,
        provider_rows=[
            (provider_id, "openai", "enc:old:sk-provider"),
            (uuid.uuid4(), "current", "enc:new:sk-current"),
            (uuid.uuid4(), "legacy", "plaintext"),
            (uuid.uuid4(), "lost", "enc:old:broken"),
        ],
        setting_rows=[
            ("config:TAVILY_API_KEY", "enc:old:tvly-key"),
            ("config:OTHER", "enc:new:value"),
        ],
    )
    _install(monkeypatch, module, session)

    pending, broken, up_to_date = await module._collect()

    assert {(item.table, item.row_id) for item in pending} == {
        ("model_provider", str(provider_id)),
        ("app_setting", "config:TAVILY_API_KEY"),
    }
    assert all(item.ciphertext.startswith("enc:new:") for item in pending)
    assert up_to_date == 2
    assert [name for _row_id, name in broken] == ["lost"]


async def test_collect_reencrypts_user_totp_secrets(monkeypatch):
    module = _load_script()
    user_id = uuid.uuid4()
    broken_id = uuid.uuid4()
    session = _Session(
        module,
        provider_rows=[],
        setting_rows=[],
        user_rows=[
            (user_id, "enc:old:totp-pending"),
            (uuid.uuid4(), "enc:new:totp-current"),
            (broken_id, "enc:old:broken"),
        ],
    )
    _install(monkeypatch, module, session)

    pending, broken, up_to_date = await module._collect()

    assert [(item.table, item.row_id, item.name) for item in pending] == [
        ("user", str(user_id), str(user_id)),
    ]
    assert pending[0].ciphertext == "enc:new:totp-pending"
    assert pending[0].expected_ciphertext == "enc:old:totp-pending"
    assert up_to_date == 1
    assert broken == [(str(broken_id), str(broken_id))]
    assert any('FROM "user"' in sql and "totp_secret IS NOT NULL" in sql for sql, _params in session.executed)


async def test_apply_updates_both_tables_with_optimistic_lock(monkeypatch):
    module = _load_script()
    provider_id = uuid.uuid4()
    pending = [
        module._Pending(
            table="model_provider",
            row_id=str(provider_id),
            name="openai",
            ciphertext="enc:new:sk-provider",
            expected_ciphertext="enc:old:sk-provider",
        ),
        module._Pending(
            table="app_setting",
            row_id="config:TAVILY_API_KEY",
            name="config:TAVILY_API_KEY",
            ciphertext="enc:new:tvly",
            expected_ciphertext="enc:old:tvly",
        ),
    ]
    session = _Session(module, provider_rows=[], setting_rows=[], rowcounts=[1, 0])
    _install(monkeypatch, module, session)

    skipped = await module._apply(pending)

    assert [item.table for item in skipped] == ["app_setting"]
    assert session.committed is True
    (provider_sql, provider_params), (setting_sql, setting_params) = session.executed
    assert "UPDATE model_provider" in provider_sql and "api_key = :expected_ciphertext" in provider_sql
    assert provider_params["row_id"] == provider_id
    assert "UPDATE app_setting" in setting_sql and "value = :expected_ciphertext" in setting_sql
    assert setting_params["row_id"] == "config:TAVILY_API_KEY"


async def test_apply_updates_user_totp_secret_with_optimistic_lock(monkeypatch):
    module = _load_script()
    user_id = uuid.uuid4()
    pending = [
        module._Pending(
            table="user",
            row_id=str(user_id),
            name=str(user_id),
            ciphertext="enc:new:totp",
            expected_ciphertext="enc:old:totp",
        ),
    ]
    session = _Session(module, provider_rows=[], setting_rows=[], rowcounts=[1])
    _install(monkeypatch, module, session)

    skipped = await module._apply(pending)

    assert skipped == []
    ((sql, params),) = session.executed
    assert 'UPDATE "user" SET totp_secret' in sql
    assert "totp_secret = :expected_ciphertext" in sql
    assert params["row_id"] == user_id
    assert params["expected_ciphertext"] == "enc:old:totp"
    assert session.committed is True
