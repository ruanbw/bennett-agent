"""`scripts/run_eval.py` 退出码的回归测试。

守的是一条具体的坑：`--only` 选中的用例全部 SKIP（缺 TAVILY_API_KEY 之类）时，
`judged == 0`，脚本曾经打印「通过 0/0」然后退出 0——外部预发脚本会把「一条断言都没跑」
读成「回归通过」。这里把 `Totals` 换成构造值，直接把 `main()` 的返回码钉死，
不连网关、不跑模型（脚本本身会真的花钱）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from evals.harness import Totals

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_run_eval() -> ModuleType:
    """按文件路径加载脚本模块：`scripts/` 不是包（没有 `__init__.py`）。"""
    module_name = "tests._loaded_run_eval"
    spec = importlib.util.spec_from_file_location(module_name, REPO_ROOT / "scripts" / "run_eval.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # 先登记再 exec：dataclass 等机制在运行期会回查 sys.modules。
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def run_eval() -> ModuleType:
    return _load_run_eval()


def _run_main(run_eval: ModuleType, monkeypatch: pytest.MonkeyPatch, totals: Totals, tmp_path: Path) -> int:
    """驱动一次 `main()`，只替换「跑模型」与「写报告」，其余逻辑走真实代码。"""

    async def _fake_run_all(cases, args, model_key):
        # 结果列表不影响断言：真正决定退出码的 `totals_of` 已被替换。
        return []

    monkeypatch.setattr(run_eval, "load_cases", lambda path: [])
    monkeypatch.setattr(run_eval, "select_cases", lambda cases, only, tag: ["case-a", "case-b"])
    monkeypatch.setattr(run_eval, "run_all", _fake_run_all)
    monkeypatch.setattr(run_eval, "build_report", lambda **kwargs: {})
    monkeypatch.setattr(run_eval, "write_report", lambda report, path: path)
    monkeypatch.setattr(run_eval, "totals_of", lambda results: totals)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_eval.py",
            "--model",
            "test/model",
            "--baseline",
            "none",
            "--runs-dir",
            str(tmp_path),
        ],
    )
    return run_eval.main()


def test_all_skipped_is_not_success(run_eval: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys):
    """全部 SKIP（judged == 0）必须退出非 0，并在 stderr 说明原因。"""
    exit_code = _run_main(run_eval, monkeypatch, Totals(skipped=2), tmp_path)

    assert exit_code == run_eval.EXIT_USAGE
    assert exit_code != 0
    assert "没有任何用例被判定" in capsys.readouterr().err


def test_all_passed_still_exits_ok(run_eval: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """有判定且全通过：仍然退出 0（别把正常路径一起改坏）。"""
    assert _run_main(run_eval, monkeypatch, Totals(passed=2), tmp_path) == run_eval.EXIT_OK


def test_failure_still_exits_failed(run_eval: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """有失败：退出 1（既有语义不变）。"""
    totals = Totals(passed=1, failed=1)
    assert _run_main(run_eval, monkeypatch, totals, tmp_path) == run_eval.EXIT_FAILED


def test_partial_pass_with_skips_exits_ok(run_eval: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """部分跳过但有判定：只要没有失败就算通过（跳过不是失败）。"""
    totals = Totals(passed=2, skipped=3)
    assert _run_main(run_eval, monkeypatch, totals, tmp_path) == run_eval.EXIT_OK
