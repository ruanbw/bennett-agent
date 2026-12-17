"""系统配置的读写：**数据库是权威，env 只是初始默认**。

与 `BOOTSTRAP_PROVIDER_FROM_ENV` 同一套哲学：环境变量只在「库里还没有覆盖值」时提供初始值；
一旦管理员在后台改过，环境变量的语义就只剩「重启后仍会被库里的值盖住」。好处是多实例部署不必
同步 env 文件，改一个超时也不必重建镜像。

四条边界，都在这个文件里兑现：

1. **落到 `settings` 单例，而不是到处传值。** 全仓几十处读 `settings.xxx`，让它们变成可热调的
   最小改动就是把新值 `setattr` 回那个单例；换成依赖注入等于把每个读取点都改一遍。
2. **单行坏值不能让整个服务起不来。** 解不开的密文、越界的数字、代码里已删除的 key —— 逐行告警后
   跳过，其余照常应用。配置坏了的后果应该是「这一项还是旧值」，不是「站点 502」。
3. **缓存 15 秒。** 覆盖值是一次前缀扫描的单表读，但它在请求路径上；每个请求都查库换来的
   只是「更快收敛」这一点收益，不值得。
4. **删行要回落，而不是停在旧值。** 库里删掉覆盖值之后，进程内必须回到**本次启动时的初始值**，
   否则界面上明明显示「默认」，实际行为还是上一个覆盖值——这种不一致没有任何症状，
   只有比对两个实例的行为才会发现。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Literal, TypedDict

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.config.secret_box import SecretDecryptError, decrypt_secret, encrypt_secret
from app.config.system_config import (
    DB_KEY_PREFIX,
    SPEC_BY_KEY,
    SettingKind,
    SettingSpec,
    SystemConfigError,
    UnknownSettingKey,
    coerce,
    mask_secret,
    requires_superadmin,
)
from app.db import AppSetting, async_session_maker

logger = logging.getLogger(__name__)

#: 覆盖值缓存的存活时间（秒）。权衡的是「多实例多久收敛」与「每个请求多查一次库」：
#: 15 秒让三个人同时开着的后台最多半分钟内一致，代价是每 15 秒一次单表单键前缀扫描。
CACHE_TTL_SECONDS = 15.0

#: 后台刷新循环的间隔（秒）。比缓存 TTL 长一倍：没人访问的实例也要能跟上别人的改动，
#: 而那正是「挂在请求路径上的机会式刷新」做不到的部分。
REFRESH_INTERVAL_SECONDS = 30.0


class SettingRecord(TypedDict):
    """后台列表里的一项。`snapshot` 的输出就是 PUT 的响应体，两处共用一个形状。"""

    key: str
    field: str
    label: str
    help: str
    kind: SettingKind
    choices: list[str]
    #: 当前生效值。**原生类型**（bool/int/float 就是它们自己，str/csv/enum 是字符串）：
    #: 后台的开关控件判 `value === true`，回字符串会让「已开启」永远显示成关闭。
    value: str | bool | int | float | None
    is_overridden: bool
    source: Literal["database", "default"]
    default_text: str
    is_secret: bool
    value_hint: str | None
    minimum: float | None
    maximum: float | None
    minimum_exclusive: bool
    maximum_exclusive: bool
    risk: str
    superadmin_only: bool
    restart_required: bool
    updated_at: datetime | None
    updated_by: str | None


#: key → 库里那一行的原始文本（密钥是密文）。这是「覆盖了哪些项」的唯一判据。
_OVERRIDES: dict[str, str] = {}

#: key → 已落到 `settings` 上的**类型正确**的值。缓存一份而不是每次从文本重算：
#: 列表接口要按 `kind` 给出原生类型（开关控件判 `=== true`），而重算就得在请求路径上再跑一遍
#: `coerce`——那是唯一可能抛错的地方，不该出现在「打开后台」的路径上。
_VALUES: dict[str, Any] = {}

#: key → 密钥的掩码提示。**只留掩码**：明文在 `load_and_apply` / `set_value` 里用完即弃，
#: 列表接口不需要明文，多留一份明文就多一处「永远不会被清掉」的泄露面。
_SECRET_HINTS: dict[str, str] = {}

#: key → 库里那一行的更新时间 / 操作人。`app_setting` 只有 key/value/updated_at 三列，
#: 操作人记不下来，见 `snapshot` 的说明。
_UPDATED_AT: dict[str, datetime] = {}
_UPDATED_BY: dict[str, str] = {}

#: 字段 → 本次进程启动时的初始值（`.env` / 进程环境给出的默认）。`clear_value` 恢复的就是它。
_BASELINE: dict[str, Any] | None = None

#: 上次成功落库的时刻（`time.monotonic()`）；0 表示还没加载过。既是新鲜度判据，
#: 也是「有没有人在我们读库期间写过更新的快照」的判据。
_LOADED_AT = 0.0


def _ensure_baseline() -> dict[str, Any]:
    """记下启动时的初始值，只记一次。

    只记一次是关键：`load_and_apply` 会把库里的值 `setattr` 进同一个单例，之后再「记一次」
    记下来的就是覆盖值了——那会让「恢复默认」恢复成上一个覆盖值，看起来像按钮没生效。
    """
    global _BASELINE
    if _BASELINE is None:
        _BASELINE = {spec.field: getattr(settings, spec.field) for spec in SPEC_BY_KEY.values()}
    return _BASELINE


def overridden_count() -> int:
    """当前生效的覆盖值条数（启动日志用）。"""
    return len(_OVERRIDES)


def _stored_text(spec: SettingSpec, value: Any) -> str:
    """落库的规范文本：布尔写 true/false、可空字段的 None 写空串。

    不原样存用户输入：`YES`/`1`/`true` 是同一个值，存成三种文本之后「库里配的是什么」就不再能
    直接回答。规范化之后，读回来必然能通过同一次 `coerce`。
    """
    if value is None:
        return ""
    if spec.kind == "bool":
        return "true" if value else "false"
    return str(value)


async def load_and_apply(session: AsyncSession) -> None:
    """读库里全部 `config:` 覆盖值并落到 `settings` 单例；成功后缓存也一起刷新。

    坏行（解不开的密文、越界或类型不对的值、代码里已经没有的 key）逐行告警后跳过：
    一个手抖的配置不该让整站起不来，那正是「后台改错一个数字，服务就再也起不来、只能去改库」的样子。
    """
    global _LOADED_AT

    baseline = _ensure_baseline()
    started = time.monotonic()
    rows = (await session.scalars(select(AppSetting).where(AppSetting.key.like(f"{DB_KEY_PREFIX}%")))).all()

    overrides: dict[str, str] = {}
    values: dict[str, Any] = {}
    hints: dict[str, str] = {}
    updated_at: dict[str, datetime] = {}
    desired: dict[str, Any] = {}

    for row in rows:
        key = row.key[len(DB_KEY_PREFIX) :]
        spec = SPEC_BY_KEY.get(key)
        if spec is None:
            # 不删也不报错到调用方：回滚代码后残留的键多半是「上一版有、这一版没了」，
            # 删掉等于替人做决定，而库里那行正是他把配置改回去时要用的东西。
            logger.warning("库里的系统配置 %s 在当前版本没有对应定义，已忽略", key)
            continue

        text = row.value
        if spec.is_secret:
            try:
                text = decrypt_secret(row.value)
            except SecretDecryptError as exc:
                # 不打 traceback：这不是程序缺陷，是密钥换了或这一行坏了，原因在异常消息里。
                logger.warning("系统配置 %s 解密失败，继续沿用初始值：%s", key, exc)
                continue
            hints[key] = mask_secret(text) or ""

        try:
            value = coerce(spec, text)
        except SystemConfigError as exc:
            logger.warning("系统配置 %s 的值不合法，已跳过：%s", key, exc)
            continue

        desired[spec.field] = value
        overrides[key] = row.value
        # 密钥明文不留在进程级缓存里：模块文档承诺「用完即弃」，而 `_VALUES` 正是那份留存。
        # `snapshot` 对 secret 恒返回 None，删掉这条不影响任何读取路径。
        if not spec.is_secret:
            values[key] = value
        updated_at[key] = row.updated_at

    # 库里已经消失的 key 要回落到初始值。不回落的话，「在 A 实例上恢复默认」之后 B 实例会一直
    # 停在旧值上，而两个界面上都写着「默认」。
    for key in set(_OVERRIDES) - set(overrides):
        spec = SPEC_BY_KEY.get(key)
        if spec is not None:
            desired[spec.field] = baseline[spec.field]

    if started < _LOADED_AT:
        # 读库期间有人写过更新的快照（管理员刚保存，或另一次加载先完成）→ 我们这份是旧的，丢弃。
        # 用一次更旧的读取把刚写进去的值盖回去，比多等一个 TTL 糟得多。
        logger.debug("系统配置的另一次加载已先完成，丢弃本次读取结果")
        return

    # 赋值与换缓存之间没有 await：事件循环是单线程，这一小段对外是原子的，
    # 不会出现「缓存里是 A、settings 里是 B」的中间态被别的协程看见。
    previous_description_field = settings.model_description_field
    for field, value in desired.items():
        setattr(settings, field, value)
    if settings.model_description_field != previous_description_field:
        # 别的实例改了（或启动时首次加载）描述字段，本进程 300 秒的网关列表缓存也要丢。
        _reset_gateway_models_cache()
    _OVERRIDES.clear()
    _OVERRIDES.update(overrides)
    _VALUES.clear()
    _VALUES.update(values)
    _SECRET_HINTS.clear()
    _SECRET_HINTS.update(hints)
    _UPDATED_AT.clear()
    _UPDATED_AT.update(updated_at)
    # 操作人只留在进程内（表里没有那一列）：已经不在覆盖值里的 key 顺带清掉，否则会一直
    # 挂着一个「上次是谁改的」；仍在覆盖值里的保留，因为那确实是本进程看到过的最后一次改动。
    for key in [key for key in _UPDATED_BY if key not in overrides]:
        _UPDATED_BY.pop(key, None)

    _LOADED_AT = time.monotonic()
    logger.info("系统配置已加载：%d 项覆盖值，其余沿用环境变量默认", len(overrides))


async def refresh_if_stale(session: AsyncSession | None = None) -> bool:
    """缓存过期时重新读一次库，返回是否真的刷新了。

    `session` 可以不传：后台循环与请求路径都没有义务替这里管一个事务，自己开一个短会话更省事。
    失败只告警并照旧推后时间窗口——数据库不可用时不能变成「每个请求都去撞一次」。
    """
    global _LOADED_AT

    if time.monotonic() - _LOADED_AT < CACHE_TTL_SECONDS:
        return False

    try:
        if session is not None:
            await load_and_apply(session)
        else:
            async with async_session_maker() as own_session:
                await load_and_apply(own_session)
    except Exception:  # noqa: BLE001 - 刷新失败最多是「别人改的值晚点看到」，不能让调用方 500
        logger.warning("刷新系统配置失败，继续沿用进程内的旧值", exc_info=True)
        _LOADED_AT = time.monotonic()
        return False
    return True


async def run_config_refresher(stop: asyncio.Event) -> None:
    """常驻的配置刷新循环：每 `REFRESH_INTERVAL_SECONDS` 调一次 `refresh_if_stale`。

    为什么必须常驻：多实例部署里「另一个实例改了什么」只有主动去读才知道，而请求路径上的机会式
    刷新在没人访问的实例上永远不会发生。写法与 `db.maintenance.run_tombstone_sweeper`、
    `services/sandbox/reaper.run_reaper` 一致：用 `asyncio.wait_for(stop.wait(), …)` 而不是
    `asyncio.sleep`，停机信号能立刻打断睡眠；单轮失败只记日志不退出，否则一次数据库抖动
    就会永久关掉收敛（而它没有任何别的地方会再启动）。
    """
    logger.info("系统配置刷新循环启动（间隔 %ss，缓存 %ss）", REFRESH_INTERVAL_SECONDS, CACHE_TTL_SECONDS)
    while not stop.is_set():
        try:
            await refresh_if_stale()
        except Exception:  # noqa: BLE001 - 单轮失败不能让循环退出，否则再也不收敛
            logger.warning("系统配置刷新循环本轮失败（下一轮重试）", exc_info=True)
        try:
            await asyncio.wait_for(stop.wait(), timeout=REFRESH_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue
    logger.info("系统配置刷新循环已停止")


def _schedule_mcp_rediscovery() -> None:
    """本进程内 `MCP_SERVERS` 变了就顺带后台重发现一次工具集；失败只记日志，不影响写入本身。

    干净的单点在 `set_value` / `clear_value` 的成功分支（值已落库并 `setattr` 到 `settings`
    单例之后）：同一进程改配置走到这里时，触发一次 `mcp_client.schedule_mcp_rediscovery`
    即可，新配置随即被重发现读到。跨进程走不通这条路——别的进程靠刷新循环
    （`load_and_apply`，无状态拉取、没有逐项变更钩子）只能看到 `settings` 的新值，工具集
    要在那个进程上手动调 `POST /api/admin/mcp/rediscover` 或重启；不要为此去改刷新循环。

    函数内 import：`mcp_client` 会拉起 pydantic-ai 工具链，配置服务不该在导入期背这个依赖。
    """
    try:
        from app.tools.mcp_client import schedule_mcp_rediscovery

        schedule_mcp_rediscovery()
    except Exception:  # noqa: BLE001 - 调度失败不能让已落库的配置写入变 500
        logger.warning("安排 MCP 后台重发现失败（配置已生效，工具集请手动重发现或重启）", exc_info=True)


def _reset_gateway_models_cache() -> None:
    """`MODEL_DESCRIPTION_FIELD` 变了就丢掉兜底网关的模型列表缓存。

    网关成功缓存的有效期是 300 秒，缓存里存的是**按旧字段名解析出来的描述**；只在 config 服务里
    `setattr(settings, ...)` 不够，下一次 `/api/models` 仍会从缓存读出旧描述，直到 TTL 到期。
    其它配置不经过这条路径（它们不参与网关列表的解析）。
    """
    from app.services.model_service import gateway

    gateway.reset_models_cache()


def _require_spec(key: str) -> SettingSpec:
    spec = SPEC_BY_KEY.get((key or "").strip().upper())
    if spec is None:
        raise UnknownSettingKey(f"没有名为 {key} 的系统配置项")
    return spec


def snapshot(spec: SettingSpec) -> SettingRecord:
    """一项的当前状态：后台列表与 PUT 的响应体共用它。

    只读进程内缓存，不碰数据库：列表页一次要几十项，逐项查库会把「打开后台」变成几十次往返。

    `value` 是**生效值本身**，不是它的文本：开关控件判的是 `value === true`，回 `"true"` 会让
    「已开启」永远显示成关闭，而那个界面错误会让人把开关再点一次（于是真的关掉）。
    `default_text` 才是给人看的字符串，两者分工不同。

    `updated_by` 只在本次进程内有效：`app_setting` 只有 key/value/updated_at 三列，记操作人
    就得加列或加表（本功能的约束是不动 schema）。改动本身有审计日志，所以这里给 None，
    而不是编一个看起来像真的值。
    """
    is_overridden = spec.key in _OVERRIDES
    if spec.is_secret:
        current: str | bool | int | float | None = None
    elif is_overridden:
        current = _VALUES.get(spec.key)
    else:
        # 未覆盖时生效的是**本次进程启动时的值**（`.env`/环境变量），不是代码里的出厂默认。
        # 返回 `spec.default` 会让「用 .env 把 SANDBOX_ENABLED 打开」的部署在后台显示关闭。
        current = _ensure_baseline()[spec.field]

    return SettingRecord(
        key=spec.key,
        field=spec.field,
        label=spec.label,
        help=spec.help,
        kind=spec.kind,
        choices=list(spec.choices),
        value=current,
        is_overridden=is_overridden,
        source="database" if is_overridden else "default",
        default_text=spec.default_text,
        is_secret=spec.is_secret,
        value_hint=_SECRET_HINTS.get(spec.key) if spec.is_secret else None,
        minimum=spec.minimum,
        maximum=spec.maximum,
        minimum_exclusive=spec.minimum_exclusive,
        maximum_exclusive=spec.maximum_exclusive,
        risk=spec.risk,
        superadmin_only=requires_superadmin(spec),
        restart_required=spec.restart_required,
        updated_at=_UPDATED_AT.get(spec.key),
        updated_by=_UPDATED_BY.get(spec.key),
    )


async def set_value(session: AsyncSession, key: str, raw_text: str, actor_email: str) -> SettingRecord:
    """写入一个覆盖值：校验 → 加密（密钥类）→ upsert → 更新缓存 → 立刻落到 `settings`。

    `restart_required` 的项也照样 `setattr`：库里已经是权威，进程内这份只是尽力对齐。
    真正决定「要不要重启」的是读取点在装配期还是请求期，那一层判断写在注册表的
    `restart_required` 上，界面与文档据此提示管理员——不在这里假装热更新已经成功。
    """
    global _LOADED_AT

    spec = _require_spec(key)
    _ensure_baseline()
    value = coerce(spec, raw_text)  # 非法值由调用方翻译成 422
    stored = encrypt_secret(value) if spec.is_secret else _stored_text(spec, value)

    now = datetime.now(timezone.utc)
    # 读后插不是原子操作：两个标签页/两个人同时保存同一个新 key 时，后提交者会撞主键
    # 唯一约束，端点只翻译 SystemConfigError，于是 500。用 upsert 让最后写入者获胜，
    # 与 `sync_service` 的发号写法同源。
    statement = (
        pg_insert(AppSetting)
        .values(key=spec.db_key, value=stored, updated_at=now)
        .on_conflict_do_update(
            index_elements=[AppSetting.key],
            set_={AppSetting.value: stored, AppSetting.updated_at: now},
        )
        .returning(AppSetting.updated_at)
    )
    updated_at = (await session.execute(statement)).scalar_one()
    await session.commit()

    # 缓存立刻同步：管理员点完保存再打开列表必须看到新值，等 15 秒会被当成「没保存上」，
    # 而重复点保存又会走一遍加密与写库。
    _OVERRIDES[spec.key] = stored
    if not spec.is_secret:
        _VALUES[spec.key] = value
    if spec.is_secret:
        _SECRET_HINTS[spec.key] = mask_secret(value) or ""
    else:
        _SECRET_HINTS.pop(spec.key, None)
    _UPDATED_AT[spec.key] = updated_at
    _UPDATED_BY[spec.key] = actor_email
    _LOADED_AT = time.monotonic()
    setattr(settings, spec.field, value)
    if spec.key == "MODEL_DESCRIPTION_FIELD":
        _reset_gateway_models_cache()

    logger.info(
        "系统配置更新: key=%s by=%s restart_required=%s",
        spec.key,
        actor_email,
        spec.restart_required,
    )
    # MCP_SERVERS 是唯一一处「值已生效、工具集的装配还停在旧值」：在本进程内后台补一发
    # 重发现（失败只记日志，见 _schedule_mcp_rediscovery），新对话随即看到新工具集。
    # 放在返回值之前：create_task 只是排队不等结果，不阻塞这条响应。
    if spec.key == "MCP_SERVERS":
        _schedule_mcp_rediscovery()
    return snapshot(spec)


async def clear_value(session: AsyncSession, key: str) -> None:
    """删掉覆盖值，并把 `settings` 恢复成**本次进程启动时的初始值**。

    恢复初始值而不是「让字段回到 pydantic 默认」：`.env` 里配过的值就是这个进程的初始值，
    删掉覆盖值的语义是「回到部署配置」，不是「回到出厂值」。
    """
    global _LOADED_AT

    spec = _require_spec(key)
    baseline = _ensure_baseline()

    row = await session.get(AppSetting, spec.db_key)
    if row is not None:
        await session.delete(row)
        await session.commit()

    for cache in (_OVERRIDES, _VALUES, _SECRET_HINTS, _UPDATED_AT, _UPDATED_BY):
        cache.pop(spec.key, None)
    # 必须推后 `_LOADED_AT`：在途的 `load_and_apply` 可能已经读到了删除前的行，它用
    # `started < _LOADED_AT` 判断自己是否过期；不更新会让它把刚删掉的覆盖值写回来。
    # 代价是别的实例晚一个 TTL 才收敛，远小于「界面说默认、实际跑旧值」。
    _LOADED_AT = time.monotonic()
    setattr(settings, spec.field, baseline[spec.field])
    if spec.key == "MODEL_DESCRIPTION_FIELD":
        _reset_gateway_models_cache()

    logger.info("系统配置恢复默认: key=%s", spec.key)
    # 恢复默认同样是 MCP_SERVERS 在本进程的变更（删覆盖值），与 set_value 同路径补触发。
    if spec.key == "MCP_SERVERS":
        _schedule_mcp_rediscovery()
