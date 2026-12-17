"""系统配置注册表与取值校验（`app/config/system_config.py`）。

纯单元测试：注册表是纯数据 + 纯函数，不碰数据库、也不改 `settings` 单例，因此这里不需要
任何状态清理 fixture。落库与 `setattr` 的行为在集成层验证。

三条必须锁住的东西：

1. 注册表与 `Settings` 不许漂移——项写了但字段不存在（改了字段名忘了改注册表）时，后台会
   「保存成功」而进程里毫无变化，这种静默失败只有测试能提前发现。
2. `kind` 必须与注解一致——布尔被推成整数、枚举没有可选值，表现都是后台控件不对。
3. `coerce` 是**唯一**的取值规则：写库与启动加载共用它，所以非法值必须在这里被拒绝，
   而不是等 `setattr` 进 `settings` 之后才在某个请求里出问题。
"""

import types
from typing import Literal, Union, get_args, get_origin

import pytest

from app.config.settings import Settings
from app.config.system_config import (
    GROUP_ORDER,
    SPEC_BY_KEY,
    SPECS,
    SettingSpec,
    SystemConfigError,
    _unwrap_optional,
    coerce,
    mask_secret,
)

#: 挑几个有代表性的项做行为断言；逐项覆盖 44 个等于把同一条断言抄 44 遍。
GUARD_MODE = SPEC_BY_KEY["CONTEXT_GUARD_MODE"]
SANDBOX_CPU = SPEC_BY_KEY["SANDBOX_CPU"]
SANDBOX_ENABLED = SPEC_BY_KEY["SANDBOX_ENABLED"]
MCP_SERVERS = SPEC_BY_KEY["MCP_SERVERS"]
TAVILY_KEY = SPEC_BY_KEY["TAVILY_API_KEY"]


# ---------------------------------------------------------------------
# 注册表自身的完整性
# ---------------------------------------------------------------------
def test_every_registered_key_maps_to_a_settings_field():
    """每一项都必须落在 `Settings` 的真实字段上。

    写错一个字母时后台照样能保存（`setattr` 会凭空造一个属性），而读取点拿到的一直是旧值——
    没有任何报错，只有「改了没反应」。
    """
    missing = sorted(spec.key for spec in SPEC_BY_KEY.values() if spec.field not in Settings.model_fields)

    assert not missing, f"这些注册项在 Settings 上没有对应字段：{missing}"


def test_every_spec_belongs_to_a_declared_group():
    """分组只有一个来源（`GROUP_ORDER`）：多出来的分组后台永远不展示，等于配置项消失。"""
    declared = {key for key, _, _ in GROUP_ORDER}

    assert set(SPECS) <= declared
    for group, specs in SPECS.items():
        assert specs, f"分组 {group} 是空的：空分组进 SPECS 只会让后端多写一个判断"
        assert all(spec.group == group for spec in specs)


def test_key_and_field_are_the_same_thing_in_two_spellings():
    """`field` 由 `key` 推导（pydantic-settings 就是按「字段名大写」读环境变量的）。

    这条锁住推导规则本身：将来若真需要两者不同名，必须同时改 `_resolve_field` 与这里，
    而不是在注册表里悄悄多写一列（多写一列就有写错的余地）。
    """
    for spec in SPEC_BY_KEY.values():
        assert spec.field == spec.key.lower()


def test_every_spec_has_default_and_help_text():
    """默认值与帮助文案都从 `Settings` 取；缺任一项，后台的输入提示就是空的。"""
    for spec in SPEC_BY_KEY.values():
        assert isinstance(spec.default_text, str)
        assert spec.help.strip(), f"{spec.key} 没有 description：后台没有可展示的说明"


def test_secret_and_csv_are_declared_explicitly():
    """推不出来的形态必须显式声明：密钥靠它决定加密与掩码，清单靠它决定按原文传递。"""
    assert TAVILY_KEY.kind == "secret"
    assert TAVILY_KEY.is_secret
    assert MCP_SERVERS.kind == "csv"


# ---------------------------------------------------------------------
# kind / choices 的推导
# ---------------------------------------------------------------------
def _derived_kind(spec: SettingSpec) -> str:
    """按注解现推一遍，与注册表里登记的结果对照。"""
    annotation = _unwrap_optional(Settings.model_fields[spec.field].annotation)
    if get_origin(annotation) is Literal:
        return "enum"
    return {bool: "bool", int: "int", float: "float", str: "str"}[annotation]


def test_kind_matches_the_annotation_unless_explicitly_declared():
    """推导得出的 kind 必须与注解一致；`secret`/`csv` 是注解表达不出来的那一类，不参与比对。

    布尔被推成整数、枚举被推成字符串，症状是后台给了一个自由输入框——值存得进去，
    写错了要等重启后加载失败才发现。
    """
    derived_specs = [spec for spec in SPEC_BY_KEY.values() if spec.kind not in ("secret", "csv")]

    mismatched = [
        (spec.key, spec.kind, _derived_kind(spec)) for spec in derived_specs if spec.kind != _derived_kind(spec)
    ]

    assert not mismatched, f"这些项的 kind 与注解不符：{mismatched}"


def test_enum_choices_come_from_the_literal_and_put_the_default_first():
    """枚举的可选值来自 `Literal`，默认值排第一（后台下拉的第一项就是出厂值）。"""
    declared = get_args(_unwrap_optional(Settings.model_fields[GUARD_MODE.field].annotation))

    assert GUARD_MODE.kind == "enum"
    assert set(GUARD_MODE.choices) == {str(item) for item in declared}
    assert GUARD_MODE.choices[0] == Settings.model_fields[GUARD_MODE.field].default


def test_monthly_token_budget_is_registered_as_a_hot_tunable_limit():
    """月度预算必须落在「限流与配额」组且改完立刻生效（每轮现读，不标 restart_required）。

    默认 0 = 不限制、负数被 `ge=0` 挡下：这两条是后台保存路径的唯一校验，
    `coerce` 与启动加载共用，所以在这里锁住就等于锁住了两条路径。
    """
    spec = SPEC_BY_KEY["USAGE_MONTHLY_TOKEN_BUDGET_PER_USER"]

    assert spec.group == "limits"
    assert spec.field == "usage_monthly_token_budget_per_user"
    assert spec.kind == "int"
    assert spec.default == 0
    assert spec.default_text == "0"
    assert not spec.restart_required
    assert coerce(spec, "100000") == 100000
    assert coerce(spec, "0") == 0
    with pytest.raises(SystemConfigError):
        coerce(spec, "-1")


def test_numeric_bounds_are_read_from_the_field_definition():
    """边界只能有一个来源：字段上的 `Field(ge=/gt=/le=/lt=)`，且要带出开闭区间。"""
    assert SANDBOX_CPU.minimum == 0  # 字段上是 gt=0
    assert SANDBOX_CPU.minimum_exclusive is True
    assert SANDBOX_CPU.maximum_exclusive is False
    ratio = SPEC_BY_KEY["CONTEXT_SAFETY_RATIO"]
    assert (ratio.minimum, ratio.maximum) == (0, 1)
    # gt=0、le=1：下界开、上界闭。后台据此提示「大于 0 且不大于 1」并拒绝填 0。
    assert ratio.minimum_exclusive is True
    assert ratio.maximum_exclusive is False
    turns = SPEC_BY_KEY["CONTEXT_COMPACT_KEEP_RECENT_TURNS"]
    assert turns.minimum == 1
    assert turns.minimum_exclusive is False


def test_bool_default_text_is_spelled_the_way_coerce_accepts_it():
    """默认值显示 `False` 而只接受 `false`，会让管理员把默认值存回去时先错一次。"""
    assert SANDBOX_ENABLED.default_text == "false"
    assert SPEC_BY_KEY["LOG_JSON"].default_text == "false"


def test_optional_annotations_are_unwrapped():
    """`X | None` 与 `Optional[X]` 都要剥成 `X`，否则可空字段一律推导失败。"""
    assert _unwrap_optional(str | None) is str
    assert _unwrap_optional(Union[bool, None]) is bool  # noqa: UP007 - 显式构造老写法
    assert _unwrap_optional(int) is int
    # 不是 Optional 的联合类型不剥：那说明这个字段本身不该出现在注册表里
    assert get_origin(_unwrap_optional(str | int)) is types.UnionType


# ---------------------------------------------------------------------
# coerce：写库与启动加载共用的唯一规则
# ---------------------------------------------------------------------
@pytest.mark.parametrize(("raw", "expected"), [("30", 30), (" 0 ", 0), ("+7", 7)])
def test_coerce_int_accepts_plain_and_space_padded_numbers(raw, expected):
    assert coerce(SPEC_BY_KEY["CHAT_RATE_LIMIT_PER_MINUTE"], raw) == expected


@pytest.mark.parametrize("raw", ["abc", "3.5", "", "1_0.5", "-3"])
def test_coerce_int_rejects_non_integers_with_a_named_message(raw):
    """报错必须点名是哪一项：后台只显示「保存失败」等于让管理员去猜。

    `-3` 也在这组：限流配额是 `ge=0`，负数能过 `int()` 却不该过配置校验。
    """
    with pytest.raises(SystemConfigError) as excinfo:
        coerce(SPEC_BY_KEY["CHAT_RATE_LIMIT_PER_MINUTE"], raw)

    assert "CHAT_RATE_LIMIT_PER_MINUTE" in str(excinfo.value)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("true", True), ("YES", True), ("1", True), (" On ", True), ("false", False), ("0", False), (" OFF ", False)],
)
def test_coerce_bool_accepts_common_spellings(raw, expected):
    assert coerce(SANDBOX_ENABLED, raw) is expected


@pytest.mark.parametrize("raw", ["maybe", "", "2", "是"])
def test_coerce_bool_rejects_unknown_spellings(raw):
    with pytest.raises(SystemConfigError):
        coerce(SANDBOX_ENABLED, raw)


def test_coerce_enum_normalises_case_to_the_canonical_choice():
    """`Reject` 与 `reject` 是同一个意思，但下游拿它做 `==` 比较，所以必须归一化。"""
    assert coerce(GUARD_MODE, "Reject") == "reject"
    assert coerce(GUARD_MODE, " compact ") == "compact"


def test_coerce_enum_rejects_values_outside_the_choices_and_lists_them():
    with pytest.raises(SystemConfigError) as excinfo:
        coerce(GUARD_MODE, "loud")

    message = str(excinfo.value)
    assert "CONTEXT_GUARD_MODE" in message
    for choice in GUARD_MODE.choices:
        assert choice in message


def test_coerce_csv_keeps_the_raw_string_for_the_downstream_parser():
    """清单类字段保持字符串：`parse_server_configs` 那一侧本来就自己按 ';' 解析。"""
    raw = "files=url:https://mcp.example.com/mcp; local=stdio:/usr/bin/srv"

    assert coerce(MCP_SERVERS, raw) == raw
    assert coerce(MCP_SERVERS, "  ") == ""


def test_coerce_empty_text_turns_an_optional_field_into_none():
    """可空字段的空串要落成 `None`：下游按 `if settings.fallback_model_name:` 判断，
    空串会被当成「配置了一个空名字」带进 fallback 列表。"""
    assert coerce(SPEC_BY_KEY["FALLBACK_MODEL_NAME"], "   ") is None


def test_coerce_secret_refuses_to_blank_out_the_key():
    """空密钥与「没配」在行为上等价，但库里的行会一直显示「已覆盖」——要清空请走 DELETE。"""
    with pytest.raises(SystemConfigError) as excinfo:
        coerce(TAVILY_KEY, "   ")

    assert "恢复默认" in str(excinfo.value)


def test_coerce_rejects_sandbox_idle_below_the_exec_ceiling():
    """单字段 `ge=60` 不是真实下限：空闲阈值必须盖过最长命令（300s）+ 一轮回收（60s）。

    在线写入绕过了 `Settings` 的跨字段校验器，所以这个下限必须在 `coerce` 里再执行一次，
    否则后台能把 idle 存成 60：长命令跑到一半机器就被回收。
    """
    spec = SPEC_BY_KEY["SANDBOX_IDLE_SECONDS"]

    with pytest.raises(SystemConfigError, match="必须 ≥ 360"):
        coerce(spec, "60")
    assert coerce(spec, "360") == 360


def test_coerce_rejects_out_of_range_numbers_with_the_bound_in_the_message():
    """边界取自 pydantic 的 `Field` 元数据，开区间（gt/lt）也要守住：
    `SANDBOX_CPU` 是 `gt=0`，放行 0 会让每次沙箱创建都失败在服务端。"""
    with pytest.raises(SystemConfigError) as excinfo:
        coerce(SANDBOX_CPU, "0")
    assert "必须大于 0" in str(excinfo.value)

    with pytest.raises(SystemConfigError):
        coerce(SPEC_BY_KEY["CONTEXT_SAFETY_RATIO"], "1.5")


def test_coerce_float_rejects_nan_and_infinity():
    """`float("nan")` 能通过 `float()`，但所有比较都会变成 False——那意味着「永不超限」。"""
    for raw in ("nan", "inf", "-inf"):
        with pytest.raises(SystemConfigError):
            coerce(SPEC_BY_KEY["MODEL_UPSTREAM_TIMEOUT"], raw)


# ---------------------------------------------------------------------
# 密钥掩码
# ---------------------------------------------------------------------
def test_mask_secret_never_leaks_the_plaintext():
    """任何响应体里都只能出现掩码：因此掩码里不能有原文中 8 位以上的连续片段。"""
    secret = "tavily-demo-key-abcdef"

    masked = mask_secret(secret)

    assert masked == f"{secret[:4]}…{secret[-4:]}"
    for length in (5, 6, 7, 8):
        for start in range(len(secret) - length + 1):
            assert secret[start : start + length] not in masked


def test_mask_secret_hides_short_values_entirely():
    """长度不足时一概打满 `*`：露出 8 位就只剩几位不知道，而「4+…+4」在更短的串上也认不出是哪一个。"""
    assert mask_secret("short-key") == "*" * 8
    assert set(mask_secret("12345678901")) == {"*"}


def test_mask_secret_returns_none_for_missing_values():
    assert mask_secret(None) is None
    assert mask_secret("") is None
