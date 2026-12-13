"""模型窗口的合法区间：管理后台校验与上游同步共用一份，避免两处分叉。

放在叶子模块（不 import 任何本项目其它模块）：
- `app/schemas/admin.py` 需要它做 `ge/le` 校验，schema 层不该为了两个整数把
  `provider_sync`（SQLAlchemy / DB 模型 / httpx）整条依赖链拉进来；
- `provider_sync` 需要它钳制上游报的脏值；
- 抄两份的后果很具体：后台手填 1024 被 422 拒掉、同步却把上游的 1024 写进库，
  这个模型从此每轮都被判超限（预算上限算成 0），而两条路径各自看起来都「正常」。
"""

#: 低于这个值时，系统提示词 + 工具 schema（约 1572 token）加上回答预留后，
#: `build_budget` 算出的 `limit_tokens` 会被压到 0——该模型下每条对话都判超限。
MIN_CONTEXT_WINDOW = 4096

#: `provider_model.context_window` 是 PostgreSQL INTEGER；再大就会在写入时溢出成 500。
#: 取 1000 万作为业务上限：当前最大的商用窗口也在百万量级，超过它基本是上游脏数据。
MAX_CONTEXT_WINDOW = 10_000_000

#: 输出上限的可用区间，与后台手填的 `Field(ge/le)` 共用：上游把输出按字节或别的量纲报出来时，
#: 0/负值会让模型被当成「不能输出」，`2**31` 级的值会让 PG INTEGER 溢出（DataError → 500）。
MIN_OUTPUT_TOKENS = 1024
MAX_OUTPUT_TOKENS = 10_000_000

__all__ = [
    "MAX_CONTEXT_WINDOW",
    "MAX_OUTPUT_TOKENS",
    "MIN_CONTEXT_WINDOW",
    "MIN_OUTPUT_TOKENS",
]
