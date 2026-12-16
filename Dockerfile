# 基础镜像引用（FROM / COPY --from 的 python/node）全锁 digest：镜像加速站对漂移 tag 的
# 旧 digest 会 404（2026-12-16 prd/JP 部署事故根因），升级基础镜像时换 digest
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

WORKDIR /app

# libstdc++6 / libatomic1：node 二进制的动态链接依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libffi-dev \
    libstdc++6 \
    libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# node 与 npm/npx：本地 stdio 型 MCP 服务靠它们启动（npx -y xxx）。
# 只拷贝二进制与 npm 包目录，不引入 node 镜像的其余内容
COPY --from=node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# stdio 子进程的专用低权限用户（mcp_manager.stdio_blocker 会核对它是否存在）。
# 家目录必须可写：npm / uv 把缓存放在这里。不给登录 shell
RUN groupadd --system mcp \
    && useradd --system --gid mcp --create-home --home-dir /home/mcp --shell /usr/sbin/nologin mcp

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock ./
COPY third_party/ ./third_party/

RUN uv sync --frozen --no-dev

COPY . .

CMD ["uv", "run", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001"]
