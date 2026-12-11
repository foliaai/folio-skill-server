#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""测试用 stdio MCP 服务：真子进程、走 stdin/stdout 的 MCP 协议。

由 McpManager 的进程池拉起（python demo_server.py [选项]），用来验证：
进程复用、并发、崩溃恢复、环境白名单、降权身份、启动失败与超时的报错。

选项：
    --crash-on-start  握手前就退出，并向 stderr 写一行原因
    --hang            起来后不响应任何消息（模拟卡住的启动过程）
    --chatty          一直往 stderr 写日志（验证 stderr 留存有上限）
"""

from __future__ import annotations

import asyncio
import os
import sys

from mcp.server.mcpserver import MCPServer


def build() -> MCPServer:
    server = MCPServer("demo-stdio")

    @server.tool()
    def add(a: int, b: int) -> int:
        """两数相加"""
        return a + b

    @server.tool()
    def pid() -> int:
        """当前进程号（验证进程是否被复用）"""
        return os.getpid()

    @server.tool()
    def identity() -> str:
        """进程身份：uid、gid、附加组、家目录"""
        return f"uid={os.getuid()} gid={os.getgid()} groups={sorted(os.getgroups())} home={os.environ.get('HOME')}"

    @server.tool()
    def proc_field(name: str) -> str:
        """读 /proc/self/status 里的一个字段（验证 NoNewPrivs 与能力集；非 Linux 返回空）"""
        try:
            with open("/proc/self/status", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith(name + ":"):
                        return line.strip()
        except OSError:
            pass
        return ""

    @server.tool()
    def read_file(path: str) -> str:
        """试着读一个文件的前 200 个字符（验证降权后的文件可见范围）"""
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return "OK " + fh.read(200)
        except OSError as err:
            return f"DENIED {type(err).__name__}: {err.errno}"

    @server.tool()
    def write_probe(directory: str) -> str:
        """试着在目录里建一个临时文件再删掉（验证降权后的写权限）"""
        import tempfile
        try:
            fd, path = tempfile.mkstemp(prefix=".probe-", dir=directory)
            os.close(fd)
            os.unlink(path)
            return f"OK {directory}"
        except OSError as err:
            return f"DENIED {type(err).__name__}: {err.errno}"

    @server.tool()
    def env_names() -> list[str]:
        """进程拿到的全部环境变量名（验证没有继承 skill-server 的凭证）"""
        return sorted(os.environ)

    @server.tool()
    def env(name: str) -> str:
        """读取一个环境变量"""
        return os.environ.get(name, "")

    @server.tool()
    def fail() -> str:
        """总是失败的工具"""
        raise ValueError("boom")

    @server.tool()
    def crash() -> str:
        """让进程立刻退出（验证崩溃恢复）"""
        os._exit(1)

    @server.tool()
    async def slow(seconds: float) -> str:
        """睡一会儿再返回（验证调用超时后进程被回收）"""
        await asyncio.sleep(seconds)
        return "done"

    @server.tool()
    async def slow_pid(seconds: float) -> int:
        """睡一会儿再报进程号（验证并发调用的进程数上限）"""
        await asyncio.sleep(seconds)
        return os.getpid()

    return server


async def main() -> None:
    if "--crash-on-start" in sys.argv:
        # 故意把环境变量里的令牌写出来：验证网关报错时会抹掉配置里的密钥值
        print(
            f"demo-server: 配置文件缺失，无法启动（token={os.environ.get('DEMO_TOKEN', '-')}）",
            file=sys.stderr,
            flush=True,
        )
        os._exit(3)
    if "--chatty" in sys.argv:
        asyncio.get_running_loop().run_in_executor(None, _spin_logs)
    if "--hang" in sys.argv:
        await asyncio.sleep(3600)
        return
    await build().run_stdio_async()


def _spin_logs() -> None:
    while True:
        print("demo-server: 唠叨的日志行", file=sys.stderr, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
