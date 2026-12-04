# secrets/ — 生产密钥的宿主侧目录

这个目录装的是**给 docker compose 挂进容器的密钥文件**（`docker-compose.secrets.yml`）。
每个文件对应一个配置项，内容是**裸值**：不要写 `AUTH_SECRET=...`，不要加引号，
不要写 YAML；一行就是值本身（结尾的换行会被去掉）。

## 为什么是文件而不是 `.env`

`.env` 里的值会变成**容器进程环境变量**，于是 `docker inspect`、`/proc/1/environ`、
崩溃转储、以及容器内任意子进程都能读到明文。文件挂载把可见面收敛到「宿主上一个权限
600 的文件 + 容器内一个只读挂载点」，这是能审计的。背景见 `docker-compose.secrets.yml`
顶部注释与 `docs/guide/deployment.md`。

## 文件清单

| 文件 | 对应的配置项 | 说明 |
| --- | --- | --- |
| `auth_secret` | `AUTH_SECRET` | 必填。≥32 字符强随机串；同时是库里提供商 API Key 的加密密钥 |
| `provider_key_secret` | `PROVIDER_KEY_SECRET` | 建议填（独立轮换）。留空文件 = 回退 `AUTH_SECRET` |
| `database_url` | `DATABASE_URL` | 必填。库连接串，必须 `postgresql+asyncpg://` 开头，内嵌的库口令要与 `postgres_` 那个文件一致 |
| `litellm_api_key` | `LITELLM_API_KEY` | 模型网关密钥；网关不需要鉴权时留空文件 |
| `tavily_api_key` | `TAVILY_API_KEY` | 联网搜索；不启用就留空文件（占位值会被当成未配置） |
| `s3_access_key` | `S3_ACCESS_KEY` | 对象存储 access key |
| `s3_secret_key` | `S3_SECRET_KEY` | 对象存储 secret key |
| `postgres_<pw>` | ——（Postgres 的 `POSTGRES_PASSWORD_FILE` 读的就是它） | Postgres 首次初始化时设置的库口令，见下 |

文件名必须与 `Settings` 的**字段名**同名（大小写不敏感）：`auth_secret` 对应字段
`auth_secret`，也就是环境变量 `AUTH_SECRET`。写错名字不会报错，只会表现为
「这一项没生效」——所以改文件名时同步改 `docker-compose.secrets.yml` 里的 `secrets:`。

`postgres_<pw>` 这个文件名里的 `<pw>` 是仓库里的占位符方案，实际部署时用
`scripts/setup_secrets.sh` 生成，脚本会把真正的名字告诉你。**它必须与
`database_url` 里的口令一致**，否则应用连不上库（症状是 `/health/ready` 里
`database` 项失败，而 Postgres 容器本身健康）。

> 改 `postgres_<pw>` **不会**修改已经有数据的卷里 Postgres 的密码——官方镜像只在
> 数据目录为空时读它。已有部署请保持原值，或在库里显式 `ALTER USER`。

## 生成

```bash
bash scripts/setup_secrets.sh
```

脚本会创建缺的文件、写随机值、并 `chmod 600`。已有的文件不会被覆盖。
单独生成一个值：

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
```

## 权限

```bash
chmod 600 secrets/*
chmod 700 secrets
```

宿主侧权限是这个方案唯一的强制点：挂进容器后 compose 以只读方式挂载，但**读的权限
来自宿主文件**。别把整个仓库 `chmod -R 777`。

## 不要提交

`.gitignore` 忽略 `secrets/*`，只放行本文件（`!secrets/README.md`）。提交前自查：

```bash
git status --short secrets/     # 只应该看到 README.md
```

## 不用这个目录会怎样

不叠加 `docker-compose.secrets.yml` 时，这个目录完全不参与（`docker compose up -d`
只起依赖、按 `.env` 走），所以本地开发不受影响。生产请用：

```bash
docker compose -f docker-compose.yml -f docker-compose.secrets.yml --profile app up -d --build
```

## 密钥轮换

文件是**启动时**读的，改完要重启对应容器：

```bash
docker compose -f docker-compose.yml -f docker-compose.secrets.yml --profile app up -d --force-recreate app
```

轮换 `auth_secret` 之前先读一遍 `docs/guide/configuration.md` 里
「`AUTH_SECRET` 兼作 API Key 加密密钥」那段：它会让已加密的提供商 API Key 解不开，
需要到管理后台重填（或用 `scripts/rotate_provider_keys.py` 平滑轮换）。
