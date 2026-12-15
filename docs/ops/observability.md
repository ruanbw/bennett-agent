---
title: 可观测性
description: 健康探针、Prometheus 指标名与标签、请求 ID 传递、日志格式与审计产物。
---

# 可观测性

可观测性分四层：探针（服务还能不能干活）、指标（趋势与分布）、日志（单条请求发生了什么）、审计（谁做了什么）。四层的关联键不同：日志行与 500 响应体靠请求 ID 串起来，指标按 `method` / `route` / `status` 聚合，审计行按 `actor` / `scope` 独立成流。

## 探针

### `GET /health`

存活探针。**不碰数据库与上游**，只返回 `{"status": "ok", "version": "..."}`。

它故意不去 ping 数据库：数据库抖动时让 liveness 失败，等于把「重启解决不了的问题」变成一次重启风暴，还要丢掉在途请求。就绪判定看 `/health/ready`。

### `GET /health/ready`

就绪探针。逐项探测依赖，按配置决定是否把实例摘出负载均衡。

四项**并发**探测、共享一个 2 秒总预算：串行探测在最坏情况下（每项都卡满超时）要 8 秒，而探针自己的超时通常配在 3~5 秒，结果是「依赖真挂了」与「探针跑不完」在监控上无法区分。并发后最坏约 2 秒，总会返回明确结论。

| 检查项 | 怎么判 | 失败时 |
| --- | --- | --- |
| `database` | `SELECT 1`，每项预算 `READY_CHECK_TIMEOUT_SECONDS = 2.0` 秒 | `{"status": "unavailable", "reason": "timeout"\|"unavailable"}` |
| `redis` | `redis_health_detail(timeout=2.0)`，不泄露连接串 | `{"status": "unavailable", "reason": "timeout"\|异常类名}` |
| `storage` | 对象存储健康检查；未开沙箱时显式报 `disabled` | `{"status": "unavailable", "reason": "not_configured"\|"error"}` |
| `provider_keys` | 逐条试解提供商 API Key | `{"status": "degraded", "reason": "undecryptable", "providers_undecryptable": 3}`（只报数量，不回显主键——端点免登录）；自检抛异常时是 `{"status": "unknown", "reason": "error"}` |

判定规则：

- `required` 里的依赖（`READINESS_REQUIRED_DEPENDENCIES`，默认 `database`）有任一失败 → **503**，整体 `not_ready`。
- 其余依赖失败 → 整体 `degraded`，**仍然返回 200**。
- `disabled`（例如没开沙箱时的 `storage`）在任何情况下都算通过，**包括被写进 `required` 时**：
  那一档本来就没启用，判它失败会让整站永久 503，而响应体里还写着 `disabled`——看着像「没启用」，不像故障。
- 全部正常 → `ready`。

`provider_keys` 不参与 `required` 判定：它只影响对话，算成不健康会让「只有模型调用失败」的实例被整体摘流。`READINESS_REQUIRED_DEPENDENCIES` 认 `database`/`redis`/`storage`/`provider_keys` 四个名字，写错名字会被忽略并打一条 WARNING——写错一个词不该让启动失败，但也不能静默当成「不用检查」。

```bash
curl -s http://127.0.0.1:8000/health/ready | python -m json.tool
```

## 指标端点

`GET /api/metrics` 输出 Prometheus 文本格式（`text/plain; version=0.0.4; charset=utf-8`），按指标名分组输出：`# TYPE` 只在每个指标首次出现、且排在该指标全部样本之前（同名多标签组合时也只写一次；本实现不输出 `# HELP`）。

支持 counter、histogram 与 gauge；histogram 允许**按指标**指定桶边界（`observe(..., buckets=...)`），同名指标用不同桶时会告警一次并沿用先注册的那套——Prometheus 不允许同名 hist 有两种桶，静默覆盖会让两处代码互相打架。时间序列总数超过上限时丢弃新序列并累加 `metrics_series_dropped_total`：不设上限的单指标高基数标签（例如把原始 URL 当 `route`）能让进程 OOM。

**默认关闭**（`METRICS_ENABLED=false`），关闭时返回 **404 而不是 403**：免登录端点多开一个就多一分侦察面，404 比「存在但你不能看」泄露得更少。打开后建议同时用反向代理把它挡在内网或白名单后面——它没有认证。

指标是**进程内**的：多 worker 时每个进程各一份，不能当计费依据。采集时要按实例分别抓再汇总，单个实例的数字只代表它自己处理的那部分流量。token 用量的权威记录不在这里，在下文的持久账本（`usage_ledger` 表）里；计数器只是进程内观测。

```bash
curl -s http://127.0.0.1:8000/api/metrics | head -20
```

### 指标清单

指标名常量集中在 `app/services/metrics.py`（唯一例外是 `redis_unavailable_total`，字面量写在 `app/services/redis_client.py` 的 `warn_throttled` 里）：

| 指标名 | 类型 | 标签 | 含义 |
| --- | --- | --- | --- |
| `http_requests_total` | counter | `method`、`route`、`status` | HTTP 请求数。`route` 是路由模板不是实际路径；`method` 只认标准方法，其余（含大小写变体以外的任意 token）统一记 `<other>`，避免请求行原文变成高基数标签；`status` 是分类（`2xx`/`4xx`/`5xx`/`none`），`none` 是响应前就断开。未捕获异常**记 `5xx`**（早先记成 `none`，结果是「服务在 500」在错误率上看不见）。`/health*`、`/api/metrics` 与 OPTIONS 预检不计 |
| `http_request_duration_seconds` | histogram | `method`、`route` | 请求耗时。计时覆盖到响应发送完毕，`/api/chat` 是整条 SSE 流的时长 |
| `metrics_series_dropped_total` | counter | `metric` | 因标签组合超过 `MAX_SERIES_PER_METRIC` 被丢弃的样本数。由导出端点直接从注册表渲染，本身不占序列额度；长期非零说明某个标签的取值其实是用户输入 |
| `chat_streams_total` | counter | `outcome` | 对话流终态数。正常收尾是 `done`/`error`/`stopped`/`timeout`/`approval_required`；没进流式循环就被拒的轮次另记 `model_unavailable`/`context_overflow`/`invalid_history`/`approval_unverified`，预检、历史转换或装配阶段失败也记 `error`，否则错误率永远算不出来 |
| `context_compactions_total` | counter | `result`（`compacted`/`rejected`） | 上下文压缩次数，是「会话还能用多久」的先行指标 |
| `tool_executions_total` | counter | `tool`、`outcome` | 工具执行。`outcome` 取 `success`/`failed`/`denied`/`interrupted`；失败率 = `failed` / (`success` + `failed`)，审批与中断不算故障 |
| `model_fallbacks_total` | counter | `from`、`to` | 备用模型切换次数 |
| `redis_unavailable_total` | counter | `reason` | Redis 降级次数。当前代码里只发 `rate_limit` / `search_cache` 两个值；会话热缓存失败只记 warning，不打这个指标 |
| `chat_first_event_seconds` | histogram | `model` | 首个事件延迟。带 `model` 才能在备用模型接手时把成绩记到真正应答的模型上；混在一起算平均会把一次容灾误读成整体变慢 |
| `chat_prompt_tokens_total` / `chat_completion_tokens_total` | counter | `model` | 用量。prompt 侧是**计费口径**：一轮里有工具调用会发多次请求、每次都重发全量历史，所以按每次请求的 prompt 之和累计，不是最后一次的上下文长度。上游没回 `usage` 时**整块跳过而不是补 0**，所以「增长变慢」可能是采集缺失而非真的省了钱 |
| `chat_stream_retries_total` | counter | `model` | 流式重试次数。每次重试都是一次额外的全量 prompt 计费 |
| `model_upstream_errors_total` | counter | `provider`、`status_class` | 上游失败按提供商与状态类分桶；`status_class` 是有限集合，不能塞原始状态码（会打爆时间序列数） |
| `auth_login_failures_total` | counter | `reason` | 登录失败。与按 IP 的限流桶互补：换个出口就绕过 IP 桶，账号维度才拦得住凭据填充 |
| `csrf_rejected_total` | counter | `reason`（`origin`/`referer`/`sec-fetch-site`） | 跨站守卫拒绝数。持续非零说明前端来源配置错了，或有人在试 CSRF |
| `untrusted_markers_neutralized_total` | counter | `source` | 被中和的伪造不可信定界符。非零意味着上游内容在试图冒充系统指令 |
| `sync_push_rejected_total` / `sync_cursor_stale_total` / `sync_pull_rows_total` | counter | `reason` / 无 / 无 | 同步侧：拒绝原因分布、游标过期（会触发全量重同步）、拉取行数 |

延迟直方图的桶固定在 `DEFAULT_BUCKETS`：0.005s 到 600s，跨度按「大致翻倍」而非等距——延迟是长尾分布。上界取 600 秒（对话流的总预算），取小了长流全落进 `+Inf`，首字延迟的 p95 从此不可读。

标签值必须来自有限集合。单条指标最多保留 `MAX_SERIES_PER_METRIC = 200` 个标签组合，超出后丢弃并计数——它防的是「某个标签值其实是用户输入」这类实现失误。因此 `route` 用路由模板，404 走固定的 `<unmatched>`。

### 用量账本（`usage_ledger`）：权威记录 vs 进程内计数器

每轮对话结束、发出 `usage` 事件的同一位置，服务端把本轮真实用量落一行持久账本（`app/services/usage_ledger.py:record_turn_usage`），与累进 `chat_prompt_tokens_total` / `chat_completion_tokens_total` 计数器**并列调用、互不替代**：

| | 进程内计数器（上述两个指标） | 账本 `usage_ledger` |
| --- | --- | --- |
| 存活 | 进程内 dict，重启归零、多 worker 各一份 | 落库，重启不丢、全实例共用 |
| 维度 | 只有 `model` 标签 | 有 `user_id`、`conversation_id`（会话标识，可空）、`model` |
| 用途 | 观测与排障（趋势、单实例成本粗算） | **权威记录**：按人 / 按模型汇总、后续配额核算的依据 |

列口径与 `TurnUsage` 逐项对应：`prompt_tokens` 是**计费口径**（本轮所有请求的 prompt 之和，与计数器取同一个 `billed_prompt_tokens`，不是最后一次的 `context_tokens`）；`completion_tokens` 是输出之和；`cache_read_tokens` 是命中缓存的部分（`context_tokens` 的子集）；`context_tokens` 只作单轮快照留档，**不可累加求月合计**。账本只记 token，不参与任何金额计算——价格在提供商侧，账本存钱数只会让两边口径对不上。

同一轮里的重试尝试同样计入：`billed_prompt_tokens` 与 `output_tokens` 是各次尝试之和（重试前先并入前一次已产生的 `ModelResponse` 用量），`context_tokens` / `cache_read_tokens` 取最终一次请求的快照。

落库是 **best-effort**：写失败（库抖动、约束冲突）只记日志（`用量落账本失败`），绝不让已完成的对话轮次失败 interval，`usage` 事件与 `done` 照常下发。上游没回 usage 的轮次与计数器一样整轮跳过、不补 0 行；没有登录身份的非 HTTP 调用没有用户可归因，直接不落账。

读取：用户查自己用 `GET /api/usage/me?month=YYYY-MM`（不传为当前月 UTC，返回合计与按模型拆分），管理员查全站用 `GET /api/admin/usage/summary`（同口径，另带按用户拆分）。

预算拦截：配置 `USAGE_MONTHLY_TOKEN_BUDGET_PER_USER` 大于 0 后，每轮用户对话在解析模型之前先查当月 `prompt+completion` 合计（`get_month_spend`，同一自然月窗口），已用达到预算就以 429 拒绝本轮；预算为 0 时短路放行、不查账本，`superadmin` 豁免。拦截只保证下一轮开始前生效——在飞的一轮可冲过预算，不做流中途掐断，标题生成等内部模型调用也不拦（见 [安全设计](../design/security.md) 的已知限制）。

## 请求关联 ID

`RequestContextMiddleware` 给每个请求分配一个 12 位十六进制的 ID，同时出现在三处：

- 响应头 `X-Request-ID`（500 也带，且与该响应的 `error_id` 是同一个值）；
- 每条日志行的 `[request_id]` 字段；
- 未捕获异常的 500 响应体里的 `error_id`。

500 的 `error_id` 从 ASGI `scope["state"]` 读，而不是用 `contextvars` 里的当前值：异常可能发生在 contextvar 已被清理或尚未设置的时机，那时 `contextvars` 拿不到值，响应体里会出现 `error_id: "-"`——用户报错时给出的那串 ID 恰恰查不到任何日志。`RequestContextMiddleware` 因此把 ID 同时写进 `scope["state"]`（Starlette 的 `request.state` 与 `scope["state"]` 并不是同一个对象，只写前者时异常处理器读不到）。

客户端可以自带 `X-Request-ID`（网关已生成时不必再造），但会被 `sanitize_request_id` 校验：长度不超过 64、字符集限 ASCII 字母数字加 `._-`。不合法的值被丢弃并自己生成——它会原样写进日志行与响应头，换行符能伪造一整条假日志。

日志里没有请求上下文时（启动日志、后台任务）填 `-`，一眼能看出这不是请求日志。

```bash
curl -i -s http://127.0.0.1:8000/health | grep -i x-request-id
```

## 结构化日志

日志格式在 `app/config/logging_setup.py` 里定死：

```text
%(asctime)s %(levelname)-7s [%(request_id)s] %(name)s | %(message)s
```

要点：

- uvicorn 的三个 logger（`uvicorn`、`uvicorn.error`、`uvicorn.access`）被换成同一套格式，`propagate=False` 避免同一行打印两遍。
- 访问日志默认关闭（`LOG_ACCESS`）：SSE 与前端轮询会让它变成噪音。
- `httpx` / `httpcore` / `openai` / `urllib3` / `asyncio` 在 DEBUG 下也被压到 WARNING——它们会打印请求头，里面有 `Authorization` 与 API Key。
- 未处理异常统一返回 500 + 关联 ID，不回异常原文（可能含 SQL、路径与凭据）。日志关键字：`未处理异常 (error_id=..., path=...)`。

## 审计

审计回答的是「谁在什么时候用什么版本做了什么」，与面向排障的日志分开。

### 应用侧的 Key 解密自检

启动时逐条试解 `model_provider.api_key`，解不开的逐个点名。`AUTH_SECRET` 换了之后，受影响的表现只是「上游 401 + 后台显示未设置」，没人会想到是密钥换了；启动日志是唯一能直接说出后者的地方：

```text
有 N 个提供商的 API Key 解密失败（AUTH_SECRET 可能已更换）：...
```

`/health/ready` 里也有同样信息（`provider_keys` 项）。换 `AUTH_SECRET` 不需要重建库：到管理后台重新填写密钥即可。

### quality 平台的审计

`quality/` 的审计是 **append-only 的 JSONL**，一行一条，只追加不覆盖——覆盖式日志在争议时等于没有日志。每行记录 `actor`、`scope`、`action`、`subject`、`outcome` 与 `detail`。

```bash
# 看审计流水
tail -n 20 quality/runs/core-behavior/<run_id>/audit.jsonl
```

## 质量报告产物

评测/调优/安全扫描的产物固定落 `quality/runs/<suite>/<run_id>/`：

| 文件 | 内容 |
| --- | --- |
| `report.json` | 运行报告：指标、逐任务汇总、指纹、成本、耗时 |
| `report.html` | 自包含单文件 HTML 报告，零外链，可直接分发 |
| `verdicts.jsonl` | 逐样本轨迹与判分结果 |
| `audit.jsonl` | append-only 审计 |

安全扫描的产物在 `quality/runs/security/<run_id>/security.json`；调优闭环的产物在 `quality/runs/tuning/<run_id>/tuning.json`。

报告记录了**指纹**：suite 指纹（用的是哪一版用例）与目标指纹（提示词 sha + 驱动 + 工具集 + 步数上限 + 温度）。指纹不同意味着两份报告不可比——门禁会把 suite 指纹不一致判成不放行。

报告还在 `report.config` 里记 `partial` 标记：预算（token / 美元 / 墙钟）耗尽时运行会提前停，写 `partial: true` 与 `stopped_reason`，门禁据此拒绝放行。

指标口径与调优闭环的完整说明见 [质量平台](../design/quality-platform.md)。

## 建议告警项

| 告警 | 判据 | 严重级建议 |
| --- | --- | --- |
| 实例不就绪 | `/health/ready` 返回 503 持续 1 分钟 | 严重 |
| 对话错误率上升 | `chat_streams_total{outcome="error"}` 与 `{outcome="timeout"}` 占比上升 | 严重 |
| 请求被服务端拒绝 | `http_requests_total{status="5xx"}` 上升（对话的上游失败不走 5xx，走 `chat_streams_total`） | 严重 |
| 首字节变慢 | `chat_first_event_seconds` 的 p95 明显抬高 | 警告 |
| 模型容灾频繁 | `model_fallbacks_total` 增速上升 | 警告 |
| 限流降级 | `redis_unavailable_total` 增长 | 警告（配额会乘以实例数） |
| 工具失败率上升 | `tool_executions_total{outcome="failed"}` 占比上升 | 警告 |
| 回收失败 | 日志里出现 `回收：销毁失败` 或 `回收：租约卡在 provisioning` | 警告（容量位会一直被占） |
| 压缩频繁 | `context_compactions_total` 增速上升 | 提示 |
| API Key 解不开 | 启动日志的 `API Key 解密失败` | 严重 |
| 预算中断 | 报告里 `report.config.partial` 为 true | 严重（结论不可用） |

## 告警规则示例

`docs/ops/alert-rules.yaml` 是给外部 Prometheus 的告警规则示例（拷到 Prometheus 的 `rule_files` 并重载后生效；本仓库运行时不加载它，仓库里也没有 Prometheus/Alertmanager 部署件）。阈值与持续时间是可商榷的示例值，按现场流量校准——比率类规则在低流量实例上噪声很大，上线前先看一段真实速率再定。

指标前提与上文「指标端点」同一组约束：`/api/metrics` 需 `METRICS_ENABLED=true` 才有数据，且它是免登录端点（默认关闭、关闭时 404），开了就要用反向代理把它挡在内网或白名单后面。指标是进程内的：重启归零、多实例各一份，`rate()` / `increase()` 已处理计数器重置，跨实例需按 job/instance 聚合。

文件里活动规则都只用仓库真实产出的指标，每条上方注释标注出处（指标名常量与打点位置）：`http_requests_total{status="5xx"}` 的 5xx 错误率、`redis_unavailable_total` 的增长、`model_upstream_errors_total` 的速率，以及一条走外部 blackbox_exporter 探测 `/health/ready` 的就绪规则（`probe_success` 是 blackbox 的指标，不是本应用的；它只覆盖回 503 的情况，整体 `degraded` 时仍是 200，覆盖不到）。

两个事项仓库里尚无对应指标，规则文件只以注释呈现缺口、不写能跑的假规则：

- **密钥解不开**：`/health/ready` 的 `provider_keys` 项解不开时回 `{"status": "degraded", "reason": "undecryptable", "providers_undecryptable": N}`，整体仍是 degraded/200，所以状态码探针测不出、Prometheus 也不能直读 JSON。接法是用外部 json_exporter 把 `.provider_keys.providers_undecryptable` 映射成 gauge（示例名 `bennett_provider_keys_undecryptable`，由 exporter 产出，不是本应用的指标），校准后再启用注释里那条规则；细节见规则文件末尾注释。
- **沙箱销毁失败 / 回收积压**：无回收指标，只有日志（`回收：销毁失败`、`租约卡在 provisioning` 与每轮回收汇总）。过渡期可用日志告警匹配这两个字串；规则文件注释里给了建议的将来指标名（`sandbox_destroy_failures_total` 等），须后端先在 `app/services/metrics.py` 登记并发射后再把规则转正。

## 相关源码

- `app/api/ops.py`：三个运维端点
- `app/observability.py`：请求 ID 与 HTTP 指标中间件
- `app/services/metrics.py`：指标注册表、桶边界与指标名
- `app/services/usage_ledger.py`：用量账本落库与按月汇总、两个端点的查询形状
- `app/config/logging_setup.py`：日志格式与第三方噪音抑制
- `app/db/maintenance.py`：API Key 解密审计与过期会话清理
- `quality/audit.py`：append-only 审计
- `quality/runner/report.py`：JSON / HTML / verdicts 产物
- `docs/ops/alert-rules.yaml`：外部 Prometheus 告警规则示例（仓库运行时不加载）
