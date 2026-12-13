# Bennett Agent

一个**自托管**的多租户 AI 对话助手：模型不只会聊天，还能在自己的一台隔离机器上写脚本、跑命令、把真实输出贴回来；凡是要动你数据的操作，都要先得到你的点头。

后端是 FastAPI + SSE 流式，前端 React 19，配一套独立的管理后台。所有模型走 OpenAI 兼容端点，接哪家、开哪些、谁能用，由你在后台决定。

完整文档（上手、配置、架构、运维）：**[ruanbw.github.io/bennett-agent](https://ruanbw.github.io/bennett-agent/)**

## 演示

换模型 → 提问 → 模型在沙箱里写脚本并执行 → 展开工具轨迹看路径与退出码 → 查上下文还剩多少 → 追问确认工作区还在。全程真实链路，没有剪辑。

[![用户端演示](docs/public/demo/cover.png)](https://ruanbw.github.io/bennett-agent/demo/)

不点也能看个大概（GIF 预览，正文文字比 MP4 糊）：

![用户端演示](docs/public/demo/demo.gif)

管理端与后端（提供商与模型维护、用户与角色、OpenAPI、就绪探针、Prometheus 指标）：[**播放**](https://ruanbw.github.io/bennett-agent/demo/#admin) · [封面](docs/public/demo-admin/cover.png)

## 能做什么

- **模型与提供商自主**：一个后台管全部上游——OpenAI、Anthropic、Google、DeepSeek、Kimi、通义千问、智谱、OpenRouter、Groq、xAI、硅基流动等内置预设，也能接 Ollama / LM Studio 跑本地模型。Key 加密落库，前台按人按模型开关。
- **图片和文件能直接发**：输入框支持选择、拖拽、粘贴 PNG/JPEG/GIF/WebP 图片与 UTF-8 文本文件（txt/md/csv/json/log/yml/yaml/xml/tsv）。原件存对象存储、消息只带引用，历史回放与多设备同步都不会丢图。
- **工具是认真的**：联网搜索、沙箱里跑代码、向用户澄清提问、多步任务清单，以及通过 MCP 动态接进来的外部工具。
- **权限按能力算，不看模型自觉**：按会话选「每次询问 / 标准 / 自动执行」，或逐项勾权限（读取、写入、执行命令、联网、外部工具、环境管理、高风险）。越出授权范围的调用会在执行前停下来问你，批准一次或本次会话放行。
- **每个人的机器是分开的**：每个用户一台隔离执行环境（OpenSandbox；本地 Docker，生产 K8s + Firecracker），心跳续命、到期自动回收。
- **上下文自己管**：每轮生成前估算用量，超了先截断超长单条、再把旧轮次折叠成摘要，并且明确告诉你「刚才那段被压缩了」——不装没事发生。
- **模型挂了能兜住**：主模型 5xx / 429 / 超时自动切备用模型继续。
- **本地优先**：会话先落 IndexedDB，断网不丢；登录后通过增量同步在多设备间保持一致。（进入应用本身需要联网确认登录态。）
- **多租户与权限**：HttpOnly Cookie 会话，`user` / `admin` / `superadmin` 三档。

## 几个刻意的取舍

- **服务端不存对话状态**，历史由客户端回放：实例可以随意水平扩，代价是审批只能按轮分段（停下来问你 → 你决定 → 再发起一轮）。
- **权限是服务端闸门判定的**，不是让模型自己判断该不该问；审批回执带签名，客户端编不出来。
- **上下文估算不接分词器**：要的是量级，且「估多了」是安全方向——宁可早一点压缩，也不要撞上游 400。
- **不追求「全自动」**：默认档位就是该问就问。能放开的东西一键放开，但不该是默认。

## 技术栈

Python 3.10+ / FastAPI / PydanticAI / LiteLLM / SQLAlchemy(asyncpg) · React 19 / Vite / TypeScript / Tailwind 4 / Dexie · PostgreSQL 17 · Redis 7 · S3 协议对象存储 · OpenSandbox。

## 文档

- **[指南](https://ruanbw.github.io/bennett-agent/guide/)**：装环境、本地跑起来、配置项、生产部署
- **[功能](https://ruanbw.github.io/bennett-agent/features/)**：对话与 SSE、工具系统、沙箱、上下文预算、模型容灾、账号与同步
- **[设计](https://ruanbw.github.io/bennett-agent/design/)**：一次对话的完整链路、数据模型、API 契约、安全设计
- **[运维](https://ruanbw.github.io/bennett-agent/ops/)**：测试体系、可观测性、故障排查

## License

[MIT](LICENSE)
