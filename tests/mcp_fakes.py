#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""MCP 测试共用件：内存假仓储、进程内演示 MCP 服务、连接替换。

假仓储与 McpRepository 的方法面保持一致（含 LookupError 约定），服务层测试不依赖 MySQL；
mcp_repo 的原生 SQL 另行对真实数据库做一次性验证。
"""

from __future__ import annotations

import copy
import os
import sys
import tempfile
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.server.mcpserver import MCPServer

from mcp_manager import McpManager, ServerEndpoint
from mcp_repo import (
    STATUS_ERROR,
    STATUS_OK,
    McpServerRecord,
    McpServerStats,
    McpToolRecord,
)
from mcp_secrets import SecretBox, generate_key
from mcp_service import McpService


class FakeMcpRepository:
    """McpRepository 的内存实现"""

    def __init__(self) -> None:
        self.servers: Dict[str, McpServerRecord] = {}
        self.tools: Dict[int, List[McpToolRecord]] = {}
        self._version = 0
        self._next_id = 1
        self.bump_calls = 0

    def ensure_tables(self) -> None:
        return None

    def list_servers(self) -> List[McpServerRecord]:
        return [copy.copy(r) for r in self.servers.values()]

    def get_server(self, name: str) -> Optional[McpServerRecord]:
        rec = self.servers.get(name)
        return copy.copy(rec) if rec is not None else None

    def create_server(self, rec: McpServerRecord) -> int:
        server_id = self._next_id
        self._next_id += 1
        rec.id = server_id
        self.servers[rec.name] = copy.copy(rec)
        self.tools[server_id] = []
        return server_id

    def update_server(self, rec: McpServerRecord) -> None:
        if rec.name not in self.servers:
            raise LookupError(rec.name)
        self.servers[rec.name] = copy.copy(rec)

    def set_server_enabled(self, name: str, enabled: bool) -> None:
        if name not in self.servers:
            raise LookupError(name)
        self.servers[name].enabled = enabled

    def set_server_status(self, name: str, status: str, error: Optional[str]) -> None:
        if name not in self.servers:
            raise LookupError(name)
        self.servers[name].status = status
        self.servers[name].last_error = error

    def delete_server(self, name: str) -> None:
        rec = self.servers.pop(name, None)
        if rec is None:
            raise LookupError(name)
        self.tools.pop(rec.id, None)

    def replace_tools(self, server_id: int, tools: List[McpToolRecord]) -> None:
        keep = {t.name: t.enabled for t in self.tools.get(server_id, [])}
        self.tools[server_id] = [replace(t, enabled=keep.get(t.name, True)) for t in tools]

    def list_tools(self, server_id: int) -> List[McpToolRecord]:
        # 与真实 SQL 一致：ORDER BY enabled DESC, name
        return [copy.copy(t) for t in sorted(self.tools.get(server_id, []), key=lambda t: (not t.enabled, t.name))]

    def set_tool_enabled(self, server_id: int, tool_name: str, enabled: bool) -> None:
        for tool in self.tools.get(server_id, []):
            if tool.name == tool_name:
                tool.enabled = enabled
                return
        raise LookupError(tool_name)

    def list_enabled_tools(self) -> List[Tuple[str, McpToolRecord]]:
        # 与真实 SQL 一致：ORDER BY 服务 id, 工具名——导出顺序确定，截断时保留哪些工具不随外部上报顺序漂移
        return [
            (server.name, tool)
            for server in sorted(self.servers.values(), key=lambda s: s.id)
            if server.enabled
            for tool in sorted(self.tools.get(server.id, []), key=lambda t: t.name)
            if tool.enabled
        ]

    def enabled_server_timeouts(self) -> Dict[str, Tuple[str, int]]:
        return {s.name: (s.transport, s.timeout_ms) for s in self.servers.values() if s.enabled}

    def tool_stats(self) -> Dict[int, McpServerStats]:
        return {
            sid: McpServerStats(
                server_id=sid,
                tool_count=len(tools),
                enabled_tool_count=sum(1 for t in tools if t.enabled),
            )
            for sid, tools in self.tools.items()
        }

    def version(self) -> int:
        return self._version

    def bump_version(self) -> int:
        self._version += 1
        self.bump_calls += 1
        return self._version


def build_demo_server() -> MCPServer:
    """进程内演示 MCP 服务：正常工具、返回结构的工具、总是失败的工具"""
    demo = MCPServer("demo")

    @demo.tool()
    def add(a: int, b: int) -> int:
        """两数相加"""
        return a + b

    @demo.tool()
    def greet(name: str) -> str:
        """按名字问候"""
        return f"你好，{name}"

    @demo.tool()
    def fail() -> str:
        """总是失败的工具"""
        raise ValueError("数据库连接失败")

    return demo


def patch_inprocess(manager: McpManager, server: MCPServer) -> None:
    """把数据面的建连替换成进程内连接（不走网络、不 spawn 进程）"""

    @asynccontextmanager
    async def _connect(ep):
        async with Client(server) as client:
            yield client

    manager._connect = _connect  # type: ignore[method-assign]

    async def _probe(ep):
        return None  # 进程内连接没有 URL 可探测

    manager._probe = _probe  # type: ignore[method-assign]


def patch_unreachable(manager: McpManager, detail: str = "无法连接到外部服务（测试模拟）") -> None:
    """把数据面的建连替换成直接失败"""

    @asynccontextmanager
    async def _connect(ep):
        raise RuntimeError("unreachable")
        yield  # pragma: no cover

    manager._connect = _connect  # type: ignore[method-assign]

    async def _probe(ep):
        return detail

    manager._probe = _probe  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# stdio：真子进程的演示服务
# ---------------------------------------------------------------------------

DEMO_STDIO_SCRIPT = os.path.join(os.path.dirname(__file__), "stdio_servers", "demo_server.py")


def plain_stdio_launcher(extra_env: Optional[Dict[str, str]] = None):
    """测试用 stdio 启动器：不经 setpriv 降权，直接用当前解释器拉起演示服务。

    macOS 与非 root 环境做不了降权；降权本身在 Linux 容器里验证。
    """

    def launch(ep: ServerEndpoint) -> StdioServerParameters:
        return StdioServerParameters(
            command=ep.command,
            args=list(ep.args),
            env={"HOME": tempfile.gettempdir(), **(ep.env or {}), **(extra_env or {})},
        )

    return launch


def stdio_endpoint(
    name: str = "demo",
    *script_args: str,
    env: Optional[Dict[str, str]] = None,
    timeout_ms: int = 3000,
    command: Optional[str] = None,
) -> ServerEndpoint:
    """指向演示服务的 stdio 配置。command 用于"命令不存在"这类启动失败的用例。"""
    return ServerEndpoint(
        name=name,
        transport="stdio",
        command=command or sys.executable,
        args=() if command else (DEMO_STDIO_SCRIPT, *script_args),
        env=env or {},
        timeout_ms=timeout_ms,
    )


def pid_of(outcome: Any) -> int:
    """CallOutcome → 进程号（演示服务的 pid 工具返回的第一行）"""
    return int(outcome.text.splitlines()[0])


def process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


_UNSET = object()


def make_service(
    *,
    secrets: Any = _UNSET,
    reachable: bool = True,
) -> McpService:
    """装配一个可用于测试的 McpService：内存仓储 + 进程内演示服务。

    secrets 缺省时自动生成一把密钥；显式传 None 表示"未配置密钥"。
    """
    manager = McpManager()
    if reachable:
        patch_inprocess(manager, build_demo_server())
    else:
        patch_unreachable(manager)
    if secrets is _UNSET:
        secrets = SecretBox(generate_key())
    return McpService(
        repo=FakeMcpRepository(),  # type: ignore[arg-type]
        manager=manager,
        secrets=secrets,
    )


SAMPLE_PAYLOAD = {
    "name": "demo",
    "display_name": "演示服务",
    "description": "测试用",
    "transport": "streamable_http",
    "url": "https://mcp.example.com/mcp?key=TOPSECRET-QUERY",
    "headers": [
        {"name": "Authorization", "value": "Bearer TOPSECRET-BEARER"},
        {"name": "X-API-Key", "value": "TOPSECRET-APIKEY"},
    ],
    "timeout_ms": 30000,
    "enabled": True,
}


__all__ = [
    "DEMO_STDIO_SCRIPT",
    "STATUS_ERROR",
    "STATUS_OK",
    "FakeMcpRepository",
    "SAMPLE_PAYLOAD",
    "build_demo_server",
    "make_service",
    "patch_inprocess",
    "patch_unreachable",
    "pid_of",
    "plain_stdio_launcher",
    "process_alive",
    "stdio_endpoint",
]
