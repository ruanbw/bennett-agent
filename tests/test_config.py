"""回归锁：APP_ENV 的选择必须同时支持 shell 与 dotenv 文件。

修复前的行为：
`get_env_files()` 用 `os.getenv("APP_ENV", "development")` 判定环境，而此时
pydantic-settings 尚未加载任何 dotenv 文件。后果有两层——

1. 写进 `.env` 的 `APP_ENV=staging` 完全无法选择环境；
2. 更糟的是 `.env.development` 会被顺带加载，它自带的 `APP_ENV=development`
   位于加载序列靠后位置（优先级更高），于是反过来覆盖运维的意图，且全程静默。

下面的用例覆盖进程环境变量、`.env.local`、`.env` 三条来源与加载顺序。
本文件同时锁住配置守卫的新语义：app_env 归一化与白名单、生产级环境（production/staging）
的强密钥与 Secure cookie、/docs 开关、数值下限、CORS 解析、密钥目录，以及校验失败时
不把密钥输入打进异常文本。
"""

import importlib
import logging

import pytest
from pydantic import ValidationError

from app.config.settings import (
    DEFAULT_APP_ENV,
    DEFAULT_AUTH_SECRET,
    SECRETS_DIR_ENV,
    Settings,
    get_env_files,
    resolve_app_env,
    secrets_dir_from_env,
)

#: 告警去重标志挂在**模块**上（不是实例上），而 `app.config.settings` 这个属性名已经被包
#: `__init__` 里的 Settings 实例占用，所以用 `importlib` 直接取模块对象。
settings_module = importlib.import_module("app.config.settings")


@pytest.fixture
def project_dir(tmp_path, monkeypatch):
    """隔离的「项目根」，同时清掉进程里的 APP_ENV 干扰。"""
    monkeypatch.delenv("APP_ENV", raising=False)
    return tmp_path


def write_env_file(base, name, app_env=None):
    lines = ["# 测试夹具"]
    if app_env is not None:
        lines.append(f"APP_ENV={app_env}")
    (base / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


def file_names(files):
    return [f.name for f in files]


# ---------------------------------------------------------------------
# resolve_app_env
# ---------------------------------------------------------------------
def test_defaults_to_development_without_any_config(project_dir):
    assert resolve_app_env(project_dir) == DEFAULT_APP_ENV


def test_process_env_wins_over_dotenv(project_dir, monkeypatch):
    write_env_file(project_dir, ".env", app_env="staging")
    monkeypatch.setenv("APP_ENV", "production")
    assert resolve_app_env(project_dir) == "production"


@pytest.mark.parametrize("raw,expected", [("PRODUCTION", "production"), ("  Staging  ", "staging")])
def test_env_name_is_normalised(project_dir, monkeypatch, raw, expected):
    monkeypatch.setenv("APP_ENV", raw)
    assert resolve_app_env(project_dir) == expected


def test_app_env_can_come_from_dotenv(project_dir):
    """修复前此用例返回 'development'。"""
    write_env_file(project_dir, ".env", app_env="staging")
    assert resolve_app_env(project_dir) == "staging"


def test_env_local_beats_env(project_dir):
    write_env_file(project_dir, ".env", app_env="staging")
    write_env_file(project_dir, ".env.local", app_env="production")
    assert resolve_app_env(project_dir) == "production"


def test_env_name_is_not_read_from_env_specific_files(project_dir):
    """.env.{env} 的文件名由 APP_ENV 决定，不能参与判定它自身，否则形成循环依赖。"""
    write_env_file(project_dir, ".env.development", app_env="development")
    write_env_file(project_dir, ".env.production", app_env="production")
    assert resolve_app_env(project_dir) == DEFAULT_APP_ENV


def test_blank_app_env_in_file_is_ignored(project_dir):
    write_env_file(project_dir, ".env", app_env="")
    assert resolve_app_env(project_dir) == DEFAULT_APP_ENV


# ---------------------------------------------------------------------
# get_env_files
# ---------------------------------------------------------------------
def test_env_specific_file_is_not_loaded_for_another_env(project_dir):
    """核心回归：APP_ENV=staging 时不得加载 .env.development。

    修复前 env_files 为 ['.env', '.env.development']，靠后者优先级更高，
    于是 .env.development 里的 APP_ENV=development 反压了 .env 的 staging。
    """
    write_env_file(project_dir, ".env", app_env="staging")
    write_env_file(project_dir, ".env.development", app_env="development")

    assert file_names(get_env_files(project_dir)) == [".env"]


def test_load_order_is_low_to_high_priority(project_dir):
    """pydantic-settings 对 env_file 元组按「靠后者覆盖靠前者」处理。"""
    write_env_file(project_dir, ".env", app_env="staging")
    write_env_file(project_dir, ".env.local")
    write_env_file(project_dir, ".env.staging")
    write_env_file(project_dir, ".env.staging.local")

    assert file_names(get_env_files(project_dir)) == [
        ".env",
        ".env.local",
        ".env.staging",
        ".env.staging.local",
    ]


def test_missing_files_are_skipped(project_dir):
    write_env_file(project_dir, ".env", app_env="staging")
    assert file_names(get_env_files(project_dir)) == [".env"]


def test_empty_directory_yields_no_files(project_dir):
    assert get_env_files(project_dir) == ()


def test_env_specific_file_lookup_lowercases_app_env(project_dir, monkeypatch):
    """APP_ENV=Production 也必须能命中 .env.production 文件。"""
    monkeypatch.setenv("APP_ENV", "Production")
    write_env_file(project_dir, ".env.production")

    assert file_names(get_env_files(project_dir)) == [".env.production"]


def test_settings_applies_env_file_order(project_dir):
    """env_file 元组靠后者覆盖靠前者：.env.staging 必须压过 .env。"""
    (project_dir / ".env").write_text("APP_ENV=staging\nASSISTANT_NAME=from-base\n", encoding="utf-8")
    # staging 现在是生产级环境，启动守卫要求强密钥与 Secure cookie。
    (project_dir / ".env.staging").write_text(
        f"ASSISTANT_NAME=from-staging\nAUTH_SECRET={STRONG_TEST_SECRET}\nAUTH_COOKIE_SECURE=true\n",
        encoding="utf-8",
    )

    config = Settings(_env_file=get_env_files(project_dir))

    assert config.app_env == "staging"
    assert config.assistant_name == "from-staging"


# ---------------------------------------------------------------------
# app_env 归一化与白名单
# ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [("  STAGING  ", "staging"), ("Test", "test"), ("DEVELOPMENT", "development")],
)
def test_app_env_is_stripped_and_lowercased(raw, expected):
    # staging 属生产级环境：构造时得给一套过守卫的密钥/cookie 配置。
    config = Settings(
        app_env=raw,
        auth_secret=STRONG_TEST_SECRET,
        auth_cookie_secure=True,
        _env_file=None,
    )

    assert config.app_env == expected


def test_production_app_env_is_normalised_before_guard():
    """APP_ENV=Production 必须与守卫里的 'production' 等价（修复前会静默绕过）。"""
    with pytest.raises(ValidationError) as exc:
        Settings(
            app_env="  Production  ",
            auth_secret=DEFAULT_AUTH_SECRET,
            auth_cookie_secure=True,
            _env_file=None,
        )

    assert "AUTH_SECRET" in str(exc.value)


@pytest.mark.parametrize("raw", ["prod", "prd", "Productionn", "", "  "])
def test_unknown_app_env_is_rejected(raw):
    """拼错的环境名会让 .env.{env} 静默不加载，必须启动即报错。"""
    with pytest.raises(ValidationError) as exc:
        Settings(app_env=raw, _env_file=None)

    assert "app_env" in str(exc.value)
    assert "development" in str(exc.value)  # 错误信息列出白名单


# ---------------------------------------------------------------------
# 认证密钥守卫
# ---------------------------------------------------------------------
#: 38 字符、不含任何占位词的生产级测试密钥（仅测试用，不要复用）。
STRONG_TEST_SECRET = "Zx9Qm2Lp7Rv4Tn8Wc3Hk6Bs1Yd5Gj0Fa2Me4Uu"


def test_production_rejects_placeholder_auth_secret():
    """生产环境用默认密钥等于没有密钥：任何人都能伪造重置密码令牌。

    这里选择启动即报错而不是打日志警告——警告会被忽略，而后果是任意账号可被接管。
    """
    with pytest.raises(ValidationError) as exc:
        Settings(
            app_env="production",
            auth_secret=DEFAULT_AUTH_SECRET,
            auth_cookie_secure=True,
            _env_file=None,
        )

    assert "AUTH_SECRET" in str(exc.value)


@pytest.mark.parametrize(
    "secret",
    [
        "replace-with-a-strong-random-value",
        "CHANGE-ME-PLEASE-DO-IT-NOW-1234567890",
        "your-own-secret-value-here-1234567890abc",
        "example-secret-value-1234567890abcdefgh",
        "placeholder-secret-1234567890abcdefghij",
        "insecure-secret-1234567890abcdefghijkl",
    ],
)
def test_production_rejects_placeholder_words_case_insensitively(secret):
    """这些串都 ≥32 字符，失败原因只能是占位词而不是长度。"""
    with pytest.raises(ValidationError) as exc:
        Settings(app_env="production", auth_secret=secret, auth_cookie_secure=True, _env_file=None)

    assert "AUTH_SECRET" in str(exc.value)


@pytest.mark.parametrize("secret", ["only-31-characters-secret-12345", "short"])
def test_production_rejects_short_auth_secret(secret):
    with pytest.raises(ValidationError) as exc:
        Settings(app_env="production", auth_secret=secret, auth_cookie_secure=True, _env_file=None)

    assert "AUTH_SECRET" in str(exc.value)


def test_production_accepts_secret_at_minimum_length():
    """下限是 32：恰好 32 个字符必须放行（把 < 写成 <= 会被这条挡住）。"""
    secret = "abcdefghijklmnopqrstuvwxyz012345"
    assert len(secret) == 32

    config = Settings(app_env="production", auth_secret=secret, auth_cookie_secure=True, _env_file=None)

    assert config.auth_secret == secret


def test_production_accepts_a_real_secret():
    config = Settings(
        app_env="production",
        auth_secret=STRONG_TEST_SECRET,
        auth_cookie_secure=True,
        _env_file=None,
    )

    assert config.app_env == "production"


def test_development_allows_placeholder_secret():
    """守卫只针对生产：否则本地起服务都要先配密钥，开发体验没必要这么重。"""
    config = Settings(app_env="development", auth_secret=DEFAULT_AUTH_SECRET, _env_file=None)

    assert config.auth_secret == DEFAULT_AUTH_SECRET


def test_validation_errors_do_not_dump_secret_input():
    """校验失败时异常文本会进日志，不能把整个输入字典（含各类密钥）带出去。"""
    with pytest.raises(ValidationError) as exc:
        Settings(
            app_env="production",
            auth_secret=DEFAULT_AUTH_SECRET,
            litellm_api_key="sk-live-LEAK-CANARY-1234567890",
            tavily_api_key="tvly-LEAK-CANARY-1234567890",
            auth_cookie_secure=True,
            _env_file=None,
        )

    rendered = str(exc.value)

    assert "input_value" not in rendered
    assert DEFAULT_AUTH_SECRET not in rendered
    assert "LEAK-CANARY" not in rendered


# ---------------------------------------------------------------------
# 生产 cookie 守卫
# ---------------------------------------------------------------------
def test_production_rejects_insecure_cookie():
    """明文 HTTP 下会话 cookie 可被链路上任意一跳截获。"""
    with pytest.raises(ValidationError) as exc:
        Settings(
            app_env="production",
            auth_secret=STRONG_TEST_SECRET,
            auth_cookie_secure=False,
            _env_file=None,
        )

    assert "AUTH_COOKIE_SECURE" in str(exc.value)


def test_development_allows_insecure_cookie():
    """本地 http 调试必须允许 false，否则浏览器不回传 cookie。"""
    config = Settings(app_env="development", auth_cookie_secure=False, _env_file=None)

    assert config.auth_cookie_secure is False


# ---------------------------------------------------------------------
# 数值范围
# ---------------------------------------------------------------------
@pytest.mark.parametrize("value", [-10, 0, 59])
def test_session_lifetime_below_minimum_is_rejected(value):
    """0 会让服务端会话「永不过期」而 cookie 立即删除，语义相反，必须拒绝。"""
    with pytest.raises(ValidationError) as exc:
        Settings(session_lifetime_seconds=value, _env_file=None)

    assert "session_lifetime_seconds" in str(exc.value)


def test_session_lifetime_minimum_is_accepted():
    assert Settings(session_lifetime_seconds=60, _env_file=None).session_lifetime_seconds == 60


@pytest.mark.parametrize("field", ["chat_rate_limit_per_minute", "auth_rate_limit_per_minute"])
def test_rate_limit_rejects_negative_values(field):
    with pytest.raises(ValidationError) as exc:
        Settings(**{field: -1}, _env_file=None)

    assert field in str(exc.value)


@pytest.mark.parametrize("field", ["chat_rate_limit_per_minute", "auth_rate_limit_per_minute"])
def test_zero_rate_limit_still_means_disabled(field):
    """0=关闭限流是既有语义（app/api/rate_limit.py 依赖它），不能被下限改掉。"""
    assert getattr(Settings(**{field: 0}, _env_file=None), field) == 0


@pytest.mark.parametrize("value", [-1, -0.5])
def test_model_upstream_timeout_rejects_negative_values(value):
    with pytest.raises(ValidationError) as exc:
        Settings(model_upstream_timeout=value, _env_file=None)

    assert "model_upstream_timeout" in str(exc.value)


def test_model_upstream_timeout_zero_means_unlimited():
    assert Settings(model_upstream_timeout=0, _env_file=None).model_upstream_timeout == 0


# ---------------------------------------------------------------------
# CORS 解析与新字段
# ---------------------------------------------------------------------
@pytest.mark.parametrize("raw", ["", "   ", ",,", " , "])
def test_cors_origins_blank_falls_back_to_defaults(raw):
    """默认名单覆盖两个前端 dev server：用户端 5173 与管理后台 5174。"""
    assert Settings(cors_allowed_origins=raw, _env_file=None).get_cors_origins() == [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
    ]


@pytest.mark.parametrize("app_env", ["production", "staging"])
def test_cors_origins_blank_in_production_like_does_not_fall_back_to_localhost(app_env):
    """生产级环境留空就是「不开放跨域」：悄悄放行 localhost 会让本地页面带凭据读生产 API。

    `staging` 与 `production` 同档：它承接入网测试流量、常连着生产数据的一份拷贝，却没有
    生产那套 WAF——把这一档当成开发环境，恰好是最容易被忽略的漏法。
    """
    config = Settings(
        app_env=app_env,
        auth_secret="x" * 40,
        auth_cookie_secure=True,
        cors_allowed_origins="",
        _env_file=None,
    )

    assert config.get_cors_origins() == []


def test_cors_origins_trims_whitespace_and_drops_empty_entries():
    config = Settings(cors_allowed_origins=" http://a.example ,, http://b.example ", _env_file=None)

    assert config.get_cors_origins() == ["http://a.example", "http://b.example"]


def test_cors_origins_strips_trailing_slashes_and_deduplicates():
    """浏览器 Origin 从不带斜杠；配置里手滑带的斜杠不能让它永远匹配不上。"""
    config = Settings(
        cors_allowed_origins="http://a.example/ , http://b.example//, http://a.example",
        _env_file=None,
    )

    assert config.get_cors_origins() == ["http://a.example", "http://b.example"]


def test_cors_origins_skips_protocol_only_garbage():
    config = Settings(cors_allowed_origins="http://, ,https://b.example/", _env_file=None)

    assert config.get_cors_origins() == ["https://b.example"]


def test_cors_origins_wildcard_is_preserved():
    assert Settings(cors_allowed_origins="*", _env_file=None).get_cors_origins() == ["*"]


def test_new_fields_have_expected_defaults():
    config = Settings(_env_file=None)

    assert config.cors_allow_credentials is False
    assert config.enable_api_docs is None  # None=自动：production 关闭，其余环境开启
    assert config.auth_cookie_samesite is None  # None=自动，见 resolved_cookie_samesite


# ---------------------------------------------------------------------
# SameSite 与跨站部署
# ---------------------------------------------------------------------
def test_samesite_defaults_to_lax_for_same_site_deployments():
    """同源部署（Vite 代理 / 同站反代）用 lax：跨站请求本来就不该带这个 cookie。"""
    assert Settings(app_env="development", _env_file=None).resolved_cookie_samesite() == "lax"


def test_credentials_mode_switches_samesite_to_none():
    """跨站 fetch 只在 SameSite=None 时回传 cookie；写死 lax 会变成「登录成功但 401」。"""
    config = Settings(
        app_env="development",
        cors_allow_credentials=True,
        auth_cookie_secure=True,
        _env_file=None,
    )

    assert config.resolved_cookie_samesite() == "none"


def test_explicit_samesite_wins_over_the_derived_default():
    """显式配置优先：同站部署想收紧到 strict 时不必改 cors_allow_credentials。"""
    config = Settings(
        app_env="development",
        cors_allow_credentials=True,
        auth_cookie_secure=True,
        auth_cookie_samesite="strict",
        _env_file=None,
    )

    assert config.resolved_cookie_samesite() == "strict"


def test_samesite_none_without_secure_is_rejected():
    """浏览器会丢弃「SameSite=None 但没有 Secure」的 cookie，启动即报错。"""
    with pytest.raises(ValidationError) as exc:
        Settings(
            app_env="development",
            cors_allow_credentials=True,
            auth_cookie_secure=False,
            _env_file=None,
        )

    message = str(exc.value)
    assert "SameSite=None" in message
    assert "AUTH_COOKIE_SECURE" in message


def test_samesite_none_with_secure_is_allowed():
    config = Settings(
        app_env="development",
        cors_allow_credentials=False,
        auth_cookie_secure=True,
        auth_cookie_samesite="none",
        _env_file=None,
    )

    assert config.resolved_cookie_samesite() == "none"


# ---------------------------------------------------------------------
# 上下文窗口预算
# ---------------------------------------------------------------------
def test_context_guard_defaults_are_conservative():
    config = Settings(_env_file=None)

    # 默认压缩而不是直接拒绝：拒绝是「判定对了但把用户的路走死」——他的消息已经
    # 落库，下一轮只会更长，于是这个会话从此不可用。压缩同样是「改了模型看到的
    # 上下文」，所以它必须下发 `compaction` 事件告诉用户（见 tests/test_events.py）。
    assert config.context_guard_mode == "compact"
    assert config.context_reserve_tokens == 8192
    assert config.context_safety_ratio == 0.9
    assert config.context_compact_keep_recent_turns == 4
    assert config.context_compact_message_max_chars == 4_000


@pytest.mark.parametrize("mode", ["off", "reject", "compact"])
def test_context_guard_accepts_the_documented_modes(mode):
    assert Settings(context_guard_mode=mode, _env_file=None).context_guard_mode == mode


@pytest.mark.parametrize("mode", ["", "OFF", "skip", "block", "trim"])
def test_context_guard_rejects_unknown_modes(mode):
    """拼错的模式必须启动即报错。

    静默回落到某个默认值是最坏的一种：运维以为已经关掉了守卫（或者已经改成裁剪），
    实际还在拒绝用户的请求。
    """
    with pytest.raises(ValidationError) as exc:
        Settings(context_guard_mode=mode, _env_file=None)

    assert "context_guard_mode" in str(exc.value)


@pytest.mark.parametrize("turns", [0, -1])
def test_compact_keep_recent_turns_must_keep_at_least_one(turns):
    """保留 0 轮会让压缩把最后一条（本轮问题）也折叠掉。

    那等于替用户改问题：真正被送去模型的历史与用户输入的不再一致，而这不会有
    任何报错，只会让回答开始答非所问。
    """
    with pytest.raises(ValidationError) as exc:
        Settings(context_compact_keep_recent_turns=turns, _env_file=None)

    assert "context_compact_keep_recent_turns" in str(exc.value)


@pytest.mark.parametrize("chars", [0, 100, -5])
def test_compact_message_max_chars_has_a_floor(chars):
    """太小会把每条旧消息压成几个字，等于直接丢历史而不是压缩。"""
    with pytest.raises(ValidationError) as exc:
        Settings(context_compact_message_max_chars=chars, _env_file=None)

    assert "context_compact_message_max_chars" in str(exc.value)


@pytest.mark.parametrize("ratio", [0, -0.1, 1.5])
def test_context_safety_ratio_must_be_a_fraction(ratio):
    """0 会把可用上限压成零（所有请求都超限），>1 等于没有余量。"""
    with pytest.raises(ValidationError) as exc:
        Settings(context_safety_ratio=ratio, _env_file=None)

    assert "context_safety_ratio" in str(exc.value)


def test_context_reserve_rejects_negative_values():
    with pytest.raises(ValidationError) as exc:
        Settings(context_reserve_tokens=-1, _env_file=None)

    assert "context_reserve_tokens" in str(exc.value)


# ---------------------------------------------------------------------
# 会话 cookie 名：前缀有硬性属性要求，配错时浏览器静默丢 cookie
# ---------------------------------------------------------------------
def _settings(**overrides):
    base = {"_env_file": None, "auth_secret": "x" * 40}
    base.update(overrides)
    return Settings(**base)


def test_host_prefixed_cookie_requires_secure():
    """`__Host-` 前缀必须配 Secure：否则浏览器直接丢 cookie，表现为「登录 204 但下一个请求 401」。"""
    with pytest.raises(ValidationError) as excinfo:
        _settings(auth_cookie_name="__Host-bennett", auth_cookie_secure=False)

    message = str(excinfo.value)
    assert "__Host-" in message
    assert "AUTH_COOKIE_SECURE=true" in message


def test_host_prefixed_cookie_is_fine_with_secure():
    configured = _settings(auth_cookie_name="__Host-bennett", auth_cookie_secure=True)
    assert configured.auth_cookie_name == "__Host-bennett"


def test_secure_prefixed_cookie_requires_secure():
    with pytest.raises(ValidationError) as excinfo:
        _settings(auth_cookie_name="__Secure-bennett", auth_cookie_secure=False)

    assert "__Secure-" in str(excinfo.value)


def test_plain_cookie_name_still_works_without_secure():
    """本地 http 调试必须继续可用：不带前缀的名字不需要 Secure。"""
    configured = _settings(auth_cookie_name="bennett_session", auth_cookie_secure=False)
    assert configured.auth_cookie_name == "bennett_session"


@pytest.mark.parametrize("name", ["bad name", "semi;colon", "中文名", "a,b"])
def test_illegal_cookie_name_is_rejected(name):
    """cookie 名必须是 RFC 6265 的 token：带空格/分号时浏览器与代理行为未定义。"""
    with pytest.raises(ValidationError) as excinfo:
        _settings(auth_cookie_name=name)

    assert "不是合法的 cookie 名" in str(excinfo.value)


# ---------------------------------------------------------------------
# 生产级环境（production / staging）的守卫
# ---------------------------------------------------------------------
@pytest.mark.parametrize("app_env", ["production", "staging"])
def test_production_like_envs_reject_placeholder_auth_secret(app_env):
    """staging 通常也能被公网访问：守卫只认字面量 production 时，它会接受仓库里的
    占位密钥 → 任何人都能用公开密钥伪造重置密码令牌，接管任意账号。
    """
    with pytest.raises(ValidationError) as exc:
        Settings(
            app_env=app_env,
            auth_secret=DEFAULT_AUTH_SECRET,
            auth_cookie_secure=True,
            _env_file=None,
        )

    assert "AUTH_SECRET" in str(exc.value)


@pytest.mark.parametrize("app_env", ["production", "staging"])
def test_production_like_envs_require_secure_cookie(app_env):
    """明文 HTTP 上会话 token 可被链路上任意一跳截获。"""
    with pytest.raises(ValidationError) as exc:
        Settings(
            app_env=app_env,
            auth_secret=STRONG_TEST_SECRET,
            auth_cookie_secure=False,
            _env_file=None,
        )

    assert "AUTH_COOKIE_SECURE" in str(exc.value)


def test_staging_accepts_a_hardened_config():
    """收紧必须落在「占位密钥 / 明文 cookie」上，而不是让 staging 根本起不来。"""
    config = Settings(
        app_env="staging",
        auth_secret=STRONG_TEST_SECRET,
        auth_cookie_secure=True,
        _env_file=None,
    )

    assert config.app_env == "staging"


# ---------------------------------------------------------------------
# 生产环境开放注册：告警而不是启动失败
# ---------------------------------------------------------------------
@pytest.mark.parametrize("app_env", ["production", "staging"])
def test_production_like_envs_warn_when_open_registration_is_enabled(caplog, monkeypatch, app_env):
    """默认值刻意不改（改成默认关闭会让现有部署的预期行为突变），但必须留一条说得清后果的告警。

    本服务用的是服务端统一配置的模型 key：公开注册等于「任何人注册一个账号就能烧你的额度」，
    而且没有任何其它信号——没有报错、没有指标、日志里也没有痕迹。
    """
    monkeypatch.setattr(settings_module, "_registration_warning_emitted", False)

    with caplog.at_level(logging.WARNING, logger=settings_module.__name__):
        Settings(
            app_env=app_env,
            auth_secret=STRONG_TEST_SECRET,
            auth_cookie_secure=True,
            registration_enabled=True,
            _env_file=None,
        )

    warnings = [record for record in caplog.records if "公开注册" in record.getMessage()]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "模型额度" in message, "文案必须说清后果，否则运维会当成又一条无关的噪声"
    assert "REGISTRATION_ENABLED=false" in message, "告警要给出怎么关掉"


def test_open_registration_warning_is_emitted_only_once(caplog, monkeypatch):
    """`Settings` 会被构造多次（测试、`--reload` 的子进程重导入）：每次都打就变成噪声，
    而噪声日志会被过滤掉——那等于没告警。"""
    monkeypatch.setattr(settings_module, "_registration_warning_emitted", False)

    with caplog.at_level(logging.WARNING, logger=settings_module.__name__):
        for _ in range(3):
            Settings(
                app_env="production",
                auth_secret=STRONG_TEST_SECRET,
                auth_cookie_secure=True,
                registration_enabled=True,
                _env_file=None,
            )

    assert len([record for record in caplog.records if "公开注册" in record.getMessage()]) == 1


@pytest.mark.parametrize("app_env", ["production", "staging"])
def test_closed_registration_does_not_warn(caplog, monkeypatch, app_env):
    """对照组：显式关掉注册是正确配置，不该告警（否则「有告警 = 有问题」这个前提就废了）。"""
    monkeypatch.setattr(settings_module, "_registration_warning_emitted", False)

    with caplog.at_level(logging.WARNING, logger=settings_module.__name__):
        config = Settings(
            app_env=app_env,
            auth_secret=STRONG_TEST_SECRET,
            auth_cookie_secure=True,
            registration_enabled=False,
            _env_file=None,
        )

    assert config.registration_enabled is False
    assert not [record for record in caplog.records if "公开注册" in record.getMessage()]


def test_development_open_registration_does_not_warn(caplog, monkeypatch):
    """本地开发默认就开着注册：那不是风险，告警只会训练人忽略告警。"""
    monkeypatch.setattr(settings_module, "_registration_warning_emitted", False)

    with caplog.at_level(logging.WARNING, logger=settings_module.__name__):
        config = Settings(app_env="development", registration_enabled=True, _env_file=None)

    assert config.registration_enabled is True
    assert not [record for record in caplog.records if "公开注册" in record.getMessage()]


@pytest.mark.parametrize("app_env", ["development", "test"])
def test_non_production_like_envs_keep_local_defaults(app_env):
    """本地开发 / 测试必须继续接受占位密钥与非 Secure cookie，否则起服务就得先配密钥。"""
    config = Settings(app_env=app_env, auth_secret=DEFAULT_AUTH_SECRET, auth_cookie_secure=False, _env_file=None)

    assert config.auth_cookie_secure is False


@pytest.mark.parametrize(
    "app_env,expected",
    [("production", False), ("staging", False), ("development", True), ("test", True)],
)
def test_api_docs_follow_the_same_production_like_rule(monkeypatch, app_env, expected):
    """/docs 与 openapi.json 同属侦察面：staging 不能落回开发的「全开」默认值。"""
    from app import server

    monkeypatch.setattr(server.settings, "app_env", app_env)
    monkeypatch.setattr(server.settings, "enable_api_docs", None)

    assert server._api_docs_enabled() is expected


# ---------------------------------------------------------------------
# CSRF 任意源开关
# ---------------------------------------------------------------------
def test_csrf_allow_any_origin_is_off_by_default():
    """`*` 只影响 CORS 响应头；放开任意源写请求必须显式打开这个开关。"""
    assert Settings(_env_file=None).csrf_allow_any_origin is False


# ---------------------------------------------------------------------
# 从文件读密钥（Docker / K8s secrets）
# ---------------------------------------------------------------------
def test_secrets_dir_env_var_is_optional(monkeypatch):
    """未设置（或全空白）= 不启用该来源，以免目录不存在时每进程刷一条 warning。"""
    monkeypatch.delenv(SECRETS_DIR_ENV, raising=False)
    assert secrets_dir_from_env() is None

    monkeypatch.setenv(SECRETS_DIR_ENV, "  ")
    assert secrets_dir_from_env() is None

    monkeypatch.setenv(SECRETS_DIR_ENV, " /run/secrets ")
    assert secrets_dir_from_env() == "/run/secrets"


def test_secret_files_supply_field_values(tmp_path):
    """`/run/secrets` 挂载的是文件：目录下与字段同名的文件内容必须真的被读进来。"""
    (tmp_path / "auth_secret").write_text(STRONG_TEST_SECRET + "\n", encoding="utf-8")

    config = Settings(_env_file=None, _secrets_dir=str(tmp_path))

    assert config.auth_secret == STRONG_TEST_SECRET


# ---------------------------------------------------------------------
# 提供商 API Key 的加密密钥（与签名密钥分开）
# ---------------------------------------------------------------------
def test_provider_key_secret_defaults_to_fallback():
    """不设 = 回退 AUTH_SECRET：旧部署升级后不必改配置，密文仍按原密钥解。

    两个都必须是 None（而不是空串）：`secret_box` 用「空 = 没配」决定是否回退。
    """
    config = Settings(_env_file=None)

    assert config.provider_key_secret is None
    assert config.provider_key_secret_previous is None


def test_provider_key_secret_accepts_a_strong_value():
    """显式设置的值要原样读到，否则轮换后新旧进程会算出不同的密钥。"""
    key = "k" * 48

    config = Settings(provider_key_secret=key, provider_key_secret_previous=key + "x", _env_file=None)

    assert config.provider_key_secret == key
    assert config.provider_key_secret_previous == key + "x"


@pytest.mark.parametrize("app_env", ["production", "staging"])
def test_production_like_envs_reject_weak_provider_key_secret(app_env):
    """弱加密密钥的症状是「一切正常」：库里的 API Key 可被离线爆破，没有任何报错。

    所以与 AUTH_SECRET 一样在启动时拒绝，而不是打一条会被忽略的警告。
    """
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            app_env=app_env,
            auth_secret=STRONG_TEST_SECRET,
            provider_key_secret="short",
            auth_cookie_secure=True,
            _env_file=None,
        )

    assert "PROVIDER_KEY_SECRET" in str(excinfo.value)


def test_production_accepts_fallback_without_provider_key_secret():
    """没设 PROVIDER_KEY_SECRET 时用 AUTH_SECRET（已校验过强度），不能因此起不来。"""
    config = Settings(
        app_env="production",
        auth_secret=STRONG_TEST_SECRET,
        auth_cookie_secure=True,
        _env_file=None,
    )

    assert config.provider_key_secret is None


# ---------------------------------------------------------------------
# 权限上限的默认值（最小权限）
# ---------------------------------------------------------------------
def test_permission_ceiling_default_excludes_execute_manage_and_dangerous():
    """默认上限保留沙箱读写与联网，但不含 execute / manage / dangerous。

    这一条为什么放在配置层钉：`permission_ceiling` 的默认值曾经是空串，而
    `configured_ceiling()` 把空串解释成「七个键全开」——于是任何客户端只要在
    `POST /api/chat` 里声明 `permissions:[..., "manage"]`，`sandbox_reset` 就零审批执行。
    默认值本身是安全策略的一部分，改它等于改攻击面，所以要有回归锁。
    """
    config = Settings(_env_file=None)

    assert config.permission_ceiling == "read,write,network,external"


def test_permission_ceiling_can_be_narrowed_to_nothing_grantable():
    """显式设成单个键时按原样保留；空串不再有「全开」这个特殊含义。"""
    config = Settings(permission_ceiling="read", _env_file=None)
    assert config.permission_ceiling == "read"

    blank = Settings(permission_ceiling="", _env_file=None)
    assert blank.permission_ceiling == "", "配置层不改写输入，空值的语义由 configured_ceiling 决定"


# ---------------------------------------------------------------------
# 沙箱产物保留天数：默认关是硬要求（不设规则 = 不动既有桶策略）
# ---------------------------------------------------------------------
def test_sandbox_artifact_retention_defaults_to_off():
    """默认 0：应用不得在没人显式开启时给共用桶下发任何生命周期规则。"""
    assert Settings(_env_file=None).sandbox_artifact_retention_days == 0


@pytest.mark.parametrize("value", [-1, 3651])
def test_sandbox_artifact_retention_range_is_bounded(value):
    """负数没有语义；超过 10 年只可能是手滑多写了个 0，不该变成「改了等于没改」。"""
    with pytest.raises(ValidationError) as exc:
        Settings(sandbox_artifact_retention_days=value, _env_file=None)

    assert "sandbox_artifact_retention_days" in str(exc.value)


@pytest.mark.parametrize("value", [0, 30, 3650])
def test_sandbox_artifact_retention_accepts_zero_and_reasonable_values(value):
    assert Settings(sandbox_artifact_retention_days=value, _env_file=None).sandbox_artifact_retention_days == value
