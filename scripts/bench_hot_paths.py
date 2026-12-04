"""纯 CPU 热路径基准：改动前后用同一份输入对比，避免「感觉快了」。

只测不依赖数据库/Redis/上游的纯函数——它们每轮对话都在跑，且能稳定复现。
用法：

    .venv/bin/python scripts/bench_hot_paths.py
"""

# ruff: noqa: E402 - 下面的 app.* 导入必须排在 sys.path 注入之后。

from __future__ import annotations

import statistics
import sys
import time
from collections.abc import Callable
from pathlib import Path

# 直接 `python scripts/bench_hot_paths.py` 时仓库根不在 sys.path 上；`pytest` 有 pyproject
# 的 pythonpath 兜底，脚本没有。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.models.user import hash_access_token
from app.schemas.chat import ChatMessage, ReplayedToolCall
from app.services.approval_token import canonical_args, sign_approvals
from app.services.chat_history import convert_chat_history
from app.services.metrics import MetricsRegistry
from app.services.rate_limit.client_ip import resolve_client_ip
from app.services.token_budget import (
    _is_dense_char,
    _is_wide_char,
    estimate_messages_tokens,
    estimate_tokens,
)


def _bench(name: str, fn: Callable[[], object], *, number: int, repeat: int = 5) -> float:
    """跑 `repeat` 轮取中位数，返回每轮毫秒数。"""
    samples: list[float] = []
    for _ in range(repeat):
        started = time.perf_counter()
        for _ in range(number):
            fn()
        samples.append((time.perf_counter() - started) / number * 1000)
    median = statistics.median(samples)
    print(f"{name:<52} {median:9.3f} ms")
    return median


def main() -> None:
    ascii_text = "def handler(request):\n    return request.json()\n" * 4000  # ~200k chars
    cjk_text = "这是一段用于测试上下文预算估算的中文文本，包含标点。" * 4000  # ~120k chars
    emoji_text = "😀🎉🔥👍🏽" * 8000  # ~40k chars
    wide_mixed = ("中文abc😀" * 20000)[:400_000]

    messages = [
        ChatMessage(
            role="user" if index % 2 == 0 else "assistant",
            content=cjk_text[:2000],
            tool_calls=(
                [ReplayedToolCall(tool_call_id=f"c{index}", tool_name="sandbox_exec", args='{"command": "ls"}')]
                if index % 2
                else []
            ),
        )
        for index in range(5000)
    ]

    print("== token 估算 ==")
    _bench("estimate_tokens ASCII 200k", lambda: estimate_tokens(ascii_text), number=5)
    _bench("estimate_tokens CJK 120k", lambda: estimate_tokens(cjk_text), number=5)
    _bench("estimate_tokens emoji 40k", lambda: estimate_tokens(emoji_text), number=5)
    _bench("estimate_tokens mixed 400k", lambda: estimate_tokens(wide_mixed), number=3)
    _bench("estimate_messages_tokens 5000 条", lambda: estimate_messages_tokens(messages), number=1)

    print("== 历史转换 ==")
    # 不带工具调用、以 user 结尾：历史转换要求严格交替且末条是可发送的 user 消息。
    plain_messages = [
        ChatMessage(role=("user" if index % 2 == 0 else "assistant"), content=cjk_text[:2000]) for index in range(4998)
    ]
    plain_messages.append(ChatMessage(role="user", content="最后一条"))
    _bench("convert_chat_history 5000 条", lambda: convert_chat_history(plain_messages), number=1)

    print("== 指标 ==")
    registry = MetricsRegistry()
    for index in range(200):
        registry.increment("bench_total", route=f"/api/{index}")
    _bench("metrics increment 已有序列", lambda: registry.increment("bench_total", route="/api/1"), number=5000)
    _bench("metrics snapshot 200 序列", registry.snapshot, number=20)

    print("== 其他每轮都会跑的小函数 ==")
    _bench("hash_access_token", lambda: hash_access_token("x" * 43), number=5000)
    claims = [("call_1", "sandbox_exec", {"command": "ls", "cwd": "/tmp"})]
    _bench("sign_approvals 1 条 claim", lambda: sign_approvals("user-1", claims), number=2000)
    _bench("canonical_args 嵌套对象", lambda: canonical_args({"a": 1, "b": [1, 2, {"c": "d"}]}), number=5000)
    _bench(
        "resolve_client_ip 5 跳 XFF",
        lambda: resolve_client_ip(
            "10.0.0.5",
            {"X-Forwarded-For": "1.1.1.1, 2.2.2.2, 3.3.3.3, 4.4.4.4, 5.5.5.5"},
            ["X-Forwarded-For"],
            "10.0.0.0/8",
        ),
        number=2000,
    )

    print("== 字符分类（逐字符循环的内层） ==")
    _bench("_is_wide_char × 200k", lambda: sum(_is_wide_char(ch) for ch in wide_mixed), number=2)
    _bench("_is_dense_char × 200k", lambda: sum(_is_dense_char(ch) for ch in wide_mixed), number=2)


if __name__ == "__main__":
    main()
