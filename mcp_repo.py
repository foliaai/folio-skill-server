#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""MCP 服务与工具清单的 MySQL 持久化。

三张表：
    mcp_server   受管的 MCP 服务（标识、传输方式、凭证密文、启停、连通状态）
    mcp_tool     工具清单快照（连接成功时拉取；每个工具可单独启停）
    mcp_version  单行版本号——AKS / agent-server 据此判断本地缓存是否过期（与 skill_version 同构）

刻意不使用外键：线上与开发的数据库账号只有 SELECT/INSERT/UPDATE/DELETE/CREATE/DROP/INDEX/ALTER，
没有 REFERENCES 权限，带外键的建表语句会直接失败（技能表同样没有外键）。
"删除服务时一并删除其工具"由 delete_server 在同一事务里显式完成。

session 由调用方注入；建表走 ensure_tables()（CREATE TABLE IF NOT EXISTS），
同内容的 SQL 记录在 scripts/mysql/migrations/ 下供人工执行与回滚参考。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session

SessionFactory = Callable[[], Session]

TRANSPORTS = ("streamable_http", "sse", "stdio")
STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_UNCHECKED = "unchecked"

# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------

MCP_SERVER_TABLE_DDL = """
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
"""

MCP_TOOL_TABLE_DDL = """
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
"""

MCP_VERSION_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS mcp_version (
    id          INT PRIMARY KEY DEFAULT 1,
    version     INT NOT NULL DEFAULT 0 COMMENT '版本号，每次服务或工具变更递增',
    updated_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


# ---------------------------------------------------------------------------
# 记录类型
# ---------------------------------------------------------------------------


@dataclass
class McpServerRecord:
    """mcp_server 一行。secrets_enc 是密文，明文只由 McpService 解密后使用。"""

    name: str
    display_name: str = ""
    description: str = ""
    transport: str = "streamable_http"
    command: Optional[str] = None
    args: List[str] = field(default_factory=list)
    secrets_enc: str = ""
    timeout_ms: int = 30000
    enabled: bool = True
    status: str = STATUS_UNCHECKED
    last_error: Optional[str] = None
    last_checked_at: Optional[datetime] = None
    created_by: str = ""
    id: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


@dataclass
class McpToolRecord:
    """mcp_tool 一行"""

    server_id: int
    name: str
    input_schema: Dict[str, Any]
    title: str = ""
    description: str = ""
    annotations: Optional[Dict[str, Any]] = None
    enabled: bool = True
    updated_at: Optional[datetime] = None


@dataclass
class McpServerStats:
    """列表页用：每个服务的工具数与启用工具数"""

    server_id: int
    tool_count: int
    enabled_tool_count: int


def _loads(raw: Any, default: Any) -> Any:
    """MySQL 的 JSON 列经 pymysql 返回 str；兼容已是对象的情况"""
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _row_to_server(row) -> McpServerRecord:
    return McpServerRecord(
        id=row.id,
        name=row.name,
        display_name=row.display_name or "",
        description=row.description or "",
        transport=row.transport,
        command=row.command,
        args=_loads(row.args, []),
        secrets_enc=row.secrets_enc or "",
        timeout_ms=int(row.timeout_ms or 30000),
        enabled=bool(row.enabled),
        status=row.status or STATUS_UNCHECKED,
        last_error=row.last_error,
        last_checked_at=row.last_checked_at,
        created_by=row.created_by or "",
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _row_to_tool(row) -> McpToolRecord:
    return McpToolRecord(
        server_id=int(row.server_id),
        name=row.name,
        title=row.title or "",
        description=row.description or "",
        input_schema=_loads(row.input_schema, {"type": "object", "properties": {}}),
        annotations=_loads(row.annotations, None),
        enabled=bool(row.enabled),
        updated_at=row.updated_at,
    )


_SERVER_COLUMNS = (
    "id, name, display_name, description, transport, command, args, secrets_enc, "
    "timeout_ms, enabled, status, last_error, last_checked_at, created_by, created_at, updated_at"
)
_TOOL_COLUMNS = "server_id, name, title, description, input_schema, annotations, enabled, updated_at"


# ---------------------------------------------------------------------------
# Repository
# ---------------------------------------------------------------------------


class McpRepository:
    """MCP 服务 / 工具清单 / 版本号的读写。同步实现，路由层用 asyncio.to_thread 调用。"""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def ensure_tables(self) -> None:
        session = self._session_factory()
        try:
            session.execute(text(MCP_SERVER_TABLE_DDL))
            session.execute(text(MCP_TOOL_TABLE_DDL))
            session.execute(text(MCP_VERSION_TABLE_DDL))
            existing = session.execute(
                text("SELECT version FROM mcp_version WHERE id = 1")
            ).first()
            if existing is None:
                session.execute(text("INSERT INTO mcp_version (id, version) VALUES (1, 0)"))
            session.commit()
            logger.info("mcp 相关表已就绪 (mcp_server, mcp_tool, mcp_version)")
        except Exception as e:
            session.rollback()
            logger.error(f"创建 mcp 表失败: {e}")
            raise
        finally:
            session.close()

    # ------------------------------------------------------------------
    # 服务
    # ------------------------------------------------------------------

    def list_servers(self) -> List[McpServerRecord]:
        session = self._session_factory()
        try:
            rows = session.execute(
                text(f"SELECT {_SERVER_COLUMNS} FROM mcp_server ORDER BY id")
            ).all()
            return [_row_to_server(row) for row in rows]
        finally:
            session.close()

    def get_server(self, name: str) -> Optional[McpServerRecord]:
        session = self._session_factory()
        try:
            row = session.execute(
                text(f"SELECT {_SERVER_COLUMNS} FROM mcp_server WHERE name = :name"),
                {"name": name},
            ).first()
            return _row_to_server(row) if row is not None else None
        finally:
            session.close()

    def create_server(self, rec: McpServerRecord) -> int:
        session = self._session_factory()
        try:
            result = session.execute(
                text(
                    "INSERT INTO mcp_server (name, display_name, description, transport, "
                    "command, args, secrets_enc, timeout_ms, enabled, status, last_error, "
                    "last_checked_at, created_by) VALUES (:name, :display_name, :description, "
                    ":transport, :command, :args, :secrets_enc, :timeout_ms, :enabled, :status, "
                    ":last_error, :last_checked_at, :created_by)"
                ),
                {
                    "name": rec.name,
                    "display_name": rec.display_name,
                    "description": rec.description,
                    "transport": rec.transport,
                    "command": rec.command,
                    "args": json.dumps(rec.args, ensure_ascii=False) if rec.args else None,
                    "secrets_enc": rec.secrets_enc or None,
                    "timeout_ms": rec.timeout_ms,
                    "enabled": rec.enabled,
                    "status": rec.status,
                    "last_error": rec.last_error,
                    "last_checked_at": rec.last_checked_at,
                    "created_by": rec.created_by,
                },
            )
            session.commit()
            return int(result.lastrowid)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def update_server(self, rec: McpServerRecord) -> None:
        """按 name 更新可变字段（name / created_by / created_at 不变）。"""
        session = self._session_factory()
        try:
            result = session.execute(
                text(
                    "UPDATE mcp_server SET display_name = :display_name, description = :description, "
                    "transport = :transport, command = :command, args = :args, "
                    "secrets_enc = :secrets_enc, timeout_ms = :timeout_ms, enabled = :enabled, "
                    "status = :status, last_error = :last_error, last_checked_at = :last_checked_at "
                    "WHERE name = :name"
                ),
                {
                    "name": rec.name,
                    "display_name": rec.display_name,
                    "description": rec.description,
                    "transport": rec.transport,
                    "command": rec.command,
                    "args": json.dumps(rec.args, ensure_ascii=False) if rec.args else None,
                    "secrets_enc": rec.secrets_enc or None,
                    "timeout_ms": rec.timeout_ms,
                    "enabled": rec.enabled,
                    "status": rec.status,
                    "last_error": rec.last_error,
                    "last_checked_at": rec.last_checked_at,
                },
            )
            if result.rowcount == 0:
                session.rollback()
                raise LookupError(rec.name)
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def set_server_enabled(self, name: str, enabled: bool) -> None:
        session = self._session_factory()
        try:
            result = session.execute(
                text("UPDATE mcp_server SET enabled = :enabled WHERE name = :name"),
                {"name": name, "enabled": enabled},
            )
            if result.rowcount == 0:
                session.rollback()
                raise LookupError(name)
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def set_server_status(self, name: str, status: str, error: Optional[str]) -> None:
        session = self._session_factory()
        try:
            session.execute(
                text(
                    "UPDATE mcp_server SET status = :status, last_error = :error, "
                    "last_checked_at = :checked_at WHERE name = :name"
                ),
                {"name": name, "status": status, "error": (error or "")[:1024] or None,
                 "checked_at": datetime.now()},
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def delete_server(self, name: str) -> None:
        """删除服务及其工具清单（没有外键，级联删除在这里显式完成，同一事务）。"""
        session = self._session_factory()
        try:
            result = session.execute(
                text("DELETE FROM mcp_server WHERE name = :name"), {"name": name}
            )
            if result.rowcount == 0:
                session.rollback()
                raise LookupError(name)
            session.execute(
                text("DELETE FROM mcp_tool WHERE server_id NOT IN (SELECT id FROM mcp_server)")
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

    def replace_tools(self, server_id: int, tools: List[McpToolRecord]) -> None:
        """用最新拉取的清单整体替换。仍存在的工具保留管理员设置的启停状态。"""
        session = self._session_factory()
        try:
            rows = session.execute(
                text("SELECT name, enabled FROM mcp_tool WHERE server_id = :sid"),
                {"sid": server_id},
            ).all()
            keep_enabled = {row.name: bool(row.enabled) for row in rows}

            session.execute(text("DELETE FROM mcp_tool WHERE server_id = :sid"), {"sid": server_id})
            for tool in tools:
                session.execute(
                    text(
                        "INSERT INTO mcp_tool (server_id, name, title, description, input_schema, "
                        "annotations, enabled) VALUES (:sid, :name, :title, :description, "
                        ":schema, :annotations, :enabled)"
                    ),
                    {
                        "sid": server_id,
                        "name": tool.name,
                        "title": (tool.title or "")[:256] or None,
                        "description": tool.description or None,
                        "schema": json.dumps(tool.input_schema, ensure_ascii=False),
                        "annotations": (
                            json.dumps(tool.annotations, ensure_ascii=False)
                            if tool.annotations is not None
                            else None
                        ),
                        "enabled": keep_enabled.get(tool.name, True),
                    },
                )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def list_tools(self, server_id: int) -> List[McpToolRecord]:
        session = self._session_factory()
        try:
            rows = session.execute(
                text(
                    f"SELECT {_TOOL_COLUMNS} FROM mcp_tool WHERE server_id = :sid "
                    "ORDER BY enabled DESC, name"
                ),
                {"sid": server_id},
            ).all()
            return [_row_to_tool(row) for row in rows]
        finally:
            session.close()

    def set_tool_enabled(self, server_id: int, tool_name: str, enabled: bool) -> None:
        session = self._session_factory()
        try:
            result = session.execute(
                text(
                    "UPDATE mcp_tool SET enabled = :enabled "
                    "WHERE server_id = :sid AND name = :name"
                ),
                {"sid": server_id, "name": tool_name, "enabled": enabled},
            )
            if result.rowcount == 0:
                session.rollback()
                raise LookupError(tool_name)
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def list_enabled_tools(self) -> List[Tuple[str, McpToolRecord]]:
        """已启用服务的已启用工具：[(server_name, tool), ...]，供两处对话拉取。"""
        session = self._session_factory()
        try:
            rows = session.execute(
                text(
                    "SELECT s.name AS server_name, t.server_id, t.name, t.title, t.description, "
                    "t.input_schema, t.annotations, t.enabled, t.updated_at "
                    "FROM mcp_tool t JOIN mcp_server s ON s.id = t.server_id "
                    "WHERE s.enabled = TRUE AND t.enabled = TRUE "
                    "ORDER BY s.id, t.name"
                )
            ).all()
            return [(row.server_name, _row_to_tool(row)) for row in rows]
        finally:
            session.close()

    def enabled_server_timeouts(self) -> Dict[str, Tuple[str, int]]:
        """已启用服务的传输方式与单次调用超时：{服务名: (transport, timeout_ms)}。

        供导出清单计算对话侧的等待上限——stdio 服务还要盖住进程冷启动的时间。
        """
        session = self._session_factory()
        try:
            rows = session.execute(
                text("SELECT name, transport, timeout_ms FROM mcp_server WHERE enabled = TRUE")
            ).all()
            return {row.name: (row.transport or "streamable_http", int(row.timeout_ms or 30000)) for row in rows}
        finally:
            session.close()

    def tool_stats(self) -> Dict[int, McpServerStats]:
        session = self._session_factory()
        try:
            rows = session.execute(
                text(
                    "SELECT server_id, COUNT(*) AS total, "
                    "SUM(CASE WHEN enabled THEN 1 ELSE 0 END) AS enabled_count "
                    "FROM mcp_tool GROUP BY server_id"
                )
            ).all()
            return {
                int(row.server_id): McpServerStats(
                    server_id=int(row.server_id),
                    tool_count=int(row.total),
                    enabled_tool_count=int(row.enabled_count or 0),
                )
                for row in rows
            }
        finally:
            session.close()

    # ------------------------------------------------------------------
    # 版本号
    # ------------------------------------------------------------------

    def version(self) -> int:
        session = self._session_factory()
        try:
            row = session.execute(
                text("SELECT version FROM mcp_version WHERE id = 1")
            ).first()
            return int(row.version) if row is not None else 0
        finally:
            session.close()

    def bump_version(self) -> int:
        session = self._session_factory()
        try:
            session.execute(
                text("UPDATE mcp_version SET version = version + 1 WHERE id = 1")
            )
            row = session.execute(
                text("SELECT version FROM mcp_version WHERE id = 1")
            ).first()
            session.commit()
            return int(row.version) if row is not None else 0
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
