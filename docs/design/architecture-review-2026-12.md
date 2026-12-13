---
title: 架构复审（2026-12）
description: 性能实测、可删代码上限、边界缺口与优先改动的复审结论，结论落到文件与数字。
---

# 架构复审（2026-12）

这份文档回答五个问题：性能能不能提 100 倍、代码能不能删一半、边界还漏什么、整体方案是否仍然成立、以及顶级工程师会先改哪三件。所有结论都落到具体文件与实测数字，不写泛泛的架构评价。

**状态说明（2026-12-14）：** 本文是 2026-12-05 的时点快照，实测数字不随代码回改；push 批量 upsert、跨进程 Redis 唤醒、step-up 再认证、模型快照缓存、同批删除配额回补、服务端历史重建灰度均已在此后落地，未完成项与重新排序后的优先级以 §4、§6 为准。

## 0. 先把两个不成立的要求说清楚

**「整站快 100 倍」不成立。** 一个请求的耗时由数据库往返、上游首字、SSE 分帧、前端渲染共同决定，其中大部分不是 CPU。把所有环节都快 100 倍在物理上做不到；能做的，是找出真正在烧 CPU 的热路径并把它做到数量级提升。这轮实测：

| 路径 | 改前 | 改后 | 倍数 |
| --- | --- | --- | --- |
| token 估算，CJK 12 万字符 | 66.4 ms | 1.4 ms | 47× |
| token 估算，混合 40 万字符 | 71.4 ms | 1.3 ms | 53× |
| token 估算，5000 条历史 | 6513 ms | 129 ms | 50× |
| sync 发号往返，200 行 push | ~600 次 | 4 次 | 150× |

基准脚本是 `scripts/bench_hot_paths.py`，同一份输入改前改后各跑一次。整站层面没有 100×，但这几条是每轮对话/每次同步真实经过的路径。

**「删一半代码还保留全部功能」不成立。** 全仓约 10.8 万行（后端 5.5 万含测试，前端 5.3 万）。jscpd 实测重复率：Python **0.00%**、TSX 3.84%、TypeScript 1.07%，合计 1.4%。knip 报的未使用导出大多是测试或内部引用。删一半等于删功能或删测试，不是精简。真正能安全删的上限约 800–900 行（≈1.5%），见第 2 节。这轮实际删掉了 `sync_service._next_version` / `_next_seq` 两个无调用方的单发号函数（约 35 行）。

## 1. 结构性取舍：哪些还成立，哪些开始拖后腿

| 决定 | 判断 | 代价 / 债 |
| --- | --- | --- |
| 服务端不存对话状态，历史由客户端回放（`README.md`「刻意的取舍」） | 仍然成立：实例可随意水平扩，没有 sticky session | 审批只能两段式；每轮最多回放 40 万字符；预算只能靠启发式估算；服务端明明存了 `usage.contextTokens`（`schemas/sync.py`）却不用它当锚点 |
| 顺序号/版本号由服务端权威分配（`sync_service.py`） | 正确：跨设备顺序不依赖谁的时钟准 | 客户端此前丢弃 `seq`（本轮已修）；pull 的 head 与两次查询不在同一快照，只产生重复行、不丢数据 |
| 权限由客户端在请求体声明，服务端用 `PERMISSION_CEILING` 求交（`runtime/permissions.py`） | 把「无界」变成了「有界」，但没有证明「这是用户意图」 | 默认已收紧到 read/write/network/external；真正的修法是扩展权限时再认证（step-up），那是一次产品级改动 |
| token 估算不接分词器（`token_budget.py`） | 方向仍成立：宁可早压缩，也不要撞上游 400 | 这轮把逐字符循环换成 UTF-8 首字节分类，快 46–53 倍；但估算终究是估算，服务端已有的真实 usage 是更好的锚点 |
| 跨进程同步唤醒（`sync_notifier.py`） | 已落地：默认实现是 `RedisNotifier`，A 进程的写入能唤醒 B 进程的等待方 | Redis 不可用时失败即降级为进程内唤醒并告警，多 worker 退化为等长轮询超时；恢复需重启进程或重置 notifier |
| local-first + 增量同步 | 成立，也是产品差异点 | 前后端各校验一遍；离线尾部与服务端副本的合并规则需要 `sync_head` 协商才能进一步简化 |

结论：整体方案没有需要推倒重来的地方。真正开始拖后腿的是「安全预算花在了错误的位置」——`approval_token.py` 用了约 250 行、三版演进防伪造，而权限仍由请求体声明；把权限落库（每会话一行 + 版本）比继续加厚回执签名收益更大。

## 2. 可删 / 可合并代码（有调用点证据）

| 候选 | 证据 | 可删行数 | 风险 |
| --- | --- | --- | --- |
| `sync_service._next_version` / `_next_seq` | 全仓只有定义，无调用方（块分配器已取代） | 本轮已删 ~35 行 | 无 |
| `app/tools/{approval,guard,catalog,registry,sandbox_scope,cache_scope}.py` 旧路径垫片 | 生产只剩 `agent_factory.py` 两行 import，其余 12 处是测试 | ~74 行 | 需同步改测试 import |
| `app/tools/__init__.py` 的 `_TOOL_EXPORTS` / `__getattr__` 动态导出 | 消费方只有测试 | ~60 行 | 同上 |
| 两套前端 8 个字节级相同文件（theme/context、ThemeSwitcher、dialog、input、ErrorBoundary、utils 等） | 实测 121/121、58/58、54/54、114/114 行完全一致 | ~604 行 | 需要 workspace 包，属结构性重构 |
| `client-frontend/src/lib/permissions.ts` 再抄一份 7 条权限目录 | 服务端 `PERMISSION_SPECS` 才是唯一事实来源 | ~60 行 | 需要前端改为从 `/api/capabilities` 读 |
| `title_text.py` + `title_service.py` 互相引用 | 两个模块只服务彼此 | ~30 行 | 低 |

安全删除的上限约 800–900 行，占全仓 1.5% 左右。**不要为了「删一半」去删测试、删防御分支或删错误路径**：这个仓库的测试与错误文案本身就是资产。

## 3. 瓶颈（按三条路径）

**每轮对话（TTFT 之前的串行往返，审查时是 4 个）：**
1. 会话缓存 GET（`db/session_cache.py`）——已合并成「单键墓碑 + 一次 GET」：撤销状态与缓存行同一次读取；
2. 限流 Lua（`rate_limit/limiter.py`）；
3. 模型快照 1–2 次查库（`model_service/registry.py`；审查时注释明确不缓存，现已改为默认 5 秒的进程内缓存）；
4. 在途流 Lua（`rate_limit/inflight.py`）。

合并 2 与 4 为一条 Lua 可少 1 个 RTT；模型快照的默认 5 秒 TTL 与 admin 写失效已落地（原估两项合计少 3 个）。风险在「停用了还在用」，所以失效必须由写入方主动触发。

**每次同步：** 发号已从 ~600 次降到 4 次；会话与消息的写入也已批量化——每批先在内存里逐行判定，通过的行各用一条多值 `INSERT ... ON CONFLICT DO UPDATE ... RETURNING` 一次写入（`_conversation_upsert` / `_message_upsert`），不再逐行 `await session.execute`。整批仍在用户 advisory lock 内（`lock_timeout=3s`），但持锁时间随写入往返一起下降。剩下的是 pull 侧每条消息被 JSON 编码两次（`_payload_size` 算字节上限一次，`MessageOut` 响应再编码一次），可复用同一份序列化。

**每个请求：** 指标与 SSE 分帧已经不是瓶颈（SSE 逐事件 `model_dump_json` 配合 16ms 合并是合理的）；前端 `clampContextMessages` 在 `while` 里反复 `totalChars`、`loadContextMessages` 每轮全量读会话，是 O(n²) 的候选。

## 4. 顶级工程师会先改的三件

1. **TTFT 前把两条 Lua 合成一条**（2–3 天）：对话限流与在途流占槽仍是每轮各一次 Redis 往返；模型快照已改成默认 5 秒的进程内缓存并在 admin 写入后主动失效，这两条 Lua 是下一处可合并的串行往返。合并后每轮少一次往返，降级与失败关闭语义保持不变。
2. **pull 侧只序列化一次**（小改动）：`_payload_size` 为字节上限把每条消息的 payload 编码一次，`MessageOut` 再编码一次；让字节截断与响应共用同一份编码，省掉一次全量编码，不改协议、不动游标。可回滚，且直接接在刚落地的批量 upsert 后面。
3. **服务端历史权威**（原估 2–4 周）：重建路径已灰度（`CHAT_SERVER_HISTORY_ENABLED`，默认关），`sync_head` 选路与未同步尾部规则已跑通；但要成为权威，还需切默认、补上全量重建与服务端窗口管理，并退掉 40 万字符回放、token 估算、anchor 钳制、审批验签四笔债。风险最高，收益也最大。

## 5. 这轮实际落地

- token 估算 UTF-8 字节分类（46–53×）与 4 字节非密集字符修正；
- 历史预算计入 `tool_call_id` / `tool_name`（堵住 19 万 token 的预检绕过）；
- 流无终态结果不再冒充 `done`；
- 同步发号改为按块分配（200 行 push 的发号往返从 ~600 次降到 4 次）；NaN/Infinity 毒丸拒绝；墓碑回收与 push 统一锁顺序；
- 窗口下界 4096 + 上游脏值钳制；保留请求头/超长值拒绝；
- 会话撤销标记（堵住迟到回填的 60 秒窗口；Redis 往返从「命中 2 次、未命中 4 次」压到「命中 1 次、未命中 2 次」）；
- SSE 名额释放挂到响应生命周期；413 留痕；
- reaper 回收前复查活动时间；`destroy_failed` 可被 reset 重抢、不再被心跳跳过；
- MCP 截断严格不超 limit；IPv6 zone id / IPv4-translated 不再绕过元数据拦截；
- agent 装配期 httpx 客户端可统一关闭；S3 `get_bytes` 有上限；
- 删除 `_next_version` / `_next_seq` 死代码。

**后续落地（2026-12-13，超出本文快照）：**

- push 批量 upsert：会话与消息各一条多值 `INSERT ... ON CONFLICT DO UPDATE ... RETURNING`（`f71b985`）；
- 跨进程同步唤醒：`RedisNotifier` 成为默认实现（`293f169`）；
- 同批删除回补会话配额（`e3460d8`）；pull 的水位与行查询快照竞态修复（`760c8d8`）；
- 模型快照默认 5 秒进程内缓存 + admin 写失效（`e75a23e`）；
- step-up 再认证（`46110ee`）；
- 服务端历史重建灰度，默认关（`f6c02fe`）。

## 6. 明确没做（避免假装完成）

- 服务端历史权威：只落了默认关闭的重建灰度（`CHAT_SERVER_HISTORY_ENABLED`），客户端仍全量回放，sync 仍是镜像而非唯一权威。
- 前端 workspace 化去重：两份前端仍有同名重复组件与工具函数，属结构性重构，收益是维护成本而非运行性能。
- 权限落库（每会话一行 + 版本）：step-up 已把 `execute` / `manage` / `dangerous` 收紧到近期再认证，但权限仍由请求体声明后用 `PERMISSION_CEILING` 求交，尚未变成每会话持久化的用户意图。
