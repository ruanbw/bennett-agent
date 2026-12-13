# Bennett Agent

一个**自托管、可审批**的 AI Agent 执行环境：模型不只会聊天，还能在每用户隔离的机器上写脚本、跑命令、改文件，把真实输出贴回来；读取、写入、执行、联网、外部工具按能力授权，越出授权范围的调用会在执行前停下来等你批准。

不是「聊天套壳 + 一个代码块」：执行环境是一台独立的机器，权限判定在服务端，审批回执带签名。后端 FastAPI + SSE，前端 React 19，所有模型走 OpenAI 兼容端点——接哪家、开哪些、到什么角色能用，由你在后台按模型决定。

完整文档（上手、配置、架构、运维）：**[ruanbw.github.io/bennett-agent](https://ruanbw.github.io/bennett-agent/)**

## 演示

一个真实任务 → 模型先停下来等你批准 → 在沙箱里写脚本并执行 → 展开工具轨迹看路径、退出码与逐行输出 → 打开「我的电脑」确认机器已就绪 → 追问确认工作区还在。全程真实链路，没有剪辑。

[![用户端演示](docs/public/demo/cover.png)](https://ruanbw.github.io/bennett-agent/demo/)

不点也能看个大概（GIF 预览，正文文字比 MP4 糊）：

![用户端演示](docs/public/demo/demo.gif)

管理端与后端（提供商与模型维护、用户与角色、OpenAPI、就绪探针、Prometheus 指标）：[**播放**](https://ruanbw.github.io/bennett-agent/demo/#admin) · [封面](docs/public/demo-admin/cover.png)

## 能做什么

- **隔离执行**：每个用户一台独立执行环境（OpenSandbox；本地 Docker，生产可切 K8s + Firecracker）。命令逐条审计、输出限长、回收前可导出工作区；心跳续命，空闲/到期自动回收。
- **权限是服务端闸门**：按会话选「每次询问 / 标准 / 自动执行」，或逐项授权（读取、写入、执行命令、联网、外部工具、环境管理、高风险）。越出授权范围的调用会在执行前停下来问你；审批回执绑定工具、参数、会话与用户，客户端伪造不了。
- **模型与部署自主**：内置 OpenAI、Anthropic、Google、DeepSeek、Kimi、通义千问、智谱、OpenRouter、Groq、xAI、硅基流动等预设，也能接 Ollama / LM Studio；Key 加密落库；每个模型可设最低可用角色（普通用户 / 管理员 / 超级管理员）与是否支持图片，前台只看到自己有权使用的模型。
- **工具是受管能力**：联网搜索、沙箱代码执行、澄清提问、任务清单，以及通过 MCP 动态接入的外部工具；每个工具带分类、风险等级、所需权限与超时。
- **上下文自己管**：每轮估算用量，超了先截断超长单条、再把旧轮次折叠成摘要，并且明确告诉你「刚才那段被压缩了」——不装没事发生。
- **模型挂了能兜住**：主模型 5xx / 429 / 超时自动切备用模型继续。
- **图片与文件**：PNG/JPEG/GIF/WebP 图片与 UTF-8 文本文件；原件存对象存储、消息只带引用，历史回放与多设备同步不丢图。
- **多设备但不依赖服务器历史**：会话先落 IndexedDB，断网不丢；登录后通过增量同步在多设备间保持一致。（进入应用本身需要联网确认登录态。）
- **单部署多用户**：HttpOnly Cookie 会话，`user` / `admin` / `superadmin` 三档；一个部署服务一个团队或一台机器。

## 适合谁

**适合**：3–50 人、有隐私或内网要求的团队；想让 AI 真正执行代码、处理文件，而不是只回一段文本；需要「动数据前必须批准」的审计边界；愿意自己运维一套服务。

**不适合**：想要开箱即用 SaaS 的团队；需要合规认证的企业；只需要聊天 UI、不打算让模型执行任何东西的部署。

## 怎么部署

默认是单机 Docker Compose：PostgreSQL + Redis + S3 兼容存储 + 后端；沙箱可选，`SANDBOX_ENABLED=false` 时不会装配执行工具。生产要上 K8s + Firecracker 时再切 OpenSandbox 的远端形态——它不是起步前提。

## 几个刻意的取舍

- **单部署多用户**：一个部署服务一个团队或一台机器；权限边界只有 `user` / `admin` / `superadmin` 三档。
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
