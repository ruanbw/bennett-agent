"""`scripts/check_frontend_deps.py` 缺 lock 时的退出码回归测试。

`EXIT_UNCHECKABLE = 2` 是为「没法检查」保留的。lock 缺失时若走 `return 1`，就会与
「发现版本不一致」混在一起：前者要补提交 lock，后者要对齐依赖。CI 只认退出码，
所以这里把 `SystemExit.code` 直接钉住，不依赖打印文案。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_checker() -> ModuleType:
    """按文件路径加载脚本模块：`scripts/` 不是包（没有 `__init__.py`）。"""
    module_name = "tests._loaded_check_frontend_deps"
    spec = importlib.util.spec_from_file_location(module_name, REPO_ROOT / "scripts" / "check_frontend_deps.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _write_package(root: Path, package: str, *, locked: bool) -> None:
    package_dir = root / package
    package_dir.mkdir(parents=True)
    (package_dir / "package.json").write_text(
        json.dumps({"dependencies": {"react": "^19.0.0"}}),
        encoding="utf-8",
    )
    if locked:
        (package_dir / "package-lock.json").write_text(
            json.dumps({"lockfileVersion": 3, "packages": {}}),
            encoding="utf-8",
        )


@pytest.mark.parametrize("missing", ["client-frontend", "admin-frontend"])
def test_missing_lock_exits_uncheckable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    checker = _load_checker()
    monkeypatch.setattr(checker, "REPO_ROOT", tmp_path)
    for package in checker.PACKAGES:
        _write_package(tmp_path, package, locked=package != missing)

    with pytest.raises(SystemExit) as excinfo:
        checker.main()

    assert excinfo.value.code == checker.EXIT_UNCHECKABLE == 2
    assert "package-lock.json" in capsys.readouterr().err
