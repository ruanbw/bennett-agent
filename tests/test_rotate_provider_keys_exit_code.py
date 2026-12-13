"""`scripts/rotate_provider_keys.py` 试运行退出码的回归测试。

守的是一条会造成**数据永久丢失**的坑：试运行（不带 `--apply`）在还有待重加密的行时
曾经退出 0，而模块文档写明「0 = 全部就绪（含试运行且无待办）」。预发检查照着退出码判断，
就会以为已经轮换完毕、删掉 `PROVIDER_KEY_SECRET_PREVIOUS`——那些还没搬走的密文从此
解不开，只能到后台逐条重填。

测试只替换 `_collect`（不连数据库）与 `secret_box`（不碰真实密钥），
`run()` 里的退出码判断走真实代码。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_rotate() -> ModuleType:
    """按文件路径加载脚本模块：`scripts/` 不是包（没有 `__init__.py`）。"""
    module_name = "tests._loaded_rotate_provider_keys"
    spec = importlib.util.spec_from_file_location(module_name, REPO_ROOT / "scripts" / "rotate_provider_keys.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # 先登记再 exec：dataclass 等机制在运行期会回查 sys.modules。
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def rotate() -> ModuleType:
    return _load_rotate()


def _patch(rotate: ModuleType, monkeypatch: pytest.MonkeyPatch, pending: list, broken: list) -> None:
    """替换「读库」与密钥盒子：`run()` 只做报告与退出码判断。"""

    async def _fake_collect():
        return pending, broken, 0

    monkeypatch.setattr(rotate, "_collect", _fake_collect)
    monkeypatch.setattr(rotate, "secret_box", SimpleNamespace(current_key_id=lambda: "kid-test"))
    monkeypatch.setattr(
        rotate,
        "settings",
        SimpleNamespace(provider_key_secret="x" * 32, provider_key_secret_previous="y" * 32),
    )


def _pending_row(rotate: ModuleType) -> object:
    return rotate._Pending(
        table="model_provider",
        row_id=str(uuid.uuid4()),
        name="openai",
        ciphertext="enc:v2:kid-test:new",
        expected_ciphertext="enc:v2:old-kid:old",
    )


def _dry_run(rotate: ModuleType) -> int:
    """按命令行默认参数（不带 --apply）跑一次。"""
    return asyncio.run(rotate.run(rotate.build_parser().parse_args([])))


def test_dry_run_with_pending_exits_nonzero(rotate: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys):
    """试运行还有待重加密的行：必须退出非 0，并说清楚还剩几行。"""
    _patch(rotate, monkeypatch, pending=[_pending_row(rotate), _pending_row(rotate)], broken=[])

    code = _dry_run(rotate)

    assert code == rotate.EXIT_FAILED
    assert code != 0
    assert "还有 2 行待重加密" in capsys.readouterr().err


def test_dry_run_ready_exits_ok(rotate: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys):
    """无待办、无解不开的行：试运行退出 0（此时删旧密钥才是安全的）。"""
    _patch(rotate, monkeypatch, pending=[], broken=[])

    assert _dry_run(rotate) == rotate.EXIT_OK
    assert "待重加密 0 行" in capsys.readouterr().out


def test_dry_run_broken_row_still_exits_nonzero(rotate: ModuleType, monkeypatch: pytest.MonkeyPatch):
    """解不开的行维持既有语义：试运行退出非 0。"""
    _patch(rotate, monkeypatch, pending=[], broken=[(str(uuid.uuid4()), "legacy")])

    assert _dry_run(rotate) == rotate.EXIT_FAILED
