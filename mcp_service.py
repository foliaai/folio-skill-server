#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""MCP 管理面：增删改查、连通性校验、工具清单、面向两处对话的导出与代理调用。

数据面（mcp_manager）只认一份已解密的 ServerEndpoint；本模块负责：
    - 校验管理员提交的配置；
    - 凭证加密落盘，对外只给脱敏视图（URL 遮盖查询串，请求头只返回名称）；
    - 连接成功才允许保存，并把工具清单快照进库（每个工具可单独启停）；
    - 维护版本号——AKS / agent-server 每轮对话据此判断本地工具表是否过期；
    - 把 "mcp_<服务>__<工具>" 形式的调用请求路由给数据面。

工具全名带固定前缀，从根上避免与两处对话的内置工具重名（SDK 默认不查重）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from loguru import logger
from knowledge_connector import NAME, configured, connector

from mcp_manager import McpError as TransportError
from mcp_manager import McpManager, RemoteTool, ServerEndpoint, budget_seconds
from mcp_repo import (
    STATUS_ERROR,
    STATUS_OK,
    TRANSPORTS,
    McpRepository,
    McpServerRecord,
    McpServerStats,
    McpToolRecord,
)
from mcp_secrets import SECRET_KEY_ENV, SecretBox, SecretError


# ---------------------------------------------------------------------------
# 异常（路由层映射为 HTTP 状态码）
# ---------------------------------------------------------------------------


def _ensure_external(name: str):
    if name == NAME and configured() and connector.status != "conflict":
        raise PermissionError


class McpError(Exception):
    """MCP 管理面错误基类"""


class NotFound(McpError):
    def __init__(self, what: str) -> None:
        super().__init__(f"'{what}' 不存在")


class DuplicateName(McpError):
    def __init__(self, name: str) -> None:
        super().__init__(f"MCP 服务 '{name}' 已存在")


class InvalidConfig(McpError):
    def __init__(self, message: str) -> None:
        super().__init__(message)


class ConnectionFailed(McpError):
    def __init__(self, message: str) -> None:
        super().__init__(message)


class NotConfigured(McpError):
    def __init__(self, message: str) -> None:
        super().__init__(message)


# ---------------------------------------------------------------------------
# 命名与限制
# ---------------------------------------------------------------------------

TOOL_PREFIX = "mcp_"
TOOL_SEP = "__"
# OpenAI 兼容网关对函数名的常规上限
MAX_TOOL_NAME_LENGTH = 64
# 留足工具名空间：mcp_ + 服务名 + __ + 工具名 ≤ 64
SERVER_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
_FULL_NAME_PATTERN = re.compile(
    rf"^{TOOL_PREFIX}(?P<server>[a-z][a-z0-9_-]{{0,39}}){TOOL_SEP}(?P<tool>[A-Za-z0-9_-]+)$"
)
_UNSAFE_TOOL_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_HEADER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
_ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
# stdio 启动命令：可执行文件名或路径。不经 shell，所以不含任何 shell 语法
_STDIO_COMMAND_PATTERN = re.compile(r"^[A-Za-z0-9_./+-]{1,256}$")
MAX_STDIO_ARGS = 64
MAX_STDIO_ARG_LENGTH = 2048

# 外部服务的工具说明属于不可信输入，只截取开头给模型
MAX_TOOL_DESCRIPTION_CHARS = 4000
MAX_TOOL_DESCRIPTION_STORED_CHARS = 20000
# 参数 schema 超过此体积就换成"不限参数"的宽松 schema（过大的 schema 会吃掉对话上下文）
MAX_SCHEMA_BYTES = 64 * 1024
# 两处对话一次最多暴露多少个外部工具；超出部分不导出，由管理员逐个关闭工具来收敛
MAX_TOTAL_TOOLS = 80
MAX_SECRET_ENTRIES = 32

TIMEOUT_MIN_MS = 1000
TIMEOUT_MAX_MS = 300000
TIMEOUT_DEFAULT_MS = 30000
# 对话侧等待调用的余量：盖住网关侧"单次超时 + 建连余量"之后，再给 HTTP 往返留一点时间
CALL_WAIT_MARGIN_SECONDS = 2.0

_PERMISSIVE_SCHEMA: Dict[str, Any] = {"type": "object", "properties": {}}
# 交给对话侧的 annotations 子集（与提示注入无关、只用于展示与风险提示的几个布尔位）
_ANNOTATION_HINTS = (
    "title",
    "readOnlyHint",
    "destructiveHint",
    "idempotentHint",
    "openWorldHint",
)


def tool_part(server: str, tool: str) -> str:
    """外部工具名 → 全名里的工具段：字符清洗 + 长度约束，超长时以哈希保唯一。"""
    sanitized = _UNSAFE_TOOL_CHARS.sub("_", tool) or "tool"
    available = MAX_TOOL_NAME_LENGTH - len(TOOL_PREFIX) - len(server) - len(TOOL_SEP)
    if len(sanitized) <= available:
        return sanitized
    keep = max(1, available - 9)
    return f"{sanitized[:keep]}_{hashlib.sha1(tool.encode('utf-8')).hexdigest()[:8]}"


def full_tool_name(server: str, tool: str) -> str:
    return f"{TOOL_PREFIX}{server}{TOOL_SEP}{tool_part(server, tool)}"


def parse_full_tool_name(full_name: str) -> Tuple[str, str]:
    m = _FULL_NAME_PATTERN.match(full_name or "")
    if not m:
        raise InvalidConfig(f"外部工具名不合法: {full_name!r}")
    return m.group("server"), m.group("tool")


def mask_url(url: str) -> str:
    """遮盖 URL 里的凭证：userinfo 整体、查询串的值（查询串里常带 key）。"""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "***"
    netloc = parts.netloc
    if "@" in netloc:
        netloc = "***@" + netloc.rsplit("@", 1)[1]
    query = "&".join(f"{k}=***" for k, _ in parse_qsl(parts.query, keep_blank_values=True))
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def coerce_schema(schema: Any) -> Dict[str, Any]:
    """规整外部 schema：必须是对象类型；缺失或过大时退回宽松 schema。"""
    if not isinstance(schema, dict) or not schema:
        return dict(_PERMISSIVE_SCHEMA)
    fixed = dict(schema)
    if fixed.get("type") != "object":
        fixed["type"] = "object"
    try:
        if len(json.dumps(fixed, ensure_ascii=False).encode("utf-8")) > MAX_SCHEMA_BYTES:
            return dict(_PERMISSIVE_SCHEMA)
    except (TypeError, ValueError):
        return dict(_PERMISSIVE_SCHEMA)
    return fixed


def _merge_secret_entries(
    entries: Any,
    existing: Optional[Dict[str, str]],
    *,
    what: str,
    name_pattern: "re.Pattern[str]" = _HEADER_NAME_PATTERN,
) -> Dict[str, str]:
    """合并请求头 / 环境变量：填了值就覆盖，留空则沿用已保存的值，没出现在表单里的删除。"""
    previous = dict(existing or {})
    if entries is None:
        entries = []
    if not isinstance(entries, list) or len(entries) > MAX_SECRET_ENTRIES:
        raise InvalidConfig(f"{what}最多 {MAX_SECRET_ENTRIES} 项")

    merged: Dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        value = str(entry.get("value") or "")
        if not name and not value:
            continue  # 表单里的空行
        if not name_pattern.match(name):
            raise InvalidConfig(f"{what}名称不合法: {name[:40]!r}")
        if "\n" in value or "\r" in value:
            raise InvalidConfig(f"{what} {name} 的值不能包含换行")
        if value:
            merged[name] = value
        elif name in previous:
            merged[name] = previous[name]
    return merged


def _validate_stdio(data: Dict[str, Any]) -> Tuple[str, List[str]]:
    """校验 stdio 的启动命令与参数，返回 (command, args)。

    命令不经 shell、直接 exec，所以不存在注入；这里的限制是为了让管理员尽早发现
    "按 shell 的写法填了"（FOO=bar cmd、管道、重定向）——那种写法在这里不会按预期工作。
    密钥请填在环境变量里，不要写进参数：参数会原样出现在配置界面与接口响应中。
    """
    command = str(data.get("command") or "").strip()
    if not command:
        raise InvalidConfig("本地 stdio 服务必须填写启动命令，例如 npx、uvx、python")
    if ".." in command.split("/"):
        raise InvalidConfig("启动命令的路径不能包含 ..")
    if not _STDIO_COMMAND_PATTERN.match(command):
        raise InvalidConfig(
            "启动命令只能是可执行文件名或路径（可用字符：字母、数字、_ . / + -）；"
            "参数请填在“参数”里，环境变量填在“环境变量”里，这里不支持 shell 写法"
        )

    raw_args = data.get("args") or []
    if isinstance(raw_args, str):
        # 兼容按行填写：每行一个参数
        raw_args = raw_args.splitlines()
    if not isinstance(raw_args, list) or len(raw_args) > MAX_STDIO_ARGS:
        raise InvalidConfig(f"参数必须是最多 {MAX_STDIO_ARGS} 项的列表")
    args: List[str] = []
    for raw in raw_args:
        arg = raw.strip() if isinstance(raw, str) else ""
        if not arg:
            continue
        if len(arg) > MAX_STDIO_ARG_LENGTH or "\x00" in arg:
            raise InvalidConfig(f"参数过长或包含非法字符: {arg[:40]!r}")
        args.append(arg)
    return command, args


def wait_seconds(transport: str, timeout_ms: int) -> float:
    """对话侧等待一次调用的上限 = 网关侧预算（见 mcp_manager.budget_seconds）+ HTTP 往返余量。

    必须大于网关侧的预算，否则对话侧已经告知模型"超时"，网关还在等外部服务。
    """
    return budget_seconds(ServerEndpoint(name="", transport=transport, timeout_ms=timeout_ms)) + CALL_WAIT_MARGIN_SECONDS


# ---------------------------------------------------------------------------
# McpService
# ---------------------------------------------------------------------------


class McpService:
    """MCP 管理面编排。仓储是同步实现，一律经 asyncio.to_thread 调用，不阻塞事件循环。"""

    def __init__(
        self,
        repo: McpRepository,
        manager: McpManager,
        secrets: Optional[SecretBox],
        *,
        max_total_tools: int = MAX_TOTAL_TOOLS,
    ) -> None:
        self._repo = repo
        self._manager = manager
        self._secrets = secrets
        self._max_total_tools = max_total_tools
        # 写操作串行化：版本号递增与工具清单替换不能交错
        self._lock = asyncio.Lock()
        # {服务名: (密文指纹, ServerEndpoint)}：解密结果只在密文不变时复用
        self._endpoints: Dict[str, Tuple[str, ServerEndpoint]] = {}
        # 对话侧拉取的清单缓存：(版本号, 导出视图, 路由表{全名: (服务名, 原始工具名)})
        self._export: Optional[Tuple[int, Dict[str, Any], Dict[str, Tuple[str, str]]]] = None

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    @staticmethod
    async def _db(fn, *args):
        return await asyncio.to_thread(fn, *args)

    def _box(self) -> SecretBox:
        if self._secrets is None:
            raise NotConfigured(f"未配置 {SECRET_KEY_ENV}，无法读写 MCP 服务的凭证")
        return self._secrets

    def _decrypt(self, rec: McpServerRecord) -> Dict[str, Any]:
        try:
            return self._box().decrypt(rec.secrets_enc)
        except SecretError as e:
            raise NotConfigured(str(e)) from e

    def _endpoint_for(self, rec: McpServerRecord, plain: Dict[str, Any]) -> ServerEndpoint:
        cached = self._endpoints.get(rec.name)
        if cached is not None and cached[0] == rec.secrets_enc:
            return cached[1]
        ep = ServerEndpoint(
            name=rec.name,
            transport=rec.transport,
            url=str(plain.get("url") or ""),
            headers={str(k): str(v) for k, v in (plain.get("headers") or {}).items()},
            command=rec.command or "",
            args=tuple(str(a) for a in (rec.args or ())),
            env={str(k): str(v) for k, v in (plain.get("env") or {}).items()},
            timeout_ms=rec.timeout_ms,
        )
        self._endpoints[rec.name] = (rec.secrets_enc, ep)
        return ep

    def _validate(
        self,
        data: Dict[str, Any],
        existing_plain: Optional[Dict[str, Any]],
    ) -> Tuple[McpServerRecord, Dict[str, Any]]:
        """校验管理员提交的配置，返回 (记录, 明文机密)。existing_plain 用于"留空即沿用"。"""
        name = str(data.get("name") or "").strip()
        if name == NAME:
            raise DuplicateName(name)
        if not SERVER_NAME_PATTERN.match(name):
            raise InvalidConfig(
                "标识必须以小写字母开头，只能包含小写字母、数字、中划线和下划线，最长 40 个字符"
            )

        transport = str(data.get("transport") or "streamable_http")
        if transport not in TRANSPORTS:
            raise InvalidConfig(f"不支持的传输方式: {transport}")

        raw_timeout = data.get("timeout_ms")
        if raw_timeout is None:
            timeout_ms = TIMEOUT_DEFAULT_MS
        else:
            try:
                timeout_ms = int(raw_timeout)
            except (TypeError, ValueError) as e:
                raise InvalidConfig("超时必须是整数毫秒") from e
        if not TIMEOUT_MIN_MS <= timeout_ms <= TIMEOUT_MAX_MS:
            raise InvalidConfig(f"超时必须在 {TIMEOUT_MIN_MS}~{TIMEOUT_MAX_MS} 毫秒之间")

        url, headers, env = "", {}, {}
        command, args = "", []
        if transport == "stdio":
            command, args = _validate_stdio(data)
            env = _merge_secret_entries(
                data.get("env"), (existing_plain or {}).get("env"), what="环境变量", name_pattern=_ENV_NAME_PATTERN
            )
        else:
            url = str(data.get("url") or "").strip()
            if not url and (existing_plain or {}).get("url"):
                # 编辑时留空：沿用已保存的地址。接口返回的 URL 是脱敏的（查询串的值被遮盖），
                # 原样提交会把真实地址覆盖掉
                url = str(existing_plain["url"])
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise InvalidConfig("URL 必须是完整的 http:// 或 https:// 地址")
            if any(ch.isspace() for ch in url):
                raise InvalidConfig("URL 不能包含空白字符")
            headers = _merge_secret_entries(
                data.get("headers"), (existing_plain or {}).get("headers"), what="请求头"
            )

        rec = McpServerRecord(
            name=name,
            display_name=str(data.get("display_name") or "").strip()[:128] or name,
            description=str(data.get("description") or "").strip()[:1024],
            transport=transport,
            command=command or None,
            args=args,
            timeout_ms=timeout_ms,
        )
        plain = {"url": url, "headers": headers, "env": env}
        return rec, plain

    async def _fetch_tools(self, ep: ServerEndpoint) -> List[RemoteTool]:
        try:
            return await self._manager.list_tools(ep)
        except TransportError as e:
            raise ConnectionFailed(str(e)) from e

    @staticmethod
    def _tool_record(server_id: int, tool: RemoteTool) -> McpToolRecord:
        return McpToolRecord(
            server_id=server_id,
            name=tool.name[:128],
            title=(tool.title or "")[:256],
            description=(tool.description or "")[:MAX_TOOL_DESCRIPTION_STORED_CHARS],
            input_schema=coerce_schema(tool.input_schema),
            annotations=tool.annotations,
        )

    @staticmethod
    def _tool_view(server: str, tool: McpToolRecord) -> Dict[str, Any]:
        return {
            "name": tool.name,
            "full_name": full_tool_name(server, tool.name),
            "title": tool.title,
            "description": tool.description,
            "input_schema": tool.input_schema,
            "annotations": tool.annotations,
            "enabled": tool.enabled,
            "updated_at": tool.updated_at,
        }

    @staticmethod
    def _server_view(
        rec: McpServerRecord,
        plain: Dict[str, Any],
        stats: Optional[McpServerStats],
    ) -> Dict[str, Any]:
        def names(key: str) -> List[Dict[str, Any]]:
            return [{"name": k, "configured": True} for k in sorted(plain.get(key) or {})]

        return {
            "name": rec.name,
            "display_name": rec.display_name,
            "description": rec.description,
            "transport": rec.transport,
            "url": mask_url(str(plain.get("url") or "")),
            "command": rec.command or "",
            "args": list(rec.args or []),
            "headers": names("headers"),
            "env": names("env"),
            "timeout_ms": rec.timeout_ms,
            "enabled": rec.enabled,
            "status": rec.status,
            "last_error": rec.last_error,
            "last_checked_at": rec.last_checked_at,
            "tool_count": stats.tool_count if stats else 0,
            "enabled_tool_count": stats.enabled_tool_count if stats else 0,
            "created_by": rec.created_by,
            "created_at": rec.created_at,
            "updated_at": rec.updated_at,
        }

    def _forget(self, name: str) -> None:
        self._endpoints.pop(name, None)
        self._manager.forget_failure(name)

    async def _mark_status(self, name: str, status: str, error: Optional[str]) -> None:
        await self._db(self._repo.set_server_status, name, status, error)

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------

    async def list_servers(self) -> List[Dict[str, Any]]:
        records = await self._db(self._repo.list_servers)
        stats = await self._db(self._repo.tool_stats)
        views = []
        for rec in records:
            try:
                plain = self._decrypt(rec)
            except NotConfigured:
                # 密钥缺失或更换：列表仍要能打开，只是看不到地址；编辑页会给出明确错误
                plain = {}
            views.append(self._server_view(rec, plain, stats.get(rec.id) if rec.id else None))
        return views

    async def get_server(self, name: str) -> Dict[str, Any]:
        rec = await self._db(self._repo.get_server, name)
        if rec is None:
            raise NotFound(name)
        plain = self._decrypt(rec)
        stats = await self._db(self._repo.tool_stats)
        tools = await self._db(self._repo.list_tools, rec.id) if rec.id else []
        return {
            "server": self._server_view(rec, plain, stats.get(rec.id) if rec.id else None),
            "tools": [self._tool_view(name, t) for t in tools],
        }

    # ------------------------------------------------------------------
    # 写
    # ------------------------------------------------------------------

    async def test_config(self, data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """测试一份尚未保存的配置（同名服务已存在时，留空的密钥沿用已保存的值）。"""
        existing_plain: Optional[Dict[str, Any]] = None
        if str(data.get("name") or "").strip():
            existing = await self._db(self._repo.get_server, str(data["name"]).strip())
            if existing is not None:
                existing_plain = self._decrypt(existing)

        rec, plain = self._validate(data, existing_plain)
        tools = await self._fetch_tools(self._endpoint_for(rec, plain))
        # 与详情接口同一顺序（按名称），不随外部服务的上报顺序变化
        return [self._tool_view(rec.name, self._tool_record(0, t)) for t in sorted(tools, key=lambda t: t.name)]

    async def create(self, data: Dict[str, Any], *, user_id: str) -> Dict[str, Any]:
        box = self._box()
        async with self._lock:
            rec, plain = self._validate(data, None)
            if await self._db(self._repo.get_server, rec.name) is not None:
                raise DuplicateName(rec.name)

            tools = await self._fetch_tools(self._endpoint_for(rec, plain))

            now = datetime.now()
            rec.enabled = bool(data.get("enabled", True))
            rec.secrets_enc = box.encrypt(plain)
            rec.status = STATUS_OK
            rec.last_error = None
            rec.last_checked_at = now
            rec.created_by = user_id[:64]
            server_id = await self._db(self._repo.create_server, rec)
            await self._db(
                self._repo.replace_tools, server_id, [self._tool_record(server_id, t) for t in tools]
            )
            await self._db(self._repo.bump_version)
            self._forget(rec.name)
            logger.info(
                f"[audit] mcp server created: name={rec.name} tools={len(tools)} user={user_id}"
            )
        return await self.get_server(rec.name)

    async def update(self, name: str, data: Dict[str, Any], *, user_id: str) -> Dict[str, Any]:
        _ensure_external(name)
        box = self._box()
        async with self._lock:
            rec = await self._db(self._repo.get_server, name)
            if rec is None:
                raise NotFound(name)
            if str(data.get("name") or name).strip() != name:
                raise InvalidConfig("标识创建后不可修改")

            new_rec, plain = self._validate(data, self._decrypt(rec))
            new_rec.id = rec.id
            new_rec.enabled = rec.enabled if data.get("enabled") is None else bool(data["enabled"])
            new_rec.created_by = rec.created_by

            tools = await self._fetch_tools(self._endpoint_for(new_rec, plain))

            new_rec.secrets_enc = box.encrypt(plain)
            new_rec.status = STATUS_OK
            new_rec.last_error = None
            new_rec.last_checked_at = datetime.now()
            await self._db(self._repo.update_server, new_rec)
            await self._db(
                self._repo.replace_tools, rec.id, [self._tool_record(rec.id, t) for t in tools]
            )
            await self._db(self._repo.bump_version)
            self._forget(name)
            logger.info(
                f"[audit] mcp server updated: name={name} tools={len(tools)} user={user_id}"
            )
        return await self.get_server(name)

    async def delete(self, name: str, *, user_id: str) -> None:
        _ensure_external(name)
        async with self._lock:
            try:
                await self._db(self._repo.delete_server, name)
            except LookupError as e:
                raise NotFound(name) from e
            await self._db(self._repo.bump_version)
            self._forget(name)
            await self._manager.drop(name)  # 回收它的 stdio 进程
        logger.info(f"[audit] mcp server deleted: name={name} user={user_id}")

    async def set_enabled(self, name: str, enabled: bool, *, user_id: str) -> Dict[str, Any]:
        """停用后两处对话立刻拿不到该服务的工具（版本号递增，对话侧下次拉取即刷新）。"""
        _ensure_external(name)
        async with self._lock:
            try:
                await self._db(self._repo.set_server_enabled, name, enabled)
            except LookupError as e:
                raise NotFound(name) from e
            await self._db(self._repo.bump_version)
            if enabled:
                self._manager.forget_failure(name)
            else:
                await self._manager.drop(name)  # 停用的服务不该还占着进程
        logger.info(f"[audit] mcp server {'enabled' if enabled else 'disabled'}: name={name} user={user_id}")
        return await self.get_server(name)

    async def refresh_tools(self, name: str, *, user_id: str) -> Dict[str, Any]:
        _ensure_external(name)
        rec = await self._db(self._repo.get_server, name)
        if rec is None:
            raise NotFound(name)
        plain = self._decrypt(rec)
        try:
            tools = await self._fetch_tools(self._endpoint_for(rec, plain))
        except ConnectionFailed as e:
            await self._mark_status(name, STATUS_ERROR, str(e))
            raise
        async with self._lock:
            await self._db(self._repo.replace_tools, rec.id, [self._tool_record(rec.id, t) for t in tools])
            await self._db(self._repo.bump_version)
        await self._mark_status(name, STATUS_OK, None)
        logger.info(f"[audit] mcp tools refreshed: name={name} tools={len(tools)} user={user_id}")
        return await self.get_server(name)

    async def set_tool_enabled(
        self, name: str, tool_name: str, enabled: bool, *, user_id: str
    ) -> None:
        _ensure_external(name)
        rec = await self._db(self._repo.get_server, name)
        if rec is None:
            raise NotFound(name)
        async with self._lock:
            try:
                await self._db(self._repo.set_tool_enabled, rec.id, tool_name, enabled)
            except LookupError as e:
                raise NotFound(f"{name}.{tool_name}") from e
            await self._db(self._repo.bump_version)
        logger.info(
            f"[audit] mcp tool {'enabled' if enabled else 'disabled'}: "
            f"name={name} tool={tool_name} user={user_id}"
        )

    # ------------------------------------------------------------------
    # 数据面：供 AKS / agent-server 使用
    # ------------------------------------------------------------------

    async def enabled_tools(self) -> Dict[str, Any]:
        """{"version": int, "tools": [...], "max_wait_seconds": float}：已启用服务的已启用工具。按版本号缓存。

        max_wait_seconds 是对话侧等待一次调用的上限：必须大于网关侧的超时预算，
        否则对话侧已经告知模型"超时"，网关还在等外部服务。
        """
        version = await self._db(self._repo.version)
        if self._export is not None and self._export[0] == version:
            return self._export[1]

        rows = await self._db(self._repo.list_enabled_tools)
        tools: List[Dict[str, Any]] = []
        routes: Dict[str, Tuple[str, str]] = {}
        for server, tool in rows:
            full = full_tool_name(server, tool.name)
            if full in routes:  # 防御：清洗后撞名时保留先出现的
                continue
            routes[full] = (server, tool.name)
            tools.append(
                {
                    "name": full,
                    "server": server,
                    "title": tool.title,
                    "description": (tool.description or "")[:MAX_TOOL_DESCRIPTION_CHARS],
                    "input_schema": coerce_schema(tool.input_schema),
                    "annotations": (
                        {k: v for k, v in tool.annotations.items() if k in _ANNOTATION_HINTS}
                        if tool.annotations
                        else None
                    ),
                }
            )

        if len(tools) > self._max_total_tools:
            logger.warning(
                f"外部工具共 {len(tools)} 个，超过上限 {self._max_total_tools}，"
                f"其余 {len(tools) - self._max_total_tools} 个未导出——请在 MCP 服务里关闭不需要的工具"
            )
            tools = tools[: self._max_total_tools]
            kept = {t["name"] for t in tools}
            routes = {k: v for k, v in routes.items() if k in kept}

        # 对话侧要等得了最慢的那个服务：单次超时最长的；有 stdio 服务时还得盖住进程冷启动
        budgets = await self._db(self._repo.enabled_server_timeouts)
        slowest = max(
            (wait_seconds(transport, timeout_ms) for transport, timeout_ms in budgets.values()),
            default=wait_seconds("streamable_http", TIMEOUT_DEFAULT_MS),
        )
        export = {
            "version": version,
            "tools": tools,
            "max_wait_seconds": round(slowest, 1),
        }
        self._export = (version, export, routes)
        return export

    async def call(self, full_name: str, arguments: Optional[Dict[str, Any]], *, user_id: str) -> Dict[str, Any]:
        """代理一次工具调用。连接/协议失败抛 McpError；工具自身报错以 is_error 返回。"""
        # 这里只做形态校验；路由靠下面的全名精确查找（拆分本身有歧义，不能拿来定位）
        parse_full_tool_name(full_name)
        await self.enabled_tools()
        assert self._export is not None
        route = self._export[2].get(full_name)
        if route is None:
            raise NotFound(full_name)

        rec = await self._db(self._repo.get_server, route[0])
        if rec is None or not rec.enabled:
            raise NotFound(full_name)

        ep = self._endpoint_for(rec, self._decrypt(rec))
        try:
            outcome = await self._manager.call_tool(ep, route[1], arguments or {})
        except TransportError as e:
            logger.info(f"[audit] mcp call failed: tool={full_name} user={user_id} reason={e}")
            raise
        logger.info(
            f"[audit] mcp call: tool={full_name} user={user_id} ok={outcome.ok} "
            f"{outcome.duration_ms}ms"
        )
        return {
            "ok": outcome.ok,
            "is_error": outcome.is_error,
            "text": outcome.text,
            "duration_ms": outcome.duration_ms,
        }

    async def aclose(self) -> None:
        await self._manager.aclose()
