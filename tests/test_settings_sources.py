"""配置源优先级：挂载的 secret 文件必须压过进程环境与 .env。"""

from app.config.settings import Settings


def test_secret_files_outrank_env_and_dotenv():
    """挂载的 secret 文件必须压过进程环境与 `.env`。

    这条锁的是 `settings_customise_sources` 的顺序。pydantic-settings 默认把 secrets 排在
    env/dotenv 之后，于是运维把密钥挪进 `/run/secrets` 之后，`.env` 里残留的旧值仍然生效——
    可能是已经泄露、正在轮换的那个。两者都「能用」，日志干净，没有任何信号。
    """
    init, env, dotenv, secrets = (object() for _ in range(4))

    order = Settings.settings_customise_sources(Settings, init, env, dotenv, secrets)  # type: ignore[arg-type]

    assert order[0] is init, "显式 kwargs 仍应最优先（测试/脚本用）"
    assert order[1] is secrets, "挂载密钥必须排在环境变量之前"
    assert order.index(secrets) < order.index(env)
    assert order.index(secrets) < order.index(dotenv)
