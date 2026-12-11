-- Migration: MCP 服务 / 工具清单 / 版本号 三张新表
-- Date: 2026-11-26
-- 说明: skill-server 作为"技能 + MCP 服务"的统一管理面与 MCP 网关。连接与凭证集中在这里，
--       AKS 与 agent-server 通过内部接口列工具、调工具，不持有任何外部服务的凭证。
-- 影响: 新建 mcp_server、mcp_tool、mcp_version；不改动任何既有表
-- 注意: 刻意不使用外键——线上与开发的数据库账号没有 REFERENCES 权限，带外键的建表语句会失败。
--       "删除服务时一并删除其工具"由 McpRepository.delete_server 在同一事务里显式完成。
-- 执行: 无需手工执行——服务启动时 McpRepository.ensure_tables() 自动建表（幂等）。
--       本文件仅作为 schema 的权威记录，供审阅与回滚参考。
-- 回滚:
--   DROP TABLE mcp_tool;
--   DROP TABLE mcp_server;
--   DROP TABLE mcp_version;

CREATE TABLE IF NOT EXISTS mcp_server (
    id              BIGINT PRIMARY KEY AUTO_INCREMENT,
    name            VARCHAR(64) NOT NULL UNIQUE COMMENT '标识，创建后不可改；工具全名 mcp_<name>__<tool>',
    display_name    VARCHAR(128) NOT NULL COMMENT '显示名称',
    description     VARCHAR(1024) NOT NULL DEFAULT '' COMMENT '描述',
    transport       VARCHAR(32) NOT NULL COMMENT 'streamable_http | sse | stdio',
    command         VARCHAR(512) NULL COMMENT 'stdio：启动命令',
    args            JSON NULL COMMENT 'stdio：命令参数 JSON 数组',
    secrets_enc     TEXT NULL COMMENT 'Fernet 加密的 {url, headers, env}',
    timeout_ms      INT NOT NULL DEFAULT 30000 COMMENT '单次调用超时（毫秒）',
    enabled         BOOLEAN NOT NULL DEFAULT TRUE COMMENT '启用后其工具对两处对话可见',
    status          VARCHAR(16) NOT NULL DEFAULT 'unchecked' COMMENT 'ok | error | unchecked',
    last_error      VARCHAR(1024) NULL COMMENT '最近一次连接失败原因',
    last_checked_at DATETIME NULL COMMENT '最近一次连通性检查时间',
    created_by      VARCHAR(64) NOT NULL DEFAULT '' COMMENT '创建者 user_id',
    created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS mcp_tool (
    id            BIGINT PRIMARY KEY AUTO_INCREMENT,
    server_id     BIGINT NOT NULL COMMENT '所属 mcp_server.id',
    name          VARCHAR(128) NOT NULL COMMENT 'MCP 服务端上报的工具名',
    title         VARCHAR(256) NULL COMMENT '展示名',
    description   TEXT NULL COMMENT '工具说明（来自外部服务，属于不可信输入）',
    input_schema  JSON NOT NULL COMMENT '参数 JSON Schema',
    annotations   JSON NULL COMMENT 'MCP annotations（readOnlyHint / destructiveHint 等）',
    enabled       BOOLEAN NOT NULL DEFAULT TRUE COMMENT '可单独关闭某个工具',
    updated_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uk_mcp_tool_server_name (server_id, name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS mcp_version (
    id          INT PRIMARY KEY DEFAULT 1,
    version     INT NOT NULL DEFAULT 0 COMMENT '版本号，每次服务或工具变更递增',
    updated_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

INSERT INTO mcp_version (id, version)
SELECT 1, 0
FROM DUAL
WHERE NOT EXISTS (SELECT 1 FROM mcp_version WHERE id = 1);
