#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""MCP 数据面：skill-server 作为唯一的 MCP 客户端（网关）。

管理面（McpService）把一份已解密的连接配置 ServerEndpoint 交过来，这里负责连上去
列工具、调工具，并把结果归一成给模型看的文本。AKS 与 agent-server 不接触 MCP 协议，
也不持有任何外部服务的凭证。

远程传输（Streamable HTTP / SSE）每次操作独立建连、用完即关：实现最简单，也不会在外部
服务端留下过期会话。stdio 例外——进程冷启动要几秒到几十秒，改为每个服务一个常驻进程池
（惰性启动、闲置回收、配置变更即回收），并且一律以专用低权限用户启动：管理员填入的
命令等于在服务器上运行第三方代码。

每次操作有总超时预算（单次调用超时 + 建连余量，stdio 再加进程冷启动），到点取消，
绝不无限等待。

失败要快、原因要清楚（MCP 传输层会把连接失败统一包成不带状态码的 MCPError，
比如 404 只得到 "Not Found"、连接被拒绝要等到超时才报 "initialize timed out"）：
    - 远程传输握手前先做一次轻量 HTTP 探测，拿到明确的可达性与状态码；
    - stdio 进程启动失败时带上它的 stderr 末尾（找不到命令、没有权限、依赖下载失败都在这里）；
    - 调用失败后的一小段时间内直接快速失败，不让每次调用都等满超时。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import pwd
import re
import shutil
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx2
from loguru import logger
from mcp import Client
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import (
    MCP_DEFAULT_SSE_READ_TIMEOUT,
    MCP_DEFAULT_TIMEOUT,
)

# 建连与握手的额外余量，加在单次调用超时之上
CONNECT_GRACE_SECONDS = 10.0
# 列工具（测试连接 / 刷新清单）的预算下限
LIST_BUDGET_SECONDS = 20.0
# 可达性探测的超时（上限）。SSE 端点会挂住连接，靠超时结束并视为"无法判定"
PROBE_TIMEOUT_SECONDS = 4.0
# 一次失败后，这段时间内对该服务的调用直接快速失败
FAIL_FAST_SECONDS = 30.0
# 给模型看的结果上限（字符）。外部服务可能返回整篇文档，不截断会烧穿对话上下文
DEFAULT_MAX_RESULT_CHARS = 20000

# ---------------------------------------------------------------------------
# stdio
# ---------------------------------------------------------------------------

# stdio 子进程的专用身份。镜像里创建（见 Dockerfile），做不到降权就不启动
STDIO_USER = "mcp"
STDIO_HOME = "/home/mcp"
# 首次启动可能要先下载依赖包（npx / uvx），给足时间；之后走常驻进程
STDIO_STARTUP_SECONDS = 60.0
# 每个服务的常驻进程数上限：并发的调用各占一个进程
STDIO_POOL_SIZE = 2
# 进程闲置多久后回收
STDIO_IDLE_SECONDS = 600.0
STDIO_REAP_INTERVAL_SECONDS = 60.0
# 进程在调用期间退出不算服务宕机（换一个进程就好）；但短时间内反复退出说明服务本身有问题，暂停重试
STDIO_CRASH_WINDOW_SECONDS = 60.0
STDIO_CRASH_LIMIT = 3
# 取用空闲进程前确认存活的超时；调用失败后判断进程是否还在也用它
STDIO_HEALTH_SECONDS = 5.0
# 回收一个进程的等待上限（SDK 先关 stdin 等 2 秒，再对整个进程组 SIGKILL）
STDIO_STOP_SECONDS = 10.0
# 系统默认 PATH。不继承 skill-server 自己的 PATH——它带着 /opt/venv，那是本服务的依赖
STDIO_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# 除 PATH 外允许从本进程带入的语言、时区变量（存在才带）
STDIO_INHERITED_KEYS = ("LANG", "LC_ALL", "LC_CTYPE", "TZ")


class McpError(Exception):
    """连接或协议层失败：超时、网络不通、握手失败、工具不存在等。"""


class ProcessDied(McpError):
    """stdio 进程在调用期间退出。cooldown=True 表示短时间内反复退出，调用方应暂停重试。"""

    def __init__(self, message: str, *, cooldown: bool = False) -> None:
        super().__init__(message)
        self.cooldown = cooldown


def root_causes(exc: BaseException) -> List[BaseException]:
    """展开 ExceptionGroup / anyio TaskGroup，收集叶子异常。

    传输层的失败几乎都被包成 "unhandled errors in a TaskGroup (1 sub-exception)"，
    不展开的话管理员只能看到这一句。
    """
    leaves: List[BaseException] = []
    for sub in getattr(exc, "exceptions", None) or ():
        leaves.extend(root_causes(sub))
    return leaves or [exc]


def _first_line(exc: BaseException) -> str:
    """异常（含异常组）里第一个叶子异常的首行描述。"""
    leaf = root_causes(exc)[0]
    text = str(leaf).strip() or type(leaf).__name__
    return text.splitlines()[0][:200]


def _involves_cancellation(exc: BaseException) -> bool:
    return any(isinstance(leaf, asyncio.CancelledError) for leaf in root_causes(exc))


def stdio_blocker() -> Optional[str]:
    """无法安全启动 stdio 进程时返回原因，否则返回 None。

    与沙箱的约定一致——做不到降权就不启动：非 Linux、非 root、缺 setpriv、缺专用用户，
    任何一条不满足都拒绝，而不是退回以 root 运行第三方代码。
    """
    if sys.platform != "linux":
        return "本地 stdio 服务只支持 Linux 部署"
    if os.geteuid() != 0:
        return "skill-server 未以 root 运行，无法把 stdio 进程降权到专用用户"
    if shutil.which("setpriv") is None:
        return "运行环境缺少 setpriv，无法给 stdio 进程降权"
    try:
        pwd.getpwnam(STDIO_USER)
    except KeyError:
        return f"运行环境缺少专用用户 {STDIO_USER}"
    return None


def stdio_environment(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """stdio 子进程的完整环境：白名单 + 该服务自己配置的变量。

    绝不整体继承 skill-server 的环境——那里面有数据库、MinIO、服务令牌等凭证。
    """
    env: Dict[str, str] = {
        "HOME": STDIO_HOME,
        "USER": STDIO_USER,
        "LOGNAME": STDIO_USER,
        "PATH": STDIO_PATH,
    }
    for key in STDIO_INHERITED_KEYS:
        value = os.environ.get(key)
        if value:
            env[key] = value
    env.update(extra or {})
    return env


def default_stdio_launch(ep: ServerEndpoint) -> StdioServerParameters:
    """生产启动器：核对前提，再以专用低权限用户启动管理员填入的命令。

    setpriv 负责换 uid/gid、清空附加组；--no-new-privs 让子进程之后无法再经
    setuid 程序或文件能力提权。环境变量与工作目录见 stdio_environment / STDIO_HOME。
    """
    reason = stdio_blocker()
    if reason:
        raise McpError(reason)
    return StdioServerParameters(
        command="setpriv",
        args=[
            f"--reuid={STDIO_USER}",
            f"--regid={STDIO_USER}",
            "--clear-groups",
            "--no-new-privs",
            "--inh-caps=-all",
            "--",
            ep.command,
            *ep.args,
        ],
        env=stdio_environment(ep.env),
        cwd=STDIO_HOME,
    )


@dataclass(frozen=True)
class ServerEndpoint:
    """一份已解密的连接配置（仅存在于内存，绝不写日志）。"""

    name: str
    transport: str
    url: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    command: str = ""
    args: Tuple[str, ...] = ()
    env: Dict[str, str] = field(default_factory=dict)
    timeout_ms: int = 30000

    @property
    def timeout_seconds(self) -> float:
        return max(1.0, self.timeout_ms / 1000.0)

    @property
    def is_remote(self) -> bool:
        return self.transport in ("streamable_http", "sse")

    @property
    def secret_values(self) -> List[str]:
        """配置里的密钥值。出现在异常信息、子进程输出里时必须抹掉。"""
        values = [self.url, *(self.headers or {}).values(), *(self.env or {}).values()]
        return [v for v in values if v]


def budget_seconds(ep: ServerEndpoint) -> float:
    """网关侧一次调用的预算：单次调用超时 + 建连余量；stdio 还要盖住进程冷启动。"""
    base = ep.timeout_seconds + CONNECT_GRACE_SECONDS
    return base + (STDIO_STARTUP_SECONDS if ep.transport == "stdio" else 0.0)


@dataclass(frozen=True)
class RemoteTool:
    """外部服务上报的一个工具"""

    name: str
    input_schema: Dict[str, Any]
    description: str = ""
    title: str = ""
    annotations: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class CallOutcome:
    """一次调用的结果。is_error=True 表示外部服务自己报告工具执行出错。"""

    ok: bool
    text: str
    is_error: bool = False
    duration_ms: int = 0


def _annotations_dict(annotations: Any) -> Optional[Dict[str, Any]]:
    if annotations is None:
        return None
    if hasattr(annotations, "model_dump"):
        return annotations.model_dump(mode="json", exclude_none=True)
    return dict(annotations) if isinstance(annotations, dict) else None


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…[结果过长，已截断，原长度 {len(text)} 字符]"


def result_to_text(result: Any, limit: int = DEFAULT_MAX_RESULT_CHARS) -> Tuple[str, bool]:
    """MCP CallToolResult → (文本, 是否出错)。

    只把文本类内容原样交给模型；图片、音频、二进制资源转成占位符——对话模型不一定
    能消费它们，而 base64 原文会瞬间占满上下文。
    """
    parts: List[str] = []
    for block in getattr(result, "content", None) or []:
        kind = getattr(block, "type", "")
        if kind == "text":
            if block.text:
                parts.append(block.text)
        elif kind == "image":
            parts.append(f"[图片 {getattr(block, 'mime_type', '')}，未展示]")
        elif kind == "audio":
            parts.append(f"[音频 {getattr(block, 'mime_type', '')}，未播放]")
        elif kind == "resource":
            resource = getattr(block, "resource", None)
            if resource is not None and getattr(resource, "text", None) is not None:
                parts.append(str(resource.text))
            else:
                parts.append(
                    f"[二进制资源 {getattr(resource, 'uri', '')} "
                    f"{getattr(resource, 'mime_type', '')}，未展开]"
                )
        elif kind == "resource_link":
            parts.append(f"[资源链接 {getattr(block, 'uri', '')} {getattr(block, 'name', '')}]".strip())
        else:
            # 未知类型：给出结构化摘要，总好过静默丢弃
            try:
                parts.append(json.dumps(block.model_dump(mode="json"), ensure_ascii=False))
            except Exception:  # noqa: BLE001 —— 兜底为类型名
                parts.append(f"[{kind or '未知'} 内容]")

    structured = getattr(result, "structured_content", None)
    if structured is not None:
        try:
            parts.append("结构化结果：\n" + json.dumps(structured, ensure_ascii=False, indent=2))
        except (TypeError, ValueError):
            pass

    text = "\n".join(part for part in parts if part).strip() or "(工具没有返回任何内容)"
    if getattr(result, "is_error", False):
        text = "外部工具报告执行出错：\n" + text
    return _truncate(text, limit), bool(getattr(result, "is_error", False))


class _StdioProcess:
    """进程池里的一个 stdio 子进程：一条已握手的 MCP 会话，同一时刻只服务一次调用。

    会话由一个专属的宿主任务持有，进入与退出都发生在它里面：底层的 anyio 不允许在一个
    任务里进入取消作用域、到另一个任务里退出（会抛 RuntimeError），而取用、归还、回收
    分散在不同的请求任务中。别的任务只拿 self.client 发请求，不碰会话的生命周期。
    """

    # 子进程 stderr 的留存上限。它只用来诊断启动失败，不能让话多的服务写满磁盘
    STDERR_TRIM_AT_BYTES = 64 * 1024

    def __init__(self, name: str, params: StdioServerParameters, errlog: Any) -> None:
        self.client: Optional[Client] = None
        self.idle_since = time.monotonic()
        self._params = params
        self._errlog = errlog
        self._ready: asyncio.Future[Client] = asyncio.get_running_loop().create_future()
        self._gone = asyncio.Event()
        self._task = asyncio.create_task(self._host(), name=f"mcp-stdio:{name}")

    async def _host(self) -> None:
        try:
            async with Client(stdio_client(self._params, errlog=self._errlog)) as client:
                self.client = client
                if not self._ready.done():
                    self._ready.set_result(client)
                await self._gone.wait()  # 直到被通知回收；之后的收尾由本任务完成
        except asyncio.CancelledError:
            if not self._ready.done():
                self._ready.set_exception(McpError("进程启动被取消"))
            raise
        except BaseException as e:
            if not self._ready.done():
                self._ready.set_exception(e)
        finally:
            self._gone.set()

    async def start(self, timeout: float) -> Client:
        """等进程完成握手。失败或超时都会停掉进程，原因整理成 McpError。

        等待期间用 shield：调用方被取消不能连带打断握手——半截的会话没法干净收尾。
        进程停止后 stderr 文件仍保持打开，调用方读完末尾再调 close()。
        """
        try:
            async with asyncio.timeout(timeout):
                return await asyncio.shield(self._ready)
        except TimeoutError as e:
            await self.stop()
            raise McpError(f"进程启动超时（超过 {timeout:.0f} 秒）") from e
        except asyncio.CancelledError:
            await self.stop()
            self.close()
            raise
        except BaseException as e:
            await self.stop()
            first = _first_line(e)
            if first == "Connection closed" and self.stderr_tail():
                # SDK 对"进程在握手前退出"只会说这一句，真正的原因在进程自己的输出里
                first = "进程启动后即退出"
            raise McpError(first or "进程启动失败") from e

    async def stop(self) -> None:
        """通知宿主任务收尾并等它结束。结束不了的也不能卡住调用方。"""
        self._gone.set()
        # 还在握手里的宿主收不到通知（它没在等 _gone），直接取消——半截的会话由它自己展开清理
        if not self._ready.done():
            self._task.cancel()
        # asyncio.wait 不会把被等任务自己的异常或取消抛给调用方
        _, pending = await asyncio.wait({self._task}, timeout=STDIO_STOP_SECONDS)
        if pending:
            self._task.cancel()
            _, pending = await asyncio.wait({self._task}, timeout=STDIO_STOP_SECONDS)
            if pending:
                logger.error(f"stdio 进程的宿主任务迟迟不结束，已放弃等待: {self._task.get_name()}")
        # 启动失败时没人 await 这个 future，不取一下异常会触发 asyncio 的告警
        if self._ready.done() and not self._ready.cancelled():
            self._ready.exception()

    def stderr_tail(self, limit: int = 300) -> str:
        """子进程 stderr 的末尾几行。"""
        try:
            size = os.fstat(self._errlog.fileno()).st_size
            self._errlog.seek(max(0, size - limit * 4))
            return (self._errlog.read() or "").strip()[-limit:]
        except (OSError, ValueError):
            return ""

    def trim_stderr(self) -> None:
        try:
            if os.fstat(self._errlog.fileno()).st_size > self.STDERR_TRIM_AT_BYTES:
                self._errlog.seek(0)
                self._errlog.truncate()
        except (OSError, ValueError):
            pass

    def close(self) -> None:
        try:
            self._errlog.close()
        except OSError:  # pragma: no cover —— 关闭临时文件基本不会失败
            pass


class _StdioPool:
    """一个 stdio 服务的常驻进程池。

    进程在第一次调用时启动并保持运行；并发的调用各占一个进程，超出 STDIO_POOL_SIZE 的
    排队等空闲进程。进程在闲置期间退出是常态（被系统回收、自己崩溃），所以每次取用前
    都先确认存活，死了就换一个新的——对调用方来说只是一次多付启动时间。
    """

    def __init__(
        self,
        name: str,
        params: StdioServerParameters,
        *,
        secrets: Optional[List[str]] = None,
        size: int = STDIO_POOL_SIZE,
        startup_timeout: float = STDIO_STARTUP_SECONDS,
        idle_seconds: float = STDIO_IDLE_SECONDS,
    ) -> None:
        self.name = name
        self.params = params
        self.idle_seconds = idle_seconds
        self._secrets = [s for s in (secrets or []) if len(s) >= 4]
        self._startup_timeout = startup_timeout
        self._permits = asyncio.Semaphore(size)
        self._lock = asyncio.Lock()
        self._idle: List[_StdioProcess] = []
        self._crashes: List[float] = []
        self.in_use = 0
        self.closed = False

    @property
    def idle_count(self) -> int:
        return len(self._idle)

    @property
    def empty(self) -> bool:
        return not self._idle and self.in_use == 0

    # ------------------------------------------------------------------
    # 取用与归还
    # ------------------------------------------------------------------

    async def acquire(self) -> _StdioProcess:
        """取一个进程。调用方用完必须 release，哪怕中途出了异常。"""
        await self._permits.acquire()
        self.in_use += 1
        try:
            if self.closed:
                raise McpError("该服务的配置已变更，请重试")
            return await self._checkout()
        except BaseException:
            self.in_use -= 1
            self._permits.release()
            raise

    async def release(self, proc: _StdioProcess, healthy: bool) -> None:
        """归还进程。healthy=False（进程挂了、调用被超时取消）时直接回收。"""
        try:
            # 关池与归还可能同时发生：判断与放回必须在同一把锁里，否则进程会漏在池外
            async with self._lock:
                keep = not self.closed and healthy
                if keep:
                    proc.trim_stderr()
                    proc.idle_since = time.monotonic()
                    self._idle.append(proc)
            if not keep:
                await self._stop(proc)
        finally:
            self.in_use -= 1
            self._permits.release()

    async def close(self) -> None:
        """回收全部空闲进程；使用中的在归还时回收。之后不再提供进程。"""
        async with self._lock:
            self.closed = True
            procs, self._idle = self._idle, []
        for proc in procs:
            await self._stop(proc)

    async def reap(self) -> bool:
        """回收闲置过久的进程。返回该池是否已经用不到了（可以整体丢弃）。"""
        now = time.monotonic()
        async with self._lock:
            expired = [p for p in self._idle if now - p.idle_since >= self.idle_seconds]
            if expired:
                self._idle = [p for p in self._idle if p not in expired]
        for proc in expired:
            await self._stop(proc)
        return self.closed or self.empty

    def process_died_error(self, proc: _StdioProcess, exc: BaseException) -> ProcessDied:
        """进程在调用期间退出了：给出带 stderr 末尾的说明，并判断是否该暂停重试。"""
        detail = f"外部服务进程在调用期间退出（{_first_line(exc)}）"
        tail = self._mask(proc.stderr_tail(200))
        if tail:
            detail = f"{detail}\n进程输出：{tail}"
        return ProcessDied(detail, cooldown=self.note_crash())

    def note_crash(self) -> bool:
        now = time.monotonic()
        self._crashes = [t for t in self._crashes if now - t < STDIO_CRASH_WINDOW_SECONDS]
        self._crashes.append(now)
        return len(self._crashes) >= STDIO_CRASH_LIMIT

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    async def _checkout(self) -> _StdioProcess:
        async with self._lock:
            proc = self._idle.pop() if self._idle else None
        if proc is not None:
            if proc.client is not None and await self.alive(proc.client):
                return proc
            await self._stop(proc)  # 闲置期间退出了
        return await self._start()

    async def _start(self) -> _StdioProcess:
        # 子进程的 stderr 写进临时文件：启动失败时取末尾几行给管理员看。
        # 不接 sys.stderr——第三方服务的日志量不可控，不能直接灌进容器日志
        errlog = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")  # noqa: SIM115
        proc = _StdioProcess(self.name, self.params, errlog)
        try:
            await proc.start(self._startup_timeout)
        except McpError as e:
            tail = self._mask(proc.stderr_tail())
            proc.close()
            detail = self._mask(str(e))
            if tail:
                detail = f"{detail}\n进程输出：{tail}"
            logger.warning(f"stdio 服务 {self.name} 启动失败: {detail}")
            raise McpError(detail) from e
        logger.info(f"stdio 服务 {self.name} 进程已就绪")
        return proc

    @staticmethod
    async def alive(client: Client) -> bool:
        """进程是否还能响应。list_tools 是最轻的往返，对本地进程只是毫秒级。"""
        try:
            async with asyncio.timeout(STDIO_HEALTH_SECONDS):
                await client.list_tools()
            return True
        except Exception:  # noqa: BLE001 —— 任何异常都算不可用
            return False

    @staticmethod
    async def _stop(proc: _StdioProcess) -> None:
        await proc.stop()
        proc.close()

    def _mask(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text


class McpManager:
    """MCP 客户端封装：list_tools / call_tool。"""

    def __init__(
        self,
        *,
        max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
        stdio_launcher: Optional[Any] = None,
        stdio_startup_timeout: float = STDIO_STARTUP_SECONDS,
        stdio_idle_seconds: float = STDIO_IDLE_SECONDS,
    ) -> None:
        self._max_result_chars = max_result_chars
        self._stdio_startup_timeout = stdio_startup_timeout
        self._stdio_idle_seconds = stdio_idle_seconds
        # 最近一次连接失败：{服务名: (快速失败截止时刻, 原因)}
        self._down: Dict[str, Tuple[float, str]] = {}
        # stdio 启动器：把 ServerEndpoint 变成子进程启动参数。生产用降权包装，测试可换成直跑
        self._stdio_launcher = stdio_launcher or default_stdio_launch
        self._stdio: Dict[str, _StdioPool] = {}
        self._stdio_lock = asyncio.Lock()
        self._reaper: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------
    # 连接
    # ------------------------------------------------------------------

    @staticmethod
    def trust_env(url: str) -> bool:
        """这次出站是否沿用环境里的代理配置。

        回环地址、内网地址、不带点的主机名（容器名）一律直连；其余地址才读环境配置。
        不能放任默认行为：httpx2 经 urllib 的 getproxies() 取代理，在 macOS 上会拿到
        **系统代理**，且不看系统的例外列表——本机回环地址也会被送进代理；Linux 上则是
        HTTP_PROXY 等环境变量。内网的 MCP 服务绝不该被转发到代理。
        """
        host = (urlsplit(url).hostname or "").lower().strip("[]")
        if not host:
            return True
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return "." in host
        return not (
            ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified
        )

    @classmethod
    def make_http_client(
        cls,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[httpx2.Timeout] = None,
        trust_env: Optional[bool] = None,
    ) -> httpx2.AsyncClient:
        """构造 MCP 传输层用的 HTTP 客户端（默认值与 mcp 的 create_mcp_http_client 一致）。"""
        return httpx2.AsyncClient(
            headers=headers,
            timeout=timeout or httpx2.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT),
            trust_env=cls.trust_env(url) if trust_env is None else trust_env,
        )

    @asynccontextmanager
    async def _connect(self, ep: ServerEndpoint) -> Iterator[Client]:
        """按传输方式建连，退出时关闭。测试会替换这个方法以连接进程内的假服务。"""
        if ep.transport == "streamable_http":
            # 请求头与代理策略都必须经 http_client 传入；自己创建的 client 由自己负责关闭
            http = self.make_http_client(ep.url, headers=ep.headers or None)
            try:
                async with Client(
                    streamable_http_client(ep.url, http_client=http),
                    read_timeout_seconds=ep.timeout_seconds,
                ) as client:
                    yield client
            finally:
                await http.aclose()
        elif ep.transport == "sse":
            trust_env = self.trust_env(ep.url)
            async with Client(
                sse_client(
                    ep.url,
                    headers=ep.headers or None,
                    timeout=min(ep.timeout_seconds, 30.0),
                    sse_read_timeout=max(ep.timeout_seconds, 30.0),
                    httpx_client_factory=lambda headers, timeout, auth: self.make_http_client(
                        ep.url, headers=headers, timeout=timeout, trust_env=trust_env
                    ),
                ),
                read_timeout_seconds=ep.timeout_seconds,
            ) as client:
                yield client
        elif ep.transport == "stdio":
            # 进程不属于这次连接：用完归还进程池，由它决定留着还是回收。
            # 必须还给取用时那个池对象——中途配置变了的话，旧池已关闭，会直接回收这个进程
            pool = await self._pool_for(ep)
            proc = await pool.acquire()
            healthy = True
            try:
                yield proc.client
            except TimeoutError:
                # 工具执行超时：调用方的 asyncio.timeout 在代码块内把取消转成了 TimeoutError。
                # 被取消的请求还挂在进程里，进程本身却还活着（探活会通过），必须回收
                healthy = False
                raise
            except Exception as e:
                # 分不清"工具自己出错"与"进程挂了"：探一下，进程还在就留着继续用。
                # 被取消的请求还挂在进程里，同样不能留
                healthy = not _involves_cancellation(e) and await _StdioPool.alive(proc.client)
                if not healthy and not _involves_cancellation(e):
                    raise pool.process_died_error(proc, e) from e
                raise
            except BaseException:
                healthy = False
                raise
            finally:
                await pool.release(proc, healthy)
        else:
            raise McpError(f"暂不支持的传输方式: {ep.transport!r}")

    async def _pool_for(self, ep: ServerEndpoint) -> _StdioPool:
        """取该服务的进程池。配置与池内进程的启动参数不一致时，旧池整体回收再建新的。"""
        params = self._stdio_launcher(ep)
        async with self._stdio_lock:
            pool = self._stdio.get(ep.name)
            if pool is not None and pool.params != params:
                await pool.close()
                pool = None
            if pool is None:
                pool = _StdioPool(
                    ep.name,
                    params,
                    secrets=ep.secret_values,
                    startup_timeout=self._stdio_startup_timeout,
                    idle_seconds=self._stdio_idle_seconds,
                )
                self._stdio[ep.name] = pool
                self._ensure_reaper()
            return pool

    async def drop(self, name: str) -> None:
        """回收某个 stdio 服务的进程池。停用、删除时由管理面调用。"""
        async with self._stdio_lock:
            pool = self._stdio.pop(name, None)
        if pool is not None:
            await pool.close()

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop(), name="mcp-stdio-reaper")

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(STDIO_REAP_INTERVAL_SECONDS)
            try:
                await self._reap_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 —— 回收是保洁工作，不能因为它退出循环
                logger.warning(f"stdio 进程回收出错（下一轮继续）: {type(e).__name__}: {e}")

    async def _reap_once(self) -> None:
        async with self._stdio_lock:
            pools = list(self._stdio.items())
        # 结束进程可能要等几秒，不能占着锁——期间到来的调用还要取池
        stale = []
        for name, pool in pools:
            if await pool.reap():
                stale.append((name, pool))
        if stale:
            async with self._stdio_lock:
                for name, pool in stale:
                    # 同名的新池可能已经建好，只丢自己这一份
                    if self._stdio.get(name) is pool:
                        del self._stdio[name]

    async def _probe(self, ep: ServerEndpoint) -> Optional[str]:
        """握手前的可达性探测：返回明确的失败原因；无法判定返回 None。

        用同一个 URL、同样的请求头发一个 GET。对 MCP 端点而言 400/405 之类是正常回应
        （没有会话），视为"无法判定、继续握手"；只有连不上、认证被拒、地址不存在、
        服务端错误这些确定的情况才下结论。
        """
        if not ep.is_remote:
            return None
        host = urlsplit(ep.url).hostname or ""
        try:
            async with httpx2.AsyncClient(
                timeout=httpx2.Timeout(min(PROBE_TIMEOUT_SECONDS, ep.timeout_seconds)),
                follow_redirects=False,
                trust_env=self.trust_env(ep.url),
            ) as http:
                async with http.stream("GET", ep.url, headers=ep.headers or None) as resp:
                    status = resp.status_code
        except httpx2.ConnectTimeout:
            return f"连接 {host} 超时"
        except httpx2.ConnectError:
            return f"无法连接到 {host}（连接被拒绝或域名无法解析）"
        except httpx2.TimeoutException:
            # 服务端把连接挂住（典型是 SSE 端点）：不构成失败
            return None
        except httpx2.HTTPError as e:
            return f"请求外部服务失败（{type(e).__name__}）"
        except (httpx2.InvalidURL, ValueError):
            return "URL 格式不合法"

        if status in (401, 403):
            return self._auth_rejected(status, ep)
        if status == 404:
            return "外部服务地址不存在（HTTP 404），请检查 URL 路径"
        if status >= 500:
            return f"外部服务不可用（HTTP {status}）"
        return None

    @staticmethod
    def _auth_rejected(status: int, ep: ServerEndpoint) -> str:
        """认证被拒的原因：说清发了哪些请求头（只提名称），并提示最常见的几种填错。"""
        names = sorted(ep.headers or {})
        if not names:
            return f"外部服务拒绝访问（HTTP {status}）：这个服务要求认证，但配置里没有请求头"
        shown = "、".join(names[:4]) + (" 等" if len(names) > 4 else "")
        return (
            f"外部服务拒绝访问（HTTP {status}）：已按配置发送请求头 {shown}，但仍被拒绝。"
            "请核对这些请求头的名称和值（令牌类请求头的值通常是「Bearer <令牌>」，"
            "Bearer 后有一个空格，不要带引号或首尾空格）"
        )

    def _mark_down(self, ep: ServerEndpoint, detail: str) -> None:
        self._down[ep.name] = (time.monotonic() + FAIL_FAST_SECONDS, detail)

    def forget_failure(self, name: str) -> None:
        """配置变更或调用成功后调用：解除该服务的快速失败状态。"""
        self._down.pop(name, None)

    async def _explain(self, exc: BaseException, ep: ServerEndpoint) -> str:
        """把一次失败解释清楚。

        先看探测能否给出确定原因（远程传输：连接被拒、404、认证失败……）；本模块自己抛出的
        McpError 已经是面向管理员的描述（且已脱敏），原样返回；否则退回异常本身的描述。
        SDK 的 MCPError 是另一个类（只差大小写），不会被 isinstance 接住。
        """
        if isinstance(exc, McpError):
            return str(exc)
        try:
            reason = await self._probe(ep)
        except Exception:  # noqa: BLE001 —— 探测自身出错不应掩盖原始错误
            reason = None
        return reason or self._safe_detail(exc, ep)

    # ------------------------------------------------------------------
    # 对外能力
    # ------------------------------------------------------------------

    async def list_tools(self, ep: ServerEndpoint) -> List[RemoteTool]:
        """拉取工具清单（含分页）。失败抛 McpError。这是管理面动作，总是真实尝试。"""
        reason = await self._probe(ep)
        if reason:
            self._mark_down(ep, reason)
            raise McpError(reason)

        budget = max(LIST_BUDGET_SECONDS, budget_seconds(ep))
        try:
            async with asyncio.timeout(budget):
                async with self._connect(ep) as client:
                    tools: List[RemoteTool] = []
                    cursor: Optional[str] = None
                    while True:
                        page = await client.list_tools(cursor=cursor)
                        for tool in page.tools:
                            tools.append(
                                RemoteTool(
                                    name=tool.name,
                                    input_schema=dict(tool.input_schema or {}),
                                    description=tool.description or "",
                                    title=tool.title or "",
                                    annotations=_annotations_dict(tool.annotations),
                                )
                            )
                        cursor = getattr(page, "next_cursor", None)
                        if not cursor:
                            break
            self.forget_failure(ep.name)
            return tools
        except TimeoutError as e:
            raise McpError(f"连接超时（超过 {budget:.0f} 秒），外部服务没有完成握手") from e
        except Exception as e:
            detail = await self._explain(e, ep)
            self._mark_down(ep, detail)
            raise McpError(detail) from e

    async def call_tool(
        self,
        ep: ServerEndpoint,
        tool_name: str,
        arguments: Optional[Dict[str, Any]],
    ) -> CallOutcome:
        """调用一个工具。工具自身报错以 is_error 返回；连接/协议层失败抛 McpError。"""
        down = self._down.get(ep.name)
        if down and down[0] > time.monotonic():
            raise McpError(f"外部服务近期不可用（{down[1]}），稍后自动重试")

        started = time.perf_counter()
        budget = budget_seconds(ep)
        # connecting 为真表示还没拿到连接：此时超时是"连不上 / 起不来"，而不是工具执行太慢
        connecting = True
        try:
            async with asyncio.timeout(budget):
                async with self._connect(ep) as client:
                    connecting = False
                    # 工具本身的执行时间。统一用取消来管：stdio 下被取消的请求还挂在进程里，
                    # _connect 会把进程回收；若交给 SDK 的读超时，那会走"失败"路径——
                    # 连累同一服务的其他工具，还把卡住的进程留在池里
                    async with asyncio.timeout(ep.timeout_seconds):
                        result = await client.call_tool(tool_name, arguments or {})
            text, is_error = result_to_text(result, self._max_result_chars)
            self.forget_failure(ep.name)
            return CallOutcome(
                ok=not is_error,
                text=text,
                is_error=is_error,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
        except TimeoutError as e:
            if connecting:
                detail = f"连接超时（超过 {budget:.0f} 秒），外部服务没有就绪"
                self._mark_down(ep, detail)
            else:
                # stdio 的超时多是个别工具卡住：进程已被回收，不该连累同一服务的其他工具
                detail = f"调用超时（超过 {ep.timeout_seconds:.0f} 秒）"
                if ep.is_remote:
                    self._mark_down(ep, detail)
            raise McpError(detail) from e
        except ProcessDied as e:
            if e.cooldown:
                self._mark_down(ep, f"{e}；短时间内反复退出，{FAIL_FAST_SECONDS:.0f} 秒内不再重试")
            raise
        except Exception as e:
            detail = await self._explain(e, ep)
            self._mark_down(ep, detail)
            raise McpError(detail) from e

    async def aclose(self) -> None:
        """释放长连接资源：回收全部 stdio 进程并停掉回收任务。远程传输每次操作后即关。"""
        if self._reaper is not None:
            self._reaper.cancel()
            self._reaper = None
        async with self._stdio_lock:
            pools, self._stdio = list(self._stdio.values()), {}
        for pool in pools:
            await pool.close()

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    @classmethod
    def _safe_detail(cls, exc: BaseException, ep: ServerEndpoint) -> str:
        """把异常转成可读原因，并抹掉 URL、请求头、环境变量的值——异常信息会进日志和接口响应。

        先脱敏再截断：反过来会留下被截断到一半的密钥。除整体替换外，再对任何 URL 的
        查询串做一次通用遮盖（查询串里常带 key，且异常里出现的 URL 可能与本服务的略有出入）。
        """
        leaves = root_causes(exc)

        def status_of(err: BaseException) -> Optional[int]:
            return getattr(getattr(err, "response", None), "status_code", None)

        chosen = next((leaf for leaf in leaves if status_of(leaf) is not None), leaves[0])
        status = status_of(chosen)
        detail = f"外部服务返回 HTTP {status}" if status is not None else (str(chosen).strip() or type(chosen).__name__)

        for secret in ep.secret_values:
            if len(secret) >= 4:
                detail = detail.replace(secret, "***")
        detail = re.sub(r"\?[^\s\"']*", "?***", detail)
        return detail[:300]


__all__ = [
    "CONNECT_GRACE_SECONDS",
    "DEFAULT_MAX_RESULT_CHARS",
    "STDIO_HOME",
    "STDIO_IDLE_SECONDS",
    "STDIO_POOL_SIZE",
    "STDIO_STARTUP_SECONDS",
    "STDIO_USER",
    "CallOutcome",
    "McpError",
    "McpManager",
    "ProcessDied",
    "RemoteTool",
    "ServerEndpoint",
    "budget_seconds",
    "default_stdio_launch",
    "result_to_text",
    "root_causes",
    "stdio_blocker",
    "stdio_environment",
]
