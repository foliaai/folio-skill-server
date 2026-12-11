#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""真实传输集成测试：用子进程起真实的 MCP HTTP 服务与抓包服务，验证 _connect 的实际代码路径。

不做任何替换——覆盖 Streamable HTTP 与 SSE 两种传输、自定义请求头的发出、
回环地址绕过系统代理、连不上时的即时失败。
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from typing import Iterator, Tuple

import pytest
from mcp_manager import McpError, McpManager, ServerEndpoint

_MCP_SERVER = r'''
import sys
from mcp.server.mcpserver import MCPServer

server = MCPServer("http-demo")


@server.tool()
def add(a: int, b: int) -> int:
    """两数相加"""
    return a + b


@server.tool()
def greet(name: str) -> str:
    """问候"""
    return f"你好，{name}"


transport = sys.argv[1]
port = int(sys.argv[2])
if transport == "streamable-http":
    server.run(transport, host="127.0.0.1", port=port, streamable_http_path="/mcp",
               json_response=True, stateless_http=True)
else:
    server.run(transport, host="127.0.0.1", port=port, sse_path="/sse", message_path="/messages/")
'''

# 把收到的每个请求打成一行 JSON（含请求头），用于验证请求头确实发出
_CAPTURE_SERVER = r'''
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class H(BaseHTTPRequestHandler):
    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        print(json.dumps({"method": self.command, "path": self.path,
                          "headers": {k.lower(): v for k, v in self.headers.items()}}), flush=True)
        body = b'{"detail":"Not Found"}'
        self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET = do_DELETE = _handle

    def log_message(self, *a):
        pass


HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
'''


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_port(port: int, proc: subprocess.Popen, timeout: float = 25.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"测试服务启动失败:\n{proc.stderr.read() if proc.stderr else ''}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.15)
    raise RuntimeError("测试服务未在预期时间内监听端口")


def _spawn(args: list[str], *, capture: bool) -> subprocess.Popen:
    """起一个测试服务子进程。capture=True 时它的 stdout 每行是一个 JSON（抓包服务用）。"""
    return subprocess.Popen(
        [sys.executable, "-c", *args],
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL if capture else subprocess.PIPE,
        text=True,
        bufsize=1,
    )


@pytest.fixture(scope="module")
def streamable_http_url() -> Iterator[str]:
    port = _free_port()
    proc = _spawn([_MCP_SERVER, "streamable-http", str(port)], capture=False)
    try:
        _wait_port(port, proc)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        proc.wait(5)


@pytest.fixture(scope="module")
def sse_url() -> Iterator[str]:
    port = _free_port()
    proc = _spawn([_MCP_SERVER, "sse", str(port)], capture=False)
    try:
        _wait_port(port, proc)
        yield f"http://127.0.0.1:{port}/sse"
    finally:
        proc.terminate()
        proc.wait(5)


@pytest.fixture(scope="module")
def capture_server() -> Iterator[Tuple[str, subprocess.Popen]]:
    port = _free_port()
    proc = _spawn([_CAPTURE_SERVER, str(port)], capture=True)
    try:
        _wait_port(port, proc)
        yield f"http://127.0.0.1:{port}/mcp", proc
    finally:
        proc.terminate()
        proc.wait(5)


# ---------------------------------------------------------------------------
# Streamable HTTP
# ---------------------------------------------------------------------------


async def test_streamable_http_list_and_call(streamable_http_url):
    ep = ServerEndpoint(name="http-demo", transport="streamable_http", url=streamable_http_url)
    manager = McpManager()

    tools = await manager.list_tools(ep)
    assert sorted(t.name for t in tools) == ["add", "greet"]
    add = next(t for t in tools if t.name == "add")
    assert sorted(add.input_schema["properties"]) == ["a", "b"]

    out = await manager.call_tool(ep, "add", {"a": 40, "b": 2})
    assert out.ok and "42" in out.text and out.duration_ms > 0

    out = await manager.call_tool(ep, "greet", {"name": "folio"})
    assert out.ok and "你好，folio" in out.text


async def test_unknown_tool_is_reported_as_tool_error(streamable_http_url):
    """工具不存在属于协议层错误：要么抛 McpError，要么以 is_error 返回，绝不抛别的异常"""
    ep = ServerEndpoint(name="http-demo", transport="streamable_http", url=streamable_http_url)
    try:
        out = await McpManager().call_tool(ep, "no_such_tool", {})
    except McpError:
        return
    assert out.ok is False and out.is_error is True


# ---------------------------------------------------------------------------
# SSE
# ---------------------------------------------------------------------------


async def test_sse_list_and_call(sse_url):
    ep = ServerEndpoint(name="sse-demo", transport="sse", url=sse_url)
    manager = McpManager()

    tools = await manager.list_tools(ep)
    assert sorted(t.name for t in tools) == ["add", "greet"]

    out = await manager.call_tool(ep, "add", {"a": 20, "b": 22})
    assert out.ok and "42" in out.text


# ---------------------------------------------------------------------------
# 请求头、脱敏、直连
# ---------------------------------------------------------------------------


async def test_custom_headers_are_sent_and_never_leak(capture_server):
    url, proc = capture_server
    ep = ServerEndpoint(
        name="hdr",
        transport="streamable_http",
        url=f"{url}?key=TOPSECRET-QUERY",
        headers={"X-API-Key": "TOPSECRET-APIKEY", "Authorization": "Bearer TOPSECRET-BEARER"},
        timeout_ms=5000,
    )

    with pytest.raises(McpError) as caught:
        await McpManager().list_tools(ep)
    message = str(caught.value)
    assert "HTTP 404" in message
    assert "TOPSECRET" not in message, "失败原因不得泄露 URL 查串或请求头里的密钥"

    line = proc.stdout.readline()  # type: ignore[union-attr]
    seen = json.loads(line)
    assert seen["path"].endswith("/mcp?key=TOPSECRET-QUERY")
    assert seen["headers"]["x-api-key"] == "TOPSECRET-APIKEY"
    assert seen["headers"]["authorization"] == "Bearer TOPSECRET-BEARER"


async def test_wrong_path_reports_404_without_waiting(streamable_http_url):
    ep = ServerEndpoint(name="nf", transport="streamable_http", url=streamable_http_url.replace("/mcp", "/nope"), timeout_ms=60000)
    started = time.monotonic()
    with pytest.raises(McpError, match="HTTP 404"):
        await McpManager().list_tools(ep)
    assert time.monotonic() - started < 5, "地址不存在应当立即报错，而不是等满超时"


async def test_refused_connection_is_reported_instantly():
    port = _free_port()  # 取一个空闲端口：没有人监听
    ep = ServerEndpoint(name="dead", transport="streamable_http", url=f"http://127.0.0.1:{port}/mcp", timeout_ms=60000)
    started = time.monotonic()
    with pytest.raises(McpError, match="无法连接到 127.0.0.1"):
        await McpManager().call_tool(ep, "add", {"a": 1, "b": 2})
    assert time.monotonic() - started < 5, "连接被拒绝必须直连发现，不能经过代理、也不能等满超时"
