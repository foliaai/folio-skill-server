# skill-service

技能与 MCP 服务的统一管理面（独立进程，独占 MySQL，对外暴露 REST API），同时作为 **MCP 网关**：
外部 MCP 服务的连接与凭证只存在于本服务，首页（agent-server）与知识库对话（AKS）通过内部接口列工具、调工具。

支持三类 MCP 服务：远程的 **Streamable HTTP** 与 **SSE**，以及在本服务所在服务器上运行的 **本地 stdio**
（见下文「本地 stdio 服务」）。管理员添加后对全员可用。

## 启动

```bash
cd skill-service
cp .env.example .env  # 配置 MySQL、MinIO、认证、MCP 网关
uv run uvicorn main:app --reload --host 0.0.0.0 --port 8001
```

启动时自动建表（幂等）：`skill` / `skill_state` / `skill_version` / `mcp_server` / `mcp_tool` / `mcp_version`。
MCP 网关初始化失败不阻断技能服务，MCP 接口返回 503。

## 测试

```bash
uv sync --frozen
uv run pytest                                   # 默认：内存仓储 + 进程内演示服务 + 真实 HTTP 与 stdio 传输，不需要 MySQL
# 原生 SQL 的集成测试（可选）：对一张一次性 MySQL 运行
MCP_TEST_MYSQL_URL='mysql+pymysql://root:test@127.0.0.1:3306/mcp_test?charset=utf8mb4' \
  uv run pytest tests/test_mcp_repo_mysql.py
```

stdio 的用例会拉起真实的子进程（`tests/stdio_servers/demo_server.py`），覆盖进程复用、并发上限、崩溃恢复、
调用超时与回收；降权启动只验证它产出的启动参数——macOS 上做不了降权，降权本身在 Linux 容器里验证。

## API

| 方法 & 路径 | 用途 | 权限 |
|---|---|---|
| `GET /health` | 健康检查 | 无 |
| `GET /skills/descriptors` | 拉取全部 descriptor + 版本号（各后端读路径） | 无 |
| `GET /skills` | 列出全部技能（侧栏 + slash 自动补全） | 无 |
| `GET /skills/{name}` | 技能详情（含正文） | 无 |
| `POST /skills` | 创建自定义技能 | 登录 |
| `PUT /skills/{name}` | 编辑自定义技能 | 登录 |
| `PATCH /skills/{name}/enabled` | 启用/停用 | 登录 |
| `DELETE /skills/{name}` | 删除自定义技能（同时删除 MinIO 封面与 MySQL 记录） | 登录 |
| `GET /skills/{name}/cover` | 读取封面图片（从 MinIO 回源） | 无 |
| `POST /skills/{name}/cover` | 上传封面（写入 MinIO，地址记入 skill 表） | 登录 |
| `DELETE /skills/{name}/cover` | 删除封面（MinIO 对象 + MySQL 封面列） | 登录 |
| `GET /mcp-servers` | MCP 服务列表（`can_manage` 标明当前用户能否管理） | 登录 |
| `GET /mcp-servers/{name}` | MCP 服务详情（含工具清单） | 登录 |
| `POST /mcp-servers/test` | 测试一份配置（不保存），返回发现的工具；本地 stdio 首次启动可能要下载依赖，耗时较长 | 管理员 |
| `POST /mcp-servers` | 新增 MCP 服务：连接成功并拉到工具清单才保存 | 管理员 |
| `PUT /mcp-servers/{name}` | 编辑 MCP 服务（地址、请求头、环境变量留空表示沿用已保存的值） | 管理员 |
| `PATCH /mcp-servers/{name}/enabled` | 启用 / 停用（停用后两处对话立刻拿不到其工具） | 管理员 |
| `POST /mcp-servers/{name}/refresh` | 重新拉取工具清单（保留各工具的启停状态） | 管理员 |
| `PATCH /mcp-servers/{name}/tools/{tool}/enabled` | 单独启用 / 关闭某个工具 | 管理员 |
| `DELETE /mcp-servers/{name}` | 删除 MCP 服务及其工具清单 | 管理员 |
| `GET /internal/mcp/tools` | 已启用服务的已启用工具 + 版本号（供 AKS / agent-server 拉取） | 服务令牌 |
| `POST /internal/mcp/call` | 代理一次外部工具调用 | 服务令牌 |

**鉴权**：验签 folio-auth-server 签发的 RS256 JWT（`Authorization: Bearer <JWT>`）。
"登录"只要求有效凭证；"管理员"满足其一即可：JWT 的 `role` ∈ `FOLIO_AUTH_ADMIN_ROLES`，或 `user_id` ∈ `FOLIO_AUTH_ADMIN_USER_IDS`。
读接口保持开放：AKS 不带凭证调用，封面还要供 `<img>` 直接加载。

**内部接口**：请求头 `X-Folio-Service-Token: <MCP_SERVICE_TOKEN>`，并以 `X-Folio-User-Id` 转交终端用户（仅用于审计）。
未配置令牌时内部接口返回 503。

**MCP 工具命名**：对话侧看到的工具全名固定为 `mcp_<服务标识>__<工具名>`，与两处对话的内置工具不会重名。

## 本地 stdio 服务

stdio 意味着在本服务所在的服务器上运行管理员填入的命令（通常是 `npx -y <包名>` 或 `uvx <包名>`），
所以运行环境与隔离是一起做的：

- **降权运行**：命令一律经 `setpriv` 以专用低权限系统用户 `mcp` 启动（镜像内置，无登录 shell），清空附加组并设置
  `--no-new-privs`。做不到降权就拒绝启动，不会退回以 root 运行：非 Linux、非 root、缺 `setpriv`、缺 `mcp` 用户，
  任何一条不满足都会在「测试连接」时报出原因。
- **环境白名单**：子进程只拿到 `HOME`（`/home/mcp`）、`USER`、`LOGNAME`、系统默认 `PATH`、语言与时区变量，
  以及该服务自己配置的环境变量；**不继承本服务的环境**（里面有数据库、MinIO、服务令牌等凭证）。
- **生命周期**：惰性启动，启动超时 60 秒（首次运行要下载依赖）；每个服务最多 2 个常驻进程，闲置 10 分钟后回收；
  停用、删除、改配置、服务关闭时回收。进程在调用期间退出不进冷却（换一个进程即可），60 秒内退出 3 次才暂停重试 30 秒。
  单次调用超时会回收该进程，但不连累同一服务的其他工具。
- **镜像**：带 node 22 与 npm/npx（`Dockerfile` 从 `node:22-bookworm-slim` 拷贝）、uv/uvx；`mcp` 用户的家目录
  可写，供 npm 与 uv 存放缓存。

**运维前提**：`npx` 与 `uvx` 首次运行要从包仓库下载依赖。服务器访问不了外网时，在该服务的「环境变量」里配置镜像源
（npm 用 `npm_config_registry`，uv 用 `UV_DEFAULT_INDEX`）或预先安装。这一点取决于服务器所在网络，需要部署时确认。

**本地开发**：macOS 上直接 `uv run` 起本服务时 stdio 服务会被拒绝（只支持 Linux）。根目录 `docker-compose.dev.yml`
里的 `skill` 容器是 Linux root，可用；改过 `Dockerfile.dev` 后要重新构建镜像，在 compose 文件所在目录执行
`docker compose -f docker-compose.dev.yml up -d --build skill`。

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MYSQL_HOST` | `127.0.0.1` | MySQL 主机 |
| `MYSQL_PORT` | `3306` | MySQL 端口 |
| `MYSQL_USER` | `root` | MySQL 用户 |
| `MYSQL_PASSWORD` | `` | MySQL 密码 |
| `MYSQL_DATABASE` | `default` | 数据库名；同时作为封面对象键的租户前缀 |
| `MINIO_ENDPOINT` | — | MinIO 地址，如 `host:9000` |
| `MINIO_BUCKET` | — | 封面所在 bucket |
| `MINIO_ACCESS_KEY` | — | MinIO Access Key |
| `MINIO_SECRET_KEY` | — | MinIO Secret Key |
| `MINIO_SECURE` | `false` | 是否 HTTPS |
| `AUTH_SERVER_URL` | `http://localhost:8003` | folio-auth-server 地址，用于推导 JWKS 端点 `<地址>/api/auth/jwks` |
| `FOLIO_AUTH_JWKS_URL` | （由上式推导） | 直接指定 JWKS 端点，优先于 `AUTH_SERVER_URL` |
| `FOLIO_AUTH_ADMIN_ROLES` | `admin` | 视为管理员的角色集合（逗号分隔） |
| `FOLIO_AUTH_ADMIN_USER_IDS` | 空 | 管理员 user_id 白名单（逗号分隔）；首个管理员授角色前使用 |
| `APP_ENV` | — | `development` / `production`；`production` 下 `DEV_AUTH_BYPASS` 硬拒绝 |
| `MCP_SERVICE_TOKEN` | 空 | 内部接口的服务令牌；与同环境的 AKS、agent-server 一致 |
| `MCP_SECRET_KEY` | 空 | MCP 凭证落盘加密的 Fernet 密钥；未配置时 MCP 的增删改被拒绝 |

本地联调（没有 auth-server 时）：在仓库根目录的 `.env` 里加 `DEV_AUTH_BYPASS=1`，无凭证请求以 `dev-user`（管理员）身份放行。生产容器里没有这个文件，开关无法被 env_file 意外打开。
