import logging
import os
import re
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from app.config.logging_setup import parse_log_level

BASE_DIR = Path(__file__).resolve().parent.parent.parent

DEFAULT_APP_ENV = "development"

#: 环境名白名单。拼错（prod/Productionn）会让 .env.{env} 静默加载不到，所以不认识的取值必须报错。
ALLOWED_APP_ENVS = frozenset({"development", "production", "staging", "test"})

#: 需要按生产标准收紧的环境名。`staging` 通常能被公网访问，且用的是同一套镜像与配置模板，
#: 所以「非开发环境」一律 fail closed；只在 development/test 才允许占位密钥与非 Secure cookie，
#: 否则 staging 会落回开发行为，用仓库里公开的占位 AUTH_SECRET 即可伪造重置令牌。
PRODUCTION_LIKE_APP_ENVS = frozenset({"production", "staging"})


def is_production_like(app_env: str) -> bool:
    """该环境是否按生产标准校验（守卫条件与 /docs 开关共用，避免各处各写一份字面量比较）。"""
    return app_env in PRODUCTION_LIKE_APP_ENVS


logger = logging.getLogger(__name__)

#: 开放注册的告警是否已经打过。`Settings` 会被构造多次（测试、`--reload` 的子进程重导入），
#: 每次都打就成了噪声日志，而噪声日志会被过滤掉——那等于没告警。
_registration_warning_emitted = False


#: 认证密钥的占位默认值。生产环境若仍是这个值，启动时直接报错而不是静默放行。
DEFAULT_AUTH_SECRET = "dev-insecure-secret-change-me"

#: 桶名正则（S3 兼容规则）。不匹配的桶名在 AWS 上建不出来，在自建网关上是未定义行为。
S3_BUCKET_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")

#: 合法 cookie 名（RFC 6265 token）。前缀 `__Host-` / `__Secure-` 也落在这个集合里。
COOKIE_NAME_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

#: 最小长度与占位词：只挡默认值不够，抄一句「replace-with-a-strong-random-value」同样没有强度。
MIN_PRODUCTION_SECRET_LENGTH = 32
_PLACEHOLDER_SECRET_PATTERN = re.compile(
    r"change-me|replace-with|your-|example|placeholder|insecure",
    re.IGNORECASE,
)


def _is_weak_auth_secret(secret: str) -> bool:
    """密钥是否弱：默认占位值、含占位词（大小写不敏感）、或长度不足。"""
    if secret == DEFAULT_AUTH_SECRET or len(secret) < MIN_PRODUCTION_SECRET_LENGTH:
        return True
    return bool(_PLACEHOLDER_SECRET_PATTERN.search(secret))


#: API Key 占位词。照抄 `.env.example` 的 `tvly-your-api-key` 时值非空，工具会「看起来已配置」，
#: 真正调用时才 401；识别成未配置比让它进装配更诚实，能力探针也不会谎报。
_PLACEHOLDER_API_KEY_PATTERN = re.compile(
    r"your[-_ ]?(?:api[-_]?)?key|your[-_ ]?secret|change[-_]?me|replace[-_]?me|placeholder|example",
    re.IGNORECASE,
)


def is_usable_api_key(value: str | None) -> bool:
    """配置的 API Key 是否可用：非空白，且不是示例里的占位值。
    不猜格式或长度——各上游 key 形状不同，多加校验只会误杀合法密钥。
    """
    if value is None:
        return False
    cleaned = value.strip()
    if not cleaned:
        return False
    return not _PLACEHOLDER_API_KEY_PATTERN.search(cleaned)


# 只有文件名不依赖 APP_ENV 的文件能参与判定环境名：读 .env.{env} 来选它会形成循环依赖。
_ENV_NAME_SOURCES = (".env.local", ".env")


def _read_app_env_from_file(path: Path) -> str | None:
    """从单个 dotenv 文件读取 APP_ENV；文件不存在或未设置时返回 None。"""
    if not path.is_file():
        return None
    value = dotenv_values(path).get("APP_ENV")
    if value is None or not value.strip():
        return None
    return value.strip().lower()


def resolve_app_env(base_dir: Path = BASE_DIR) -> str:
    """确定当前运行环境名，优先级：系统环境变量 > .env.local > .env > "development"。
    必须在 pydantic-settings 加载任何 dotenv 之前就知道该加载谁，否则 .env 里的 APP_ENV 会被静默忽略。
    """
    from_process = os.getenv("APP_ENV")
    if from_process and from_process.strip():
        return from_process.strip().lower()

    for name in _ENV_NAME_SOURCES:
        from_file = _read_app_env_from_file(base_dir / name)
        if from_file:
            return from_file

    return DEFAULT_APP_ENV


def get_env_files(base_dir: Path = BASE_DIR) -> tuple[Path, ...]:
    """按 APP_ENV 解析 dotenv 加载顺序（靠后者覆盖靠前者，系统环境变量始终最高）。
    .env > .env.local > .env.{APP_ENV} > .env.{APP_ENV}.local > APP_ENV 环境变量
    """
    env = resolve_app_env(base_dir)
    env_files: list[Path] = [
        base_dir / ".env",
        base_dir / ".env.local",
        base_dir / f".env.{env}",
        base_dir / f".env.{env}.local",
    ]
    return tuple(f for f in env_files if f.is_file())


#: 密钥目录（Docker/K8s 把 secret 挂到 `/run/secrets`）的环境变量名。
SECRETS_DIR_ENV = "SETTINGS_SECRETS_DIR"


def secrets_dir_from_env() -> str | None:
    """读取密钥目录路径；未设置或为空时返回 None。

    不默认指向 `/run/secrets`：目录不存在时 pydantic-settings 会每进程打一条 warning，
    本地开发会变成噪音。返回 None 才是「不启用该来源」。
    只能从**进程环境变量**设置，不能写进 `.env`：`secrets_dir` 在类定义时就求值，
    那时 dotenv 还没加载（与 `resolve_app_env` 同一个先有鸡还是先有蛋的问题）。
    """
    raw = (os.getenv(SECRETS_DIR_ENV) or "").strip()
    return raw or None


#: 单条沙箱命令的最长执行时间（秒），与 `app/services/sandbox/base.MAX_EXEC_TIMEOUT_S` 同值。
#: 复写一份而不是 import：`app.services.sandbox` 反过来 import 本模块，模块导入期会成环；
#: 一致性由 `tests/test_sandbox_lease.py` 锁住。
SANDBOX_EXEC_TIMEOUT_CEILING_SECONDS = 300

#: 空闲阈值在命令上限之外还要留的余量（秒），取回收循环的一轮间隔
#: （`app/services/sandbox/reaper.REAP_INTERVAL_SECONDS`）。余量小于一轮没有意义：
#: 回收判定与命令结束之间隔着一次扫描。
SANDBOX_IDLE_OVER_EXEC_TIMEOUT_SECONDS = 60


class Settings(BaseSettings):
    """全局应用配置"""

    app_env: str = Field(
        default=DEFAULT_APP_ENV,
        description=(
            "运行环境，只接受 development/production/staging/test（大小写与首尾空格会被归一化）。"
            "它决定额外加载哪个 .env.{env}，因此拼错时直接报错而不是静默回落。"
        ),
    )
    enable_api_docs: bool | None = Field(
        default=None,
        description=(
            "是否暴露 /docs、/redoc、/openapi.json。None=自动：production 关闭，其余环境开启；"
            "显式 true/false 可覆盖自动判断。"
        ),
    )
    litellm_api_base: str = Field(default="http://localhost:4000", description="LiteLLM Proxy API 基础地址")
    litellm_api_key: str | None = Field(default=None, description="LiteLLM API 密钥")
    model_name: str = Field(default="openai/gpt-4o", description="模型标识符（LiteLLM 路由格式）")
    fallback_model_name: str | None = Field(
        default=None,
        description=(
            "备用模型标识符（LiteLLM 路由格式）。主模型返回 5xx/429、超时或连接失败时"
            "自动切换一次；留空表示不启用。备用模型必须接受与主模型相同的调用参数"
            "（如 reasoning_effort 与上游超时），否则切换会以 400 失败。"
        ),
    )
    model_description_field: str = Field(
        default="magpie_label",
        description=(
            "上游模型条目里用作展示描述的字段名；缺失时回退为 'provider name'。"
            "做成配置项而不是常量，否则一个自称网关无关的模块会耦合到特定网关的字段名。"
        ),
    )
    model_snapshot_cache_seconds: float = Field(
        default=5.0,
        ge=0,
        description=(
            "启用模型行集合的进程内快照缓存 TTL（秒），默认 5 秒；0 表示关闭（每次解析都查库，"
            "恢复「禁用立刻生效」）。缓存只放在 `provider_repo.enabled_model_rows` 一层：管理端写入"
            "成功后只失效**本进程**的缓存，其他进程最迟在本 TTL 到期后才看到新集合——多实例部署下"
            "存在这段最终一致窗口，需要立刻全实例生效时设为 0。零启用行不进缓存（那时要靠 "
            "`registry_configured` 区分「未配置」与「全部停用」，且新管理员刚建的提供商不该被空缓存挡住）。"
        ),
    )
    assistant_name: str = Field(default="Bennett", description="助手名称")
    tavily_api_key: str | None = Field(default=None, description="Tavily 网页搜索 API Key")
    mcp_servers: str = Field(
        default="",
        description=(
            "MCP server 声明，分号分隔。每条形如 '名称=url:https://host/mcp' 或 "
            "'名称=stdio:/path/to/server arg1 arg2'。名称只能用字母/数字/下划线/短横线"
            "（它会变成工具名前缀，如 `filesystem__read_file`）。留空 = 不接任何 MCP server。"
            "写错的声明会让**启动失败**而不是静默跳过：声明出来的能力不能悄悄消失。"
        ),
    )
    mcp_tool_risk_levels: str = Field(
        default="",
        description=(
            "按 server 覆盖 MCP 工具的风险等级，分号分隔的 '名称=等级'（如 "
            "'demo=dangerous;files=safe_write'）。等级取值见 `app/runtime/tool_registry.py:RiskLevel`，"
            "缺省 safe_write。存在的理由：第三方 server 的破坏性由它自己决定，而审批闸门只在 "
            "SAFE_WRITE/DANGEROUS 上生效——把所有 MCP 工具一律当 safe_write 时，「自动执行」预设下"
            "它们会全部免审。写错的名字只告警（不影响启动），写错的等级按 dangerous 处理（未知即从严）。"
        ),
    )
    # ------------------------------------------------------------------
    # 沙箱：默认全关，没有节点池的部署不该凭空多出四个工具。
    # ------------------------------------------------------------------
    sandbox_enabled: bool = Field(
        default=False,
        description=(
            "是否装配沙箱工具。关闭时 `capabilities.sandbox=false`，模型看不到这四个工具，行为与之前完全一致。"
        ),
    )
    sandbox_provider: Literal["opensandbox"] = Field(
        default="opensandbox",
        description=("沙箱后端，取值 `opensandbox`：本地 Docker 运行时与生产 K8s+Firecracker 运行时共用同一套 API。"),
    )
    sandbox_template: str = Field(default="bennett-sandbox", description="沙箱模板/镜像名")
    sandbox_template_version: str = Field(
        default="0.1",
        description=(
            "模板版本。落库到租约上，让「用户当时跑在哪个版本」可查——模板升级后旧机器的行为不同，排查时必须能对上。"
        ),
    )
    sandbox_cpu: float = Field(default=2.0, gt=0, description="每台沙箱的 vCPU")
    sandbox_memory_mb: int = Field(default=4096, ge=256, description="每台沙箱的内存（MB）")
    sandbox_workdir: str = Field(default="/home/sandbox/workspace", description="沙箱内的工作目录")
    sandbox_idle_seconds: int = Field(
        default=600,
        ge=60,
        description=(
            "空闲回收：`max(心跳, 最近活动)` 超过它就销毁。心跳证明客户端还在，"
            "活动证明机器还在被用（用户关页面但 agent 还在跑长任务）。"
        ),
    )
    sandbox_hard_ttl_seconds: int = Field(
        default=14_400,
        ge=300,
        description=(
            "绝对上限（默认 4 小时）。只靠空闲回收的话，一个挂着不动的标签页可以永远占机。"
            "到点无论有没有心跳都销毁，产物照样先导出。"
        ),
    )
    sandbox_heartbeat_seconds: int = Field(
        default=30,
        ge=5,
        description="前端心跳间隔。心跳只写 Redis 的 TTL 键，不写数据库（写放大）。",
    )
    sandbox_max_per_user: int = Field(
        default=1,
        ge=1,
        description=(
            "每个用户同时活着的机器数。默认 1 = 一个用户跨会话共用同一台机器；"
            "调大只在「一人多环境」这种明确需求下有意义。这不是付费分级，是容量保护。"
        ),
    )
    sandbox_max_concurrent: int = Field(
        default=12,
        ge=1,
        description="全局并发上限（节点池容量）。超限返回 429，不静默排队。",
    )
    sandbox_egress: Literal["proxy", "open"] = Field(
        default="proxy",
        description=(
            "出站策略。生产默认 `proxy`（白名单代理）；`open` 只给本地/自用，"
            "启动时会打一条警告——把服务开放给多个用户时，自由联网等于把「上传件可能被外带」交给模型决定。"
        ),
    )
    sandbox_artifact_max_bytes: int = Field(
        default=200 * 1024 * 1024,
        description=(
            "销毁前导出产物的体积上限。超限只留文件清单：产物要保住，"
            "但不能让一次 `dd` 出来的 20GB 把对象存储和回收循环一起拖死。"
        ),
    )
    sandbox_artifact_retention_days: int = Field(
        default=0,
        ge=0,
        le=3650,
        description=(
            "沙箱产物在对象存储里的保留天数。**默认 0 = 不下发任何桶生命周期规则**，应用不修改既有桶策略"
            "（用外部托管桶的部署保持原样）；>0 时启动期（经 `ensure_bucket`，见 `app/services/storage/s3.py`）"
            "只对沙箱产物前缀（`S3_PREFIX/`，默认 `sandbox/`）设置一条过期规则，N 天后由对象存储删除该前缀下对象。"
            "规则绝不覆盖整桶：聊天附件在 `attachments/` 前缀下，整桶过期会删附件，属于事故级错误。"
            "上限 3650 天（10 年）只挡手滑写成天文数字。改值需重启：规则在进程启动后下发一次。"
        ),
    )
    sandbox_server_url: str | None = Field(
        default="http://127.0.0.1:8080",
        description=(
            "OpenSandbox server 地址（本地默认 8080；生产指向集群内的 ingress）。"
            "沙箱服务不可达时工具会回「执行环境暂不可用」，不影响对话其余部分。"
        ),
    )
    sandbox_server_api_key: str | None = Field(
        default=None,
        description=(
            "OpenSandbox server 的 API key。为空时服务端会要求显式确认“无鉴权”"
            "（OPENSANDBOX_INSECURE_SERVER=YES），生产必须配。"
        ),
    )
    metrics_enabled: bool = Field(
        default=False,
        description=(
            "是否暴露 /api/metrics（进程内指标，Prometheus 文本格式）。"
            "**默认关闭**：它不需要登录就能访问，多开一个端点就多一分侦察面，而多数部署"
            "并没有采集器。启用后建议同时把 /api/metrics 挡在内网或反代白名单后面。"
        ),
    )
    # ------------------------------------------------------------------
    # 日志。这三项原先由 `app/config/logging_setup.py` 直接读 `os.environ`，改进 `Settings` 是因为
    # 那个写法只看得见导出的环境变量：`.env` 里的值、`/run/secrets` 里的值、数据库里的覆盖值它都看不见，
    # 而这三处正是运维实际改配置的地方（症状是「改了 LOG_LEVEL 没反应」）。
    # ------------------------------------------------------------------
    log_level: Literal["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"] = Field(
        default="INFO",
        description=(
            "日志级别，只接受 CRITICAL/ERROR/WARNING/INFO/DEBUG（大小写不敏感）。"
            "配错退回 INFO 而不是启动失败：调级别是排障动作，不该反过来把服务挡在门外。"
            "DEBUG 下第三方库仍被压在 WARNING——它们会打印请求头，里面就是 Authorization 与 API Key。"
        ),
    )
    log_access: bool = Field(
        default=False,
        description=(
            "是否输出 uvicorn 的访问日志。默认关闭：SSE 长连接与前端轮询会让它变成噪音，"
            "真正要看的 WARNING 会被淹没。排查接口问题时再打开。"
        ),
    )
    log_json: bool = Field(
        default=False,
        description=(
            "日志是否输出为单行 JSON。默认 text（单行、人读友好）；JSON 让采集器按行切分时"
            "不会把 traceback 的栈帧与它所属的 request_id 分家。"
        ),
    )
    mcp_tool_timeout_seconds: float = Field(
        default=30.0,
        ge=1.0,
        le=600.0,
        description=(
            "单个 MCP 工具调用的默认超时（秒）。MCP server 可能做很重的事（跑查询、读大文件），"
            "所以比搜索宽；但必须有上限——没有上限时一个卡死的 server 会一直占着一个 SSE。"
        ),
    )
    cors_allowed_origins: str = Field(
        default="",
        description=(
            "逗号分隔的 CORS 允许来源；留空时开发环境回退本地前端端口，production 不回退"
            "（跨域部署必须显式配置）。设为 * 时允许任意源，但不能与凭据同开。"
            "* 只影响 CORS 响应头，**不**放开跨站请求守卫（见 csrf_allow_any_origin）。"
        ),
    )
    csrf_allow_any_origin: bool = Field(
        default=False,
        description=(
            "**危险开关**：允许任意 Origin 的 /api/* 状态变更请求通过跨站守卫，即关掉这层 CSRF 防护。"
            "默认关闭。CORS_ALLOWED_ORIGINS=* 只决定 CORS 响应头，不再连带放行写请求——"
            "否则配了 * 的部署里，跨站顶层表单 POST 能把受害者静默登入攻击者账号（M-01）。"
            "只有确实需要任意浏览器来源写请求时才显式打开。"
        ),
    )
    cors_allow_credentials: bool = Field(
        default=False,
        description=(
            "CORS 是否允许浏览器携带凭据（cookie）。设为 true 时 cors_allowed_origins 不能含 *"
            "（浏览器会直接拒绝该组合），且跨站 cookie 需要 SameSite=None + Secure。"
        ),
    )
    chat_rate_limit_per_minute: int = Field(
        default=30,
        ge=0,
        description="单个**账号**每分钟可发起的对话/标题请求数；0 表示不限流。",
    )
    usage_monthly_token_budget_per_user: int = Field(
        default=0,
        ge=0,
        description=(
            "单个用户每个自然月（UTC，与用量账本 `month_range` 同一窗口）允许消耗的 token 总量上限，"
            "口径是账本的 `prompt_tokens + completion_tokens`（计费口径的 prompt，不是单轮快照的 "
            "`context_tokens`）。`cache_read_tokens` 是 prompt 的子集，不重复计入。"
            "0 表示不限制（默认，行为与未启用预算时一致）。全局一个数，不按角色分级；"
            "`superadmin` 豁免拦截（运营账号需要始终可用）。只在用户对话入口、下一轮开始前检查："
            "在飞的一轮可能把当月用量冲过预算，不做流中途掐断，标题生成等内部模型调用也不拦。"
        ),
    )
    chat_background_runs_enabled: bool = Field(
        default=False,
        description=(
            "后台 run 灰度开关（设计 `docs/design/background-runs.md` §4.1/§8 一期）："
            "**默认关**——关时对话主链路（`POST /api/chat` 同步流、审批两段式、断开终止）逐字不变，"
            "新端点 `/api/chat/runs*` 一律 404。打开后生成与 HTTP 解耦：`POST /api/chat` 改为建 run 并起"
            "detached 任务，客户端断开不再终止本轮，事件落 Redis List 并可经续看端点回放。先灰度观察"
            "executor 生命周期、事件体积与单例约束，再考虑默认打开。"
        ),
    )
    chat_server_history_enabled: bool = Field(
        default=False,
        description=(
            "服务端历史重建灰度开关（设计 `docs/design/architecture-review-2026-12.md` §4.3 一期）："
            "**默认关**——关时 `ChatRequest.sync_head` 被忽略，历史仍由客户端回放的 `messages` 提供，"
            "行为逐字不变。打开且请求带 `sync_head`、其值与该用户在服务端的同步 head（`sync_counter.version`，"
            "pull 游标的数字部分，用户级水位）相等、且当前会话在服务端存在并归当前用户时，"
            "服务端按 `(conversation_id, seq)` 从 sync 副本重建历史（当前这轮未同步的提示词除外，见"
            "`app/services/server_history.py` 的尾部规则）；任何不一致都回落回放。先灰度观察重建与回放的"
            "转换一致性、回落率与附件解析口径，再考虑默认打开：一期仍要求客户端在请求体里带回放"
            "（回落路径与兼容校验都需要它），所以带宽收益尚未兑现。"
        ),
    )
    chat_background_run_max_seconds: int = Field(
        default=3600,
        ge=60,
        description=(
            "单个后台 run 的总时限（秒），启动时写入 `chat_run.deadline_at` 后不再放宽（只会被沙箱硬 TTL 收窄，"
            "见设计 §5.2 双 cap）。默认值 3600 是设计建议值（§5.2/§10 Q1 未决：仓库没有每轮耗时分布数据，"
            "校准靠二期指标，改这里即可不动结构）；它约等于现行同步流 600s 预算的 6 倍。"
        ),
    )
    chat_background_run_event_retention_seconds: int = Field(
        default=86400,
        ge=60,
        description=(
            "后台 run 事件日志（Redis List）在 run 终态后的保留秒数，默认 24h（设计 §3.3/§10 Q5 未决数值）。"
            "这就是事件原文（含工具参数 JSON）在服务端的存活期——事件面只对 run 主人开放、绝不进日志（设计 §9）；"
            "调大保留期等于同步放大这段隐私窗。活跃期间键的 TTL 由 executor 每次 append 顺带续到"
            "「deadline + 本保留期」，到期由 Redis 自然删除，不需要 GC 循环。"
        ),
    )
    chat_background_run_max_events: int = Field(
        default=100_000,
        ge=1000,
        description=(
            "单个 run 的事件条数上限（设计 §3.3/§10 Q5 未决数值，一期先给明确策略）：seq 等于 List 下标 +1，"
            "截断头部会整体挪动下标、破坏游标语义，所以**超限不截断、整 run 判失败**"
            "（`error_code=event_log_full`）。真实长回答的分片密度未测，二期按指标校准。"
        ),
    )
    chat_background_run_max_followers: int = Field(
        default=3,
        ge=1,
        description=(
            "单个 run 同时允许的续看（events SSE）连接数，默认 3（设计 §5.1 建议值/§10 Q5 未决数值）。"
            "跟随连接不占在途流名额，但无限开连接能吃连接池；超限回 429。仅统计续看端点，"
            "`POST /api/chat` 的初始观看流不计入。"
        ),
    )
    auth_rate_limit_per_minute: int = Field(
        default=10,
        ge=0,
        description=("单个**来源 IP** 每分钟可发起的登录/注册请求数；0 表示不限流。挡的是密码暴力破解与批量注册。"),
    )
    account_login_failure_limit_per_hour: int = Field(
        default=20,
        ge=0,
        description=(
            "单个**账号**每小时允许的登录失败次数；0 表示不限制。按 IP 的桶换个出口就能绕过，"
            "分布式凭据填充只能按账号拦（ASVS 2.2.1 的上限是每小时 100 次，这里更严）。"
            "计数只在失败分支累加；打满后该账号的后续尝试在验密前就被拒（正确密码同样被挡）。"
        ),
    )
    registration_enabled: bool = Field(
        default=True,
        description=(
            "是否允许公开注册。默认开启（开箱即用）；私有/内部部署建议设为 false，"
            "并用 scripts/seed_admin.py 建号，避免任何人批量注册 + 绕过按账号限流。"
            "**生产环境（production/staging）保持 true 会在启动时打一条告警**：本服务用的是"
            "服务端统一配置的模型 key，公开注册等于「任何人都能注册一个账号、直接用你的模型额度烧钱」"
            "（还能绕过按账号限流）。默认值刻意不改，以免破坏现有部署的预期行为。"
        ),
    )
    change_password_rate_limit_per_minute: int = Field(
        default=5,
        ge=0,
        description=(
            "单个**账号**每分钟可发起的改密请求数；0 表示不限流。改密要验证当前密码，"
            "每次验证是约 65ms 的 Argon2 计算：不限流时任意注册用户都能用它打满 CPU，"
            "被盗会话也能借此高速爆破当前密码（绕过登录端点的 IP 限流）。"
        ),
    )
    trusted_proxy_headers: str = Field(
        default="",
        description=(
            "逗号分隔的受信任反向代理 IP 标头列表（如 'X-Forwarded-For,X-Real-IP'）。"
            "仅当部署在受信反向代理之后时配置；**必须同时配置 TRUSTED_PROXY_IPS**，"
            "否则标头不会被采信（避免直连客户端伪造 XFF 绕过限流）。"
        ),
    )
    trusted_proxy_ips: str = Field(
        default="",
        description=(
            "受信反向代理的 IP/CIDR 列表（逗号分隔，如 '10.0.0.0/8,127.0.0.1/32'）。"
            "只有直连对端落在这些网段内时才读 TRUSTED_PROXY_HEADERS，并从右往左跳过"
            "受信代理地址、取第一个非代理地址作为客户端 IP。为空时一律使用 direct host。"
        ),
    )
    rate_limit_backend: Literal["redis", "memory"] = Field(
        default="redis",
        description=(
            "限流计数存储：redis = 跨进程/多实例的共享配额（生产默认）；"
            "memory = 进程内（单 worker 够用，测试更快）。"
            "redis 不可用时自动降级为进程内计数并在日志里报警——可用性优先，"
            "但降级期间的配额是乘以实例数的，这一点必须在告警里说清。"
        ),
    )
    rate_limit_on_redis_error: Literal["local_fallback", "fail_closed", "fail_open"] = Field(
        default="local_fallback",
        description=(
            "Redis 限流不可用时的处置："
            "local_fallback = 退到进程内计数（配额乘以实例数，但仍然有约束，默认）；"
            "fail_closed = 一律 429（可用性换确定性，需 Redis 自身高可用）；"
            "fail_open = 一律放行（仅当限流是纯优化时合理）。"
            "三种都会告警并计入 redis_unavailable_total，静默降级是不允许的。"
        ),
    )
    model_upstream_timeout: float = Field(
        default=120.0,
        ge=0,
        description=(
            "上游模型调用的**空闲**超时（秒）：多久没收到数据就放弃。不是总时长，"
            "因此不会提前掉长长的流式输出。0 表示不限制。"
        ),
    )
    max_request_body_bytes: int = Field(
        default=32 * 1024 * 1024,
        ge=1024,
        description=(
            "单个 HTTP 请求体的硬上限（字节）。没有这一道时，任意已登录用户（注册开放）"
            "都能用超大 body 把进程内存打满：Starlette/uvicorn 默认不限制请求体，"
            "而同步接口的单条 payload 校验发生在 JSON **完整解析之后**。超限返回 413，"
            "且不会把 body 读进内存。反向代理上建议再配一层更小的值。"
        ),
    )

    # ------------------------------------------------------------------
    # 权限上限（operator 层）
    # ------------------------------------------------------------------
    permission_ceiling: str = Field(
        default="read,write,network,external",
        description=(
            "本部署允许授予的权限上限，逗号分隔。默认 'read,write,network,external'：保留沙箱读写与"
            "联网，但 `execute`（跑命令）/ `manage`（重置执行环境）/ `dangerous`（不可恢复操作不再"
            "逐次询问）默认不可由客户端声明，只能由 operator 显式写进来。"
            "客户端在请求体里声明的 `permissions` 会与它求交集：同一个源里的脚本与用户在服务端"
            "眼里是同一个 cookie，所以「用户意图」不能由客户端证明，只能由这条用户改不动的策略兜底。"
            "**留空不是「全部允许」**：空串/全空白会退到最小集合 read+network；要放开全部必须把七个"
            "键逐个写出来——一条被误删的配置不应该悄悄变成「客户想声明什么就授予什么」。"
        ),
    )
    approval_token_ttl_seconds: int = Field(
        default=900,
        ge=60,
        description=(
            "审批回执（`approval_token`）的有效期（秒），默认 15 分钟，下限 60。"
            "回执是**一次性**凭据：每次续跑都会在 Redis 里占掉它的 `jti`，所以这个值决定的是"
            "「用户挂了审批卡多久之内回来还有效」，不是「多久之内可以重复执行」。"
            "调大 = 用户离开更久也不用重批，但旧回执的可重放窗口同步变长（审批卡上可能是一个"
            "几小时前的命令）；调小 = 更安全，代价是开会回来点「批准」会收到「请重新审批」。"
            "校验侧另有 60 秒时钟偏移容忍（`approval_token.CLOCK_SKEW_SECONDS`），不占这个预算。"
        ),
    )

    # ------------------------------------------------------------------
    # 上下文窗口预算
    # ------------------------------------------------------------------
    context_guard_mode: Literal["off", "reject", "compact"] = Field(
        default="compact",
        description=(
            "历史超出模型上下文窗口时的处置："
            "off = 不判定（一律放行）；"
            "compact = 先压缩（截断超长单条 → 折叠早期轮次成摘要），压完仍超才拒绝；"
            "reject = 直接拒绝本轮并告知用户。"
            "窗口取自网关的 context_window，网关没报时一律放行。"
            "默认 compact：reject 会把用户的路走死（他的消息已落库，下一轮只会更长），"
            "而绝大多数超限里占窗口的是可以压掉的历史工具结果与旧轮次。"
        ),
    )
    context_reserve_tokens: int = Field(
        default=8192,
        ge=0,
        description=(
            "预留 token 数（留给模型写回复的空间），在网关没报 max_output_tokens 时生效；"
            "报了就用上游声明的值。两种取值都会被压在 context_window 的一半以内，"
            "避免窗口小的模型被预留吃光预算。"
        ),
    )
    context_safety_ratio: float = Field(
        default=0.9,
        gt=0,
        le=1,
        description=(
            "预算的安全系数：可用上限 = (窗口 - 预留 - 固定开销) × 本值。token 数是估算值"
            "（无分词器依赖，见 app/services/token_budget.py），留一成余量避免贴着上限判断。"
        ),
    )
    context_compact_keep_recent_turns: int = Field(
        default=4,
        ge=1,
        description=(
            "压缩时保留最近多少**轮**问答原文（一轮 = user + assistant 两条）。"
            "更早的部分被折叠成摘要。调大 = 细节保留更多、能压出的空间更少；"
            "调小 = 省更多窗口、但模型更容易忘记刚才说过的事。"
            "压缩只在超预算时才发生，正常长度的会话不受影响。"
        ),
    )
    context_compact_message_max_chars: int = Field(
        default=4_000,
        ge=500,
        description=(
            "压缩第一级（截断超长单条）的单条字符上限：保留首尾、中间打省略标记。"
            "只作用于本轮问题之外的旧消息——截断最后一条等于替用户改问题。"
            "取 4000 是因为超过它的单条几乎都是粘贴的日志/代码，而它们的两端才是结论。"
        ),
    )

    # ------------------------------------------------------------------
    # 数据库与认证
    # ------------------------------------------------------------------
    database_url: str = Field(
        default="postgresql+asyncpg://bennett:bennett@127.0.0.1:5432/bennett",
        description=(
            "SQLAlchemy 异步连接串，必须是 `postgresql+asyncpg://`。本地依赖库由 `docker compose up -d postgres` 提供。"
        ),
    )
    database_pool_size: int = Field(
        default=10,
        ge=1,
        description=(
            "连接池常驻连接数。每个 uvicorn worker 各有一份，**总连接数 = pool_size + "
            "max_overflow 再乘以 worker 数**，必须小于 Postgres 的 max_connections"
            "（默认 100）：4 个 worker × (10+10) 正好打满，是「一扩容就全站 500」的经典成因。"
        ),
    )
    database_max_overflow: int = Field(
        default=10,
        ge=0,
        description="池满之后允许临时新建的连接数；超出后请求等待 pool_timeout 再报错。",
    )
    database_connect_timeout: float = Field(
        default=5.0,
        gt=0,
        description=(
            "建连超时（秒）。asyncpg 默认 60 秒：数据库不可达时，一个请求会挂一分钟看不出原因，"
            "然后才报一个跟“数据库没起来”毫无关系的 `TimeoutError`。"
        ),
    )
    database_pool_timeout: float = Field(
        default=10.0,
        gt=0,
        description=(
            "等空闲连接的最长秒数。**必须明显小于客户端/反代的超时**："
            "等 30s 再报错时，用户侧的连接早就断了，日志里只剩一堆无意义的 500。"
        ),
    )
    database_pool_recycle: int = Field(
        default=1800,
        ge=0,
        description=(
            "连接的最长存活秒数（0=不回收）。Postgres 侧或中间的连接代理（pgbouncer/云"
            "负载均衡）会单方面掐掉空闲连接，回收周期必须短于那个静默超时。"
        ),
    )
    database_statement_timeout_ms: int = Field(
        default=30_000,
        ge=0,
        description=(
            "服务端语句超时（毫秒，0=不限制），随连接下发。应用层超时只能放弃等待、"
            "**请求仍在数据库里跑着**；服务端超时才会真正取消它，避免一条烂查询把连接池耗干。"
        ),
    )
    database_pool_mode: Literal["pool", "null"] = Field(
        default="pool",
        description=(
            "连接池策略。`pool` = 常驻连接池（服务进程）；`null` = 每次取用都新建连接。"
            "`null` 用于两种场景：①短命进程（迁移/脚本），省掉池的初始化与回收；"
            "②测试里的同步 `TestClient`——它在**另一个线程的事件循环**里执行请求，"
            "而池里的 asyncpg 连接绑定在创建它的事件循环上，跨循环复用会抛"
            "`Future attached to a different loop`，报错点与真正原因毫无关系。"
        ),
    )
    database_apply_schema: bool = Field(
        default=True,
        description=(
            "启动时执行 sql/init.sql 建表。脚本整段幂等，可重复执行，多实例并发启动也安全。"
            "设 false 则跳过（本地想在旧结构上调试时用），代价是结构可能与代码不符。"
        ),
    )
    # ------------------------------------------------------------------
    # Redis（限流计数 / 业务缓存 / 会话热缓存）
    # ------------------------------------------------------------------
    redis_url: str = Field(
        default="redis://127.0.0.1:6379/0",
        description=(
            "Redis 连接串。**Redis 不是可用性单点**：每一处使用都有明确的降级路径（限流退化为"
            "进程内计数、缓存 miss、会话回源数据库），但这些降级必须能在日志与就绪探针里看到，"
            "否则“限流悄悄失效”会变成一个没人知道的漏洞。"
        ),
    )
    redis_key_prefix: str = Field(
        default="bennett",
        description=(
            "所有键的公共前缀。多套部署共用一个 Redis 实例时必须各不相同——"
            "否则开发环境的 flush 或键名冲突会直接干掉生产的会话缓存。"
        ),
    )
    redis_connect_timeout: float = Field(
        default=2.0,
        gt=0,
        description=(
            "建连超时（秒）。必须短：Redis 不可达时每个请求都要白等这么久，而它只是限流/缓存，不该拖垮对话主链路。"
        ),
    )
    redis_socket_timeout: float = Field(
        default=1.0,
        gt=0,
        description="单次命令的读写超时（秒）。与上面同理：宁可降级，不要挂住。",
    )
    redis_max_connections: int = Field(
        default=50,
        ge=1,
        description=(
            "连接池上限。每个 uvicorn worker（以及 worker 进程）各自一份："
            "总连接数 = 本值 × 进程数，必须小于 Redis 的 `maxclients`（默认 10000，通常不是瓶颈）。"
        ),
    )
    redis_session_cache_enabled: bool = Field(
        default=True,
        description=(
            "是否用 Redis 加速会话 token → 用户的解析。**数据库仍是权威来源**："
            "Redis 只是 cache-aside，删会话时两边都删。这样 Redis 重启不会把所有人踢下线，"
            "而即时登出/改密失效依然成立（见 app/db.py 的 CachedAccessTokenDatabase）。"
        ),
    )
    redis_session_cache_ttl_seconds: int = Field(
        default=60,
        ge=1,
        description=(
            "会话缓存的最长存活秒数（同时不得超过会话剩余寿命）。刻意远小于 30 天的会话期："
            "把「撤销未及时传播」（进程崩溃、网络分区、缓存删除失败）的窗口压到一分钟，"
            "代价只是每分钟多一次主键查询。"
        ),
    )
    search_cache_backend: Literal["redis", "memory"] = Field(
        default="redis",
        description=(
            "Tavily 搜索缓存的存放位置。redis = 同实例多 worker 共享（命中率更高，也更省配额）；"
            "memory = 进程内 LRU（Redis 不可用时的降级形态，不会报错）。"
        ),
    )
    readiness_required_dependencies: str = Field(
        default="database",
        description=(
            "就绪探针里**必须可用**的依赖（逗号分隔，可选 database/redis/storage）。"
            "默认只有数据库：它挂了服务真的不能干活；而 Redis 挂了只会降级（限流变进程内、"
            "会话回源库），对象存储挂了只影响上传。把这些也列为必需会让一次可恢复的抖动"
            "把所有实例一起摘出负载均衡，把降级变成全站故障。"
        ),
    )

    # ------------------------------------------------------------------
    # 聊天附件（输入框里的图片与文本文件）
    # ------------------------------------------------------------------
    attachment_max_bytes: int = Field(
        default=10 * 1024 * 1024,
        ge=1024,
        le=32 * 1024 * 1024,
        description=(
            "单张图片附件的字节上限。10MB 覆盖手机原图，同时让「一次请求带 6 张」"
            "落在 32MB 请求体上限与上游图片大小限制之内。"
        ),
    )
    attachment_max_text_bytes: int = Field(
        default=256 * 1024,
        ge=1024,
        le=2 * 1024 * 1024,
        description=(
            "单个文本附件的字节上限。文本会被内联进 prompt，2MB 的中文就是约 70 万 token，"
            "远超任何模型的窗口；256KB 已能覆盖绝大多数日志/代码片段。"
        ),
    )
    attachment_max_per_message: int = Field(
        default=6,
        ge=1,
        le=20,
        description="单条消息最多携带的附件数。逐条限制挡不住总量，请求级上限见下一条。",
    )
    attachment_max_per_request: int = Field(
        default=24,
        ge=1,
        le=100,
        description=(
            "整份回放历史里最多解析的附件数。历史由客户端全量回放，只限单条时，"
            "25 条消息各带 6 张图就能让一次请求读上百个对象。"
        ),
    )
    attachment_rate_limit_per_minute: int = Field(
        default=30,
        ge=0,
        description=(
            "每用户每分钟的附件上传次数上限，0 表示不限制。上传会写对象存储与数据库，"
            "没有这一道时一次脚本循环就能把桶刷满配额；与对话限流分开计数。"
        ),
    )
    attachment_max_request_bytes: int = Field(
        default=40 * 1024 * 1024,
        ge=1024 * 1024,
        le=256 * 1024 * 1024,
        description=(
            "一次聊天请求最多读取的附件总字节（默认 40MB）。附件在服务端是一次性读进内存"
            "再转给模型的，24 张 10MB 图片就是 240MB；没有这道上限，一条历史就能把进程打爆。"
        ),
    )
    attachment_max_text_total_bytes: int = Field(
        default=256 * 1024,
        ge=1024,
        le=2 * 1024 * 1024,
        description=(
            "一次聊天请求最多内联的文本附件总字节（默认 256KB）。文本不像图片可以降采样："
            "256KB 中文约 8.5 万 token，再大就会把 128k 窗口的会话直接顶穿。"
        ),
    )
    attachment_max_total_bytes_per_user: int = Field(
        default=200 * 1024 * 1024,
        ge=10 * 1024 * 1024,
        description=(
            "每个用户可占用的附件总字节数（默认 200MB）。没有这道配额时，任何登录用户都能"
            "用无限上传把桶和账单填满；配额只统计元数据，孤儿会在回收后自动释放。"
        ),
    )
    attachment_max_files_per_user: int = Field(
        default=500,
        ge=10,
        le=100000,
        description="每个用户最多保留的附件条数。防「一堆 1KB 小文件」把行数刷爆。",
    )
    attachment_orphan_retention_hours: int = Field(
        default=24,
        ge=1,
        le=720,
        description=(
            "从未被聊天请求引用过的附件保留多少小时。上传成功但发送失败（断网、关页面、"
            "请求被拒）会留下孤儿对象；它们没有任何界面能删，只能由回收循环清理。"
        ),
    )

    # ------------------------------------------------------------------
    # 对象存储（S3 / RustFS）：上传文件的原件
    # ------------------------------------------------------------------
    s3_endpoint_url: str = Field(
        default="",
        description=(
            "S3 API 地址，如 `http://127.0.0.1:9000`（RustFS / MinIO）。"
            "留空则用 boto3 的默认 AWS 端点——仅在真的用 AWS S3 时成立。"
        ),
    )
    s3_region: str = Field(
        default="us-east-1",
        description=(
            "签名 region。RustFS 默认 `us-east-1`；与真实桶所在 region 不一致时"
            "会被拒绝为 `AuthorizationHeaderMalformed`，而错误信息不会告诉你改哪个配置。"
        ),
    )
    s3_access_key: str = Field(default="", description="S3 / RustFS 的 access key（与 secret 成对出现）。")
    s3_secret_key: str = Field(
        default="",
        description="S3 / RustFS 的 secret key。**生产必须由密钥管理注入**，不写进镜像或 compose 文件。",
    )
    s3_bucket: str = Field(
        default="bennett-artifacts",
        description=(
            "沙箱产物（销毁前导出的 workspace 归档）的桶。桶名全局唯一（跨账号），"
            "且必须是小写 DNS 兼容名——带下划线或大写会在建桶时被 S3 直接拒绝。"
        ),
    )
    s3_prefix: str = Field(
        default="sandbox",
        description=(
            "桶内键前缀。**只用固定前缀 + 服务端生成的 ID 拼键，绝不拼接用户提供的文件名**："
            "文件名里的 `../`、控制字符或超长中文会在对象键里变成另一层注入面。"
        ),
    )
    s3_use_path_style: bool = Field(
        default=True,
        description=(
            "是否用 path-style 寻址（`endpoint/bucket/key`）。RustFS / MinIO / 大多数自建"
            "S3 网关**只支持 path-style**；AWS 官方 S3 建议关掉（virtual-hosted 走 TLS 证书通配）。"
        ),
    )
    s3_create_bucket: bool = Field(
        default=True,
        description=(
            "启动时确保桶存在（幂等）。开发环境省一步手工操作；生产建议关掉，"
            "由 IaC 建桶并单独授予 `s3:PutObject` 等最小权限，而不是给应用 `s3:CreateBucket`。"
        ),
    )
    s3_presign_expiry_seconds: int = Field(
        default=300,
        ge=30,
        le=3600,
        description=(
            "下载产物（以及产物清单）的预签名 URL 有效期（秒）。默认 5 分钟：链接会被浏览器历史/日志/"
            "团队群聊留存，有效期过长等于把私有对象变成半公开。"
        ),
    )
    s3_connect_timeout: float = Field(default=3.0, gt=0, description="S3 建连超时（秒）。")
    s3_read_timeout: float = Field(
        default=60.0,
        gt=0,
        description="S3 读写超时（秒）。比对话上游宽松：上传几十 MB 文件是正常操作，不是故障。",
    )

    # ------------------------------------------------------------------
    # 认证凭证与出站安全
    # ------------------------------------------------------------------
    auth_secret: str = Field(
        default=DEFAULT_AUTH_SECRET,
        description=(
            "重置密码/邮箱验证令牌的签名密钥，同时用于**加密数据库里的提供商 API Key**。"
            "生产必须替换为 ≥32 字符的强随机串；**更换它会让已加密的 API Key 无法解密**，"
            "需要在管理后台重新填写（旧明文行不受影响，仍按原样读取）。"
        ),
    )
    provider_key_secret: str | None = Field(
        default=None,
        description=(
            "加密数据库里提供商 API Key 的密钥；不设则回退 AUTH_SECRET（向后兼容，旧部署无需改配置）。"
            "**建议独立设置**：两者轮换周期与泄露后果完全不同——签名密钥泄露要立刻换，"
            "而换 AUTH_SECRET 会让全部已加密的 API Key 解不开；反过来为了保住密文而拖着不换签名密钥，"
            "重置密码令牌就能被伪造。更换本字段的流程见 `scripts/rotate_provider_keys.py`："
            "新值写这里、旧值写 PROVIDER_KEY_SECRET_PREVIOUS，重启后跑脚本重加密，再删掉旧值。"
        ),
    )
    provider_key_secret_previous: str | None = Field(
        default=None,
        description=(
            "上一把提供商 API Key 加密密钥：只在轮换期间设置，`secret_box` 用它解密**新密钥写出来之前**"
            "的旧密文（`MultiFernet` 依次尝试新→旧）。空表示不保留。"
            "它是一把仍在生效的解密凭据，重加密完成（`scripts/rotate_provider_keys.py --apply`）后必须删掉，"
            "否则泄露的旧密钥一直能解开库里的密文。"
        ),
    )
    auth_cookie_name: str = Field(default="bennett_session", description="会话 cookie 名。")
    auth_cookie_secure: bool = Field(
        default=False,
        description=(
            "cookie 是否只走 HTTPS。**本地 http 调试必须保持 false**，否则浏览器"
            "不会回传 cookie，表现为「登录成功了但下一个请求又是未登录」；"
            "生产（HTTPS）必须设为 true。"
        ),
    )
    auth_cookie_samesite: Literal["lax", "strict", "none"] | None = Field(
        default=None,
        description=(
            "会话 cookie 的 SameSite。None=自动：cors_allow_credentials=true 时取 none"
            "（跨站部署下 lax 的 cookie 根本不会被浏览器回传），否则取 lax。"
            "取值 none 必须同时满足 auth_cookie_secure=true——浏览器会直接丢弃"
            "「SameSite=None 但没有 Secure」的 cookie，表现为「登录接口 204 但下一个请求 401」。"
        ),
    )
    session_lifetime_seconds: int = Field(
        default=30 * 24 * 60 * 60,
        ge=60,
        description=(
            "登录态有效期（秒），默认 30 天，下限 60：0 会让 fastapi-users 认为「不设过期」"
            "（服务端永不过期），而 cookie Max-Age=0 又会立即删除 cookie，语义互相矛盾。"
        ),
    )
    auth_step_up_ttl_seconds: int = Field(
        default=300,
        ge=1,
        description=(
            "step-up 再认证 grant 的有效期（秒），默认 300（5 分钟）。成功调用 "
            "`POST /api/auth/step-up` 后服务端在 Redis 写 `<redis_key_prefix>:stepup:<user_id>`（值 `1`，"
            "TTL 为本值）；聊天链路每轮开始求交时凭它才保留 `execute` / `manage` / `dangerous` 三个高权限键，"
            "无 grant 时这三键按未授予处理。它只是「近期重新输过密码」的信号：不替代登录会话、不签发新 cookie，"
            "也不能突破 `PERMISSION_CEILING`。这是启动期常量（环境变量 + 重启生效），刻意不进系统配置运行期目录"
            "——与同类的 `APPROVAL_TOKEN_TTL_SECONDS` 一样，短时凭据的窗口不做在线可调。"
        ),
    )
    auth_mfa_token_ttl_seconds: int = Field(
        default=300,
        ge=1,
        description=(
            "登录第二步（TOTP 两步验证）半程令牌的有效期（秒），默认 300（5 分钟）。"
            "密码验证通过但账号已启用 TOTP 时，登录端点不发会话 cookie，只回一条 "
            "`AUTH_SECRET` 签名的短期 JWT（`aud=bennett:mfa-login`，只回答「密码这一步刚通过」），"
            "客户端凭它 + 六位验证码调 `POST /api/auth/mfa/verify` 才换得真正的会话 cookie。"
            "它与 step-up grant 完全不同：没有登录态时才存在，绝不进 cookie、绝不写 Redis grant。"
            "调大只是让用户输验证码的窗口更宽，同时放大令牌可被重放的窗口。"
            "启动期常量（环境变量 + 重启生效），与 `AUTH_STEP_UP_TTL_SECONDS` 同口径，不进系统配置运行期目录。"
        ),
    )
    provider_block_private_targets: bool = Field(
        default=False,
        description=(
            "提供商出站目标是否必须为公网地址（环回/私有/保留段一律拒绝）。默认关闭："
            "本机 LiteLLM 网关与自建 vLLM 常在同一台机器或内网，开启会把文档里最主要的"
            "用法拦掉。无论开关如何，链路本地/未指定/组播地址（含云厂商元数据服务）"
            "永远被拒绝。仅在服务对外暴露、需要把「管理员填错地址」的风险压到最低时开启。"
        ),
    )
    bootstrap_provider_from_env: bool = Field(
        default=True,
        description=(
            "首次启动（全新库）时是否用 LITELLM_API_BASE / MODEL_NAME 创建一条「默认网关」"
            "提供商。关闭后管理后台从空白开始配置。首次引导或首次在后台创建提供商时会写入"
            "初始化标记，该标记写入后永不清除，因此**删光提供商后重启不会再次引导**——"
            "需要撤回配置后重新开始时，只能在管理后台手动重新添加；"
            "要临时停用某个提供商请设为「禁用」，而不是删除。"
        ),
    )

    # ------------------------------------------------------------------
    # 跨设备同步
    # ------------------------------------------------------------------
    sync_rate_limit_per_minute: int = Field(
        default=120,
        ge=0,
        description=(
            "单个**账号**每分钟可发起的同步请求数（push + pull 共用一个桶）；0 表示不限流。"
            "单独一个桶，不扰动对话配额：对话消耗上游额度，同步不消耗。"
        ),
    )
    sync_push_max_rows: int = Field(
        default=200,
        ge=1,
        le=2000,
        description="单次 push 最多携带的行数（会话 + 消息合计）。客户端按此分批。",
    )
    sync_pull_max_rows: int = Field(
        default=500,
        ge=1,
        le=5000,
        description=(
            "单次 pull 每个数据流（会话 / 消息）最多返回的行数。注意这不是总量："
            "游标只有在两路都拉完时才前进，所以分页会在下一次 pull 继续。"
        ),
    )
    sync_pull_max_bytes: int = Field(
        default=8 * 1024 * 1024,
        ge=1024,
        description=(
            "单次 pull 响应里消息 payload 的累计上限（字节）。只卡行数挡不住大响应："
            "500 行 × 256 KB 最坏是 128 MB，一次就能把服务端序列化与浏览器主线程一起拖死。"
        ),
    )
    sync_payload_max_bytes: int = Field(
        default=256 * 1024,
        ge=1024,
        description=(
            "单条消息 payload 序列化后的上限（字节）。前端把正文、思考链、工具调用与结果"
            "整包放在 payload 里，所以不能只卡正文字段；超限的行按行拒绝，不影响同批其余行。"
        ),
    )
    sync_max_conversations_per_user: int = Field(
        default=2000,
        ge=1,
        description=("单用户最多保留的**未删除**会话行数，防止把服务端当无限存储桶。"),
    )
    sync_max_messages_per_conversation: int = Field(
        default=5000,
        ge=1,
        description=("单个会话最多保留的消息行数，超出的新行按 quota_exceeded 拒绝。"),
    )
    sync_long_poll_seconds: float = Field(
        default=25.0,
        ge=0,
        le=120,
        description=(
            "pull 无变更时长轮询的挂起上限（秒），0 表示不挂起（立即返回）。"
            "挂起连接占用一个协程与一条 HTTP 连接，单进程部署下这个量级可以接受；"
            "多 worker 时需要用 SSE 或共享 pub/sub 才能正确唤醒。"
        ),
    )
    sync_tombstone_retention_days: int = Field(
        default=30,
        ge=0,
        description=(
            "同步墓碑（`conversation.deleted=true` 的行）的保留天数，**0 表示永不回收**。"
            "墓碑只是删除信号：超过保留期还没来同步的设备，服务端不再为它留着信号，而是让它的"
            "游标失效（410）后整库重拉——否则墓碑表会无界增长，每次全量重拉都要翻完所有历史墓碑。"
            "保留期要长于「一台设备可能连续离线的时间」，改动前先想清楚这一点。"
        ),
    )
    sync_tombstone_sweep_interval_seconds: float = Field(
        default=6 * 60 * 60,
        ge=0,
        description=(
            "墓碑回收循环的间隔（秒），默认 6 小时；0 表示只在启动时回收一次、不常驻循环。"
            "回收是一条 CTE（删行 + 推进 purged_before），成本与「已过期的墓碑数」成正比，"
            "与总行数无关，所以间隔不必更密。"
        ),
    )

    @field_validator("database_url")
    @classmethod
    def _require_postgres_driver(cls, value: str) -> str:
        """只接受 `postgresql+asyncpg://`。其他协议串在配置层直接拒绝，错误发生在进程启动而不是运行期。"""
        cleaned = value.strip()
        if not cleaned.startswith("postgresql+asyncpg://"):
            raise ValueError(
                f"DATABASE_URL 必须是 postgresql+asyncpg://…，收到 {cleaned.split('://')[0]}://…。"
                "本地可用 `docker compose up -d postgres`。"
            )
        return cleaned

    @field_validator("s3_bucket")
    @classmethod
    def _validate_bucket_name(cls, value: str) -> str:
        """桶名必须是 S3 兼容的小写 DNS 名：带大写/下划线的只在部分环境炸，所以启动时就检查。"""
        cleaned = value.strip()
        if not S3_BUCKET_PATTERN.match(cleaned):
            raise ValueError(
                f"S3_BUCKET={cleaned!r} 不是合法的桶名：只允许 3-63 位小写字母/数字/连字符/点，"
                "且不能以点或连字符开头结尾。"
            )
        return cleaned

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalise_app_env(cls, value: object) -> object:
        """归一化 APP_ENV 并拒绝白名单外的取值：`APP_ENV=Production` 会绕过 `== "production"` 守卫。
        归一化与校验都必须发生在赋值之前。
        """
        if not isinstance(value, str):
            return value
        normalised = value.strip().lower()
        if normalised not in ALLOWED_APP_ENVS:
            allowed = "、".join(sorted(ALLOWED_APP_ENVS))
            raise ValueError(
                f"APP_ENV 必须是 {allowed} 之一（当前值：{normalised!r}），拼错会导致 .env 文件静默不加载。"
            )
        return normalised

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalise_log_level(cls, value: object) -> object:
        """归一化日志级别，认不出的取值退回 INFO（判据就是 `logging_setup.parse_log_level`）。

        为什么不在这里报错：调级别是排障动作，手滑写成 `loud` 不该让整个服务起不来；
        为什么必须归一化：环境变量里写 `info` 是常态，而 `logging` 只认大写名字。
        """
        return parse_log_level(value if isinstance(value, str) else None)

    @model_validator(mode="after")
    def _sandbox_idle_must_outlast_a_command(self) -> "Settings":
        """空闲阈值必须盖过单条命令的上限：`last_activity` 只在命令**结束时**刷新，
        阈值比命令短时，回收循环会在命令跑到一半时把机器拆掉（工具随后只看到「机器不存在」）。
        """
        floor = SANDBOX_EXEC_TIMEOUT_CEILING_SECONDS + SANDBOX_IDLE_OVER_EXEC_TIMEOUT_SECONDS
        if self.sandbox_idle_seconds < floor:
            raise ValueError(
                f"SANDBOX_IDLE_SECONDS={self.sandbox_idle_seconds} 太小：单条命令最长 "
                f"{SANDBOX_EXEC_TIMEOUT_CEILING_SECONDS} 秒，而活动时间只在命令结束时刷新，"
                f"空闲阈值必须 ≥ {floor}（命令上限 + 一轮回收间隔），否则长命令会被回收循环拆掉机器。"
            )
        return self

    @model_validator(mode="after")
    def _reject_placeholder_secret_in_production(self) -> "Settings":
        """生产级环境用默认密钥等于没有密钥：任何人都能伪造重置密码令牌。
        选择启动即报错而不是打日志警告——警告会被忽略，而后果是任意账号可被接管。

        显式设置的 PROVIDER_KEY_SECRET 也按同一标准校验：它是 AES 密钥的来源，弱值等于
        库里的 API Key 可被离线爆破，而症状（没有任何报错、一切正常）比签名密钥更隐蔽。
        """
        if not is_production_like(self.app_env):
            return self
        if _is_weak_auth_secret(self.auth_secret):
            raise ValueError(
                "生产环境（production/staging）必须设置强随机 AUTH_SECRET：不能是默认/占位值，且至少 32 个字符。"
                "生成方式：python -c 'import secrets; print(secrets.token_urlsafe(48))'"
            )
        if self.provider_key_secret and _is_weak_auth_secret(self.provider_key_secret):
            raise ValueError(
                "生产环境的 PROVIDER_KEY_SECRET 不能是默认/占位值，且至少 32 个字符。"
                "不设该字段时会回退 AUTH_SECRET（也可接受）；生成方式："
                "python -c 'import secrets; print(secrets.token_urlsafe(48))'"
            )
        return self

    @model_validator(mode="after")
    def _warn_open_registration_in_production(self) -> "Settings":
        """生产级环境开放公开注册只告警、不报错。

        为什么不报错：`registration_enabled` 默认就是 True，改成启动失败等于让所有现存部署
        升级后直接起不来；而它也不像占位密钥那样「必然被接管」，有些部署确实靠公开注册获客。
        为什么不静默：本服务用服务端统一配置的模型 key，注册即可用——任何人都能用你的模型额度
        烧钱，还能绕过按账号限流。这条告警就是唯一的信号，所以文案必须把后果说白。

        只打一次：`Settings` 在测试与 `--reload` 里会被反复构造，每次一条就成了被过滤掉的噪声。
        """
        global _registration_warning_emitted
        if not is_production_like(self.app_env) or not self.registration_enabled:
            return self
        if _registration_warning_emitted:
            return self
        _registration_warning_emitted = True
        logger.warning(
            "生产环境（APP_ENV=%s）开放了公开注册（REGISTRATION_ENABLED=true）："
            "本服务用的是服务端统一配置的模型 key，任何人注册后都能直接消耗你的模型额度，"
            "也会绕过按账号限流。对外服务请设 REGISTRATION_ENABLED=false，"
            "并用 scripts/seed_admin.py 建号。",
            self.app_env,
        )
        return self

    @model_validator(mode="after")
    def _reject_insecure_cookie_in_production(self) -> "Settings":
        """生产级环境必须走 HTTPS cookie：明文 HTTP 下会话 token 可被链路上任意一跳直接截获。"""
        if is_production_like(self.app_env) and not self.auth_cookie_secure:
            raise ValueError(
                "生产环境（production/staging）必须设置 AUTH_COOKIE_SECURE=true，"
                "否则会话 cookie 会在明文 HTTP 上被截获。"
            )
        return self

    @model_validator(mode="after")
    def _validate_cookie_name_prefix(self) -> "Settings":
        """`__Host-` / `__Secure-` 前缀要求 Secure（`__Host-` 还要 Path=/ 且无 Domain），否则静默丢弃。
        失败表现是「登录 204、下一个请求 401」，所以名称与前缀属性一起在启动时校验。
        """
        name = self.auth_cookie_name
        if not COOKIE_NAME_PATTERN.match(name):
            raise ValueError(
                f"AUTH_COOKIE_NAME={name!r} 不是合法的 cookie 名：只允许字母、数字与 "
                "!#$%&'*+-.^_`|~，不能包含空格、分号、逗号或中文。"
            )
        if name.startswith("__Host-") and not self.auth_cookie_secure:
            raise ValueError(
                "AUTH_COOKIE_NAME 用了 `__Host-` 前缀，浏览器要求这类 cookie 必须带 Secure，"
                "否则会被直接丢弃（表现为「登录成功，但下一个请求 401」）。"
                "请同时设置 AUTH_COOKIE_SECURE=true，或改用不带前缀的名字。"
            )
        if name.startswith("__Secure-") and not self.auth_cookie_secure:
            raise ValueError(
                "AUTH_COOKIE_NAME 用了 `__Secure-` 前缀，浏览器要求这类 cookie 必须带 Secure，"
                "否则会被直接丢弃。请同时设置 AUTH_COOKIE_SECURE=true，或改用不带前缀的名字。"
            )
        return self

    def resolved_cookie_samesite(self) -> Literal["lax", "strict", "none"]:
        """实际生效的 SameSite：显式配置优先，否则凭据模式取 `none`、其余 `lax`。
        跨站 `fetch` 用 `lax` 不带 cookie，表现为「登录成功、下一个请求 401」。
        """
        if self.auth_cookie_samesite is not None:
            return self.auth_cookie_samesite
        return "none" if self.cors_allow_credentials else "lax"

    @model_validator(mode="after")
    def _reject_samesite_none_without_secure(self) -> "Settings":
        """`SameSite=None` 必须配 `Secure`，否则浏览器直接丢弃 cookie。
        失败表现同样是登录 204 而下一请求 401，所以启动即报错。
        """
        if self.resolved_cookie_samesite() == "none" and not self.auth_cookie_secure:
            raise ValueError(
                "会话 cookie 的 SameSite=None 必须同时设置 AUTH_COOKIE_SECURE=true："
                "浏览器会丢弃「SameSite=None 但没有 Secure」的 cookie，"
                "表现为登录成功但后续请求全部 401。"
                "跨站部署请开 HTTPS 并设 AUTH_COOKIE_SECURE=true；"
                "若前后端同站，请把 CORS_ALLOW_CREDENTIALS 设为 false 或显式设 AUTH_COOKIE_SAMESITE=lax。"
            )
        return self

    def get_cors_origins(self) -> list[str]:
        """解析 CORS 来源列表；留空时只有非生产级环境回退本地前端端口（5173 / 5174）。

        “生产级”按 `is_production_like` 算，`staging` 与 `production` 同等：staging 常连着
        生产数据的一份拷贝、又没生产那套 WAF，给它默认信任 localhost 是错的。
        顺带收掉尾斜杠、重复项与只剩协议的坏值，保留 `*`。
        """
        default_origins = [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:5174",
            "http://127.0.0.1:5174",
        ]
        raw = (self.cors_allowed_origins or "").strip()
        if not raw:
            return [] if is_production_like(self.app_env) else default_origins

        origins: list[str] = []
        for item in raw.split(","):
            origin = item.strip().rstrip("/")
            # 只剩协议（http://）或空项不是合法 Origin；静默跳过比放一个永远匹配不上的值好
            if not origin or origin.endswith(":"):
                continue
            if origin not in origins:
                origins.append(origin)

        if origins:
            return origins
        return [] if is_production_like(self.app_env) else default_origins

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """钉死四个配置源的优先级：**挂载的 secret 文件压过进程环境与 `.env`**。

        pydantic-settings 的默认顺序是 init → env → dotenv → secrets（越靠前越优先）。
        把 secrets 放在最后意味着「`.env` 里残留一行旧 `AUTH_SECRET`」会盖掉
        `/run/secrets/auth_secret`：运维把密钥挪进 secret 之后，进程**仍在用** `.env` 里
        那个值——可能是已经泄露、正在轮换、甚至本该失效的那个。两者都「能用」，日志干净，
        没有任何信号。而容器部署里 `.env` 恰好是最容易残留密钥的地方（它同时还要放
        非密钥配置，没法整个删掉）。

        顺序改成：

            init（显式 kwargs：测试与脚本用）
              > file_secret_settings（/run/secrets：来源单一，宿主侧可收窄到 0400）
                > env_settings（进程环境：docker inspect / /proc/1/environ / 任意子进程可见）
                  > dotenv_settings（.env 文件）

        三条后果，都是想要的：

        1. `/run/secrets` 里**存在**的文件说了算——密钥的真实来源只有一处，可审计；
        2. 环境里留着同名变量也不会「赢」，只是残留（泄漏面仍在，靠
           `docker-compose.secrets.yml` 把这些键置空来消除）；
        3. 非密钥配置照旧可以从 `.env` 与环境变量来，quickstart 不受影响。

        `init` 仍排第一：测试与脚本用 `Settings(auth_secret=...)` 显式传参，那是调用方
        当场给出的值，不该被磁盘上的文件覆盖。
        """
        return (init_settings, file_secret_settings, env_settings, dotenv_settings)

    model_config = SettingsConfigDict(
        env_file=get_env_files(),
        env_file_encoding="utf-8",
        # 让 `/run/secrets` 这类挂载式密钥源可用（Docker/K8s secrets）：目录下与字段同名的文件
        # 内容会被当作该字段的值（大小写不敏感）。优先级**最高**（只在显式 init 参数之下），
        # 由 `settings_customise_sources` 钉住——默认顺序里它排在 env/dotenv 之后，会被
        # `.env` 的残留值盖掉。默认关闭，理由见 `secrets_dir_from_env`。
        secrets_dir=secrets_dir_from_env(),
        extra="ignore",
        # 校验失败时 pydantic 会把整个输入字典塞进异常/日志（含 AUTH_SECRET 与各 API Key），
        # 隐藏 input 只保留字段名与原因。
        hide_input_in_errors=True,
    )


settings = Settings()
