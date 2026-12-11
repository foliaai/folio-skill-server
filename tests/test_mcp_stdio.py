#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""stdio 传输测试：降权启动参数、环境白名单、进程池的取用与回收、失败诊断、管理面接入。

进程池用真子进程（tests/stdio_servers/demo_server.py，走 stdin/stdout 的 MCP 卋试）；
启动器换成"直跑"版本，因为 macOS 与非 root 环境做不了降权。
降权本身（setpriv、专用用户 mcp、子进程环境里没有本服务凭证）在 Linux 容器里验证，
这里只验证它产出的启动参数。
"""

from __future__ import annotations

import asyncio
import os
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import main as main_module
import mcp_manager
from api.dependencies.service_token import ENV_KEY as SERVICE_TOKEN_ENV
from api.routers.mcp import router as mcp_router
from auth_helpers import ADMIN, install_test_verifier
from mcp_fakes import (
    DEMO_STDIO_SCRIPT,
    FakeMcpRepository,
    pid_of,
    plain_stdio_launcher,
    process_alive,
    stdio_endpoint,
)
from mcp_manager import (
    STDIO_CRASH_LIMIT,
    STDIO_STOP_SECONDS,
    STDIO_HOME,
    STDIO_PATH,
    STDIO_POOL_SIZE,
    STDIO_USER,
    McpError,
    McpManager,
    budget_seconds,
    default_stdio_launch,
    stdio_blocker,
    stdio_environment,
)
from mcp_secrets import SecretBox, generate_key
from mcp_service import InvalidConfig, McpService, NotFound

SERVICE_TOKEN = "unit-test-service-token-0123456789"
INTERNAL = {"X-Folio-Service-Token": SERVICE_TOKEN, "X-Folio-User-Id": "u-alice"}
ENV_SECRET = "TOPSECRET-ENV-TOKEN"
DEMO_TOOLS = sorted(
    [
        "add", "crash", "env", "env_names", "fail", "identity", "pid", "proc_field", "read_file", "slow",
        "slow_pid", "write_probe",
    ]
)


def _manager(**kwargs) -> McpManager:
    return McpManager(stdio_launcher=plain_stdio_launcher(), **kwargs)


async def _pid(manager: McpManager, ep) -> int:
    return pid_of(await manager.call_tool(ep, "pid", {}))


async def _until_dead(pid: int, timeout: float = 5.0) -> bool:
    """进程退出到被回收之间有一点延迟，轮询等待"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if not process_alive(pid):
            return True
        await asyncio.sleep(0.05)
    return False


# ---------------------------------------------------------------------------
# 启动参数：降权与环境白名单
# ---------------------------------------------------------------------------


def _linux_root(monkeypatch, *, which="/usr/bin/setpriv", user_exists=True) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(mcp_manager.shutil, "which", lambda name: which)
    if user_exists:
        monkeypatch.setattr(mcp_manager.pwd, "getpwnam", lambda name: object())
    else:
        def missing(name):
            raise KeyError(name)
        monkeypatch.setattr(mcp_manager.pwd, "getpwnam", missing)


def _pretend(monkeypatch, *, platform=None, euid=None, which=..., user_exists=True) -> None:
    """伪造运行环境，逐条触发 stdio_blocker 的拒绝条件"""
    if platform is not None:
        monkeypatch.setattr(sys, "platform", platform)
    if euid is not None:
        monkeypatch.setattr(os, "geteuid", lambda: euid)
    if which is not ...:
        monkeypatch.setattr(mcp_manager.shutil, "which", lambda name: which)
    if user_exists:
        monkeypatch.setattr(mcp_manager.pwd, "getpwnam", lambda name: object())
    else:

        def missing(name):
            raise KeyError(name)

        monkeypatch.setattr(mcp_manager.pwd, "getpwnam", missing)


@pytest.mark.parametrize(
    "environment,fragment",
    [
        (dict(platform="darwin"), "只支持 Linux"),
        (dict(platform="linux", euid=1000), "未以 root 运行"),
        (dict(platform="linux", euid=0, which=None), "缺少 setpriv"),
        (dict(platform="linux", euid=0, which="/usr/bin/setpriv", user_exists=False), "缺少专用用户"),
    ],
)
def test_stdio_is_refused_when_privileges_cannot_be_dropped(monkeypatch, environment, fragment):
    """做不到降权就拒绝启动，而不是退回以 root 运行第三方代码"""
    _pretend(monkeypatch, **environment)
    assert fragment in stdio_blocker()


def test_stdio_is_allowed_on_linux_root_with_setpriv_and_user(monkeypatch):
    _pretend(monkeypatch, platform="linux", euid=0, which="/usr/bin/setpriv")
    assert stdio_blocker() is None


def test_environment_is_a_whitelist_plus_server_variables(monkeypatch):
    """子进程的环境里绝不能出现 skill-server 自己的凭证，也不带它的 PATH（含 /opt/venv）"""
    for key in ("LANG", "LC_ALL", "LC_CTYPE", "TZ"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PATH", "/opt/venv/bin:/usr/bin")
    monkeypatch.setenv("MYSQL_PASSWORD", "db-secret")
    monkeypatch.setenv("MINIO_SECRET_KEY", "minio-secret")
    monkeypatch.setenv("MCP_SERVICE_TOKEN", "token-secret")
    monkeypatch.setenv("MCP_SECRET_KEY", "fernet-secret")

    env = stdio_environment({"API_TOKEN": "server-secret"})

    assert set(env) == {"HOME", "USER", "LOGNAME", "PATH", "API_TOKEN"}
    assert env["HOME"] == STDIO_HOME and env["USER"] == STDIO_USER and env["LOGNAME"] == STDIO_USER
    assert env["PATH"] == STDIO_PATH
    assert env["API_TOKEN"] == "server-secret"


def test_environment_carries_locale_and_timezone_when_present(monkeypatch):
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    monkeypatch.delenv("LC_ALL", raising=False)
    env = stdio_environment()
    assert env["LANG"] == "C.UTF-8" and env["TZ"] == "Asia/Shanghai" and "LC_ALL" not in env


def test_default_launch_runs_the_command_as_the_dedicated_user(monkeypatch):
    _pretend(monkeypatch, platform="linux", euid=0, which="/usr/bin/setpriv")
    ep = mcp_manager.ServerEndpoint(
        name="demo", transport="stdio", command="/usr/local/bin/npx", args=("-y", "some-mcp"),
        env={"API_TOKEN": ENV_SECRET},
    )

    params = default_stdio_launch(ep)

    assert params.command == "setpriv"
    assert params.args[:6] == [
        f"--reuid={STDIO_USER}",
        f"--regid={STDIO_USER}",
        "--clear-groups",
        "--no-new-privs",
        "--inh-caps=-all",
        "--",
    ]
    # "--" 之后才是管理员填的命令：它即便以 - 开头也不会被当成 setpriv 的选项
    assert params.args[6:] == ["/usr/local/bin/npx", "-y", "some-mcp"]
    assert params.cwd == STDIO_HOME
    assert params.env["API_TOKEN"] == ENV_SECRET and params.env["HOME"] == STDIO_HOME


def test_default_launch_refuses_without_prerequisites(monkeypatch):
    _pretend(monkeypatch, platform="linux", euid=1000)
    with pytest.raises(McpError, match="未以 root 运行"):
        default_stdio_launch(stdio_endpoint())


def test_stdio_budget_covers_process_startup():
    remote = mcp_manager.ServerEndpoint(name="r", transport="sse", url="http://x/sse", timeout_ms=5000)
    assert budget_seconds(remote) == pytest.approx(5 + 10)
    assert budget_seconds(stdio_endpoint(timeout_ms=5000)) == pytest.approx(75.0)


# ---------------------------------------------------------------------------
# 进程池
# ---------------------------------------------------------------------------


async def test_processes_are_reused_across_calls():
    manager = _manager()
    ep = stdio_endpoint()

    assert sorted(t.name for t in await manager.list_tools(ep)) == DEMO_TOOLS
    first = await _pid(manager, ep)
    second = await _pid(manager, ep)
    outcome = await manager.call_tool(ep, "add", {"a": 40, "b": 2})

    assert first == second
    assert outcome.ok and outcome.text.startswith("42")
    await manager.aclose()


async def test_concurrent_calls_are_capped_by_pool_size():
    manager = _manager()
    ep = stdio_endpoint()

    outcomes = await asyncio.gather(*(manager.call_tool(ep, "slow_pid", {"seconds": 0.4}) for _ in range(6)))

    pids = {int(o.text.splitlines()[0]) for o in outcomes}
    assert len(pids) == STDIO_POOL_SIZE
    await manager.aclose()


async def test_crashed_process_is_replaced_without_cooldown():
    manager = _manager()
    ep = stdio_endpoint()
    old = await _pid(manager, ep)

    with pytest.raises(McpError, match="进程在调用期间退出"):
        await manager.call_tool(ep, "crash", {})

    new = await _pid(manager, ep)
    assert new != old and await _until_dead(old)
    assert manager._down == {}, "进程崩一次不该让同一服务的其他工具在 30 秒内都被拒绝"
    await manager.aclose()


async def test_repeated_crashes_trigger_cooldown():
    manager = _manager()
    ep = stdio_endpoint()
    for _ in range(STDIO_CRASH_LIMIT):
        with pytest.raises(McpError, match="进程在调用期间退出"):
            await manager.call_tool(ep, "crash", {})

    with pytest.raises(McpError, match="反复退出"):
        await manager.call_tool(ep, "pid", {})
    await manager.aclose()


async def test_process_killed_while_idle_is_replaced():
    manager = _manager()
    ep = stdio_endpoint()
    old = await _pid(manager, ep)
    os.kill(old, 9)
    await asyncio.sleep(0.2)

    new = await _pid(manager, ep)
    assert new != old
    await manager.aclose()


async def test_timed_out_call_recycles_its_process_and_spares_other_tools():
    manager = _manager()
    ep = stdio_endpoint(timeout_ms=1000)
    stuck = await _pid(manager, ep)

    with pytest.raises(McpError, match="调用超时（超过 1 秒）"):
        await manager.call_tool(ep, "slow", {"seconds": 5})

    assert await _until_dead(stuck), "被取消的请求还挂在进程里，进程必须回收"
    fresh = await _pid(manager, ep)
    assert fresh != stuck
    assert manager._down == {}
    await manager.aclose()


async def test_startup_failure_reports_process_stderr_with_secrets_masked():
    manager = _manager()
    ep = stdio_endpoint("crashy", "--crash-on-start", env={"DEMO_TOKEN": ENV_SECRET})

    with pytest.raises(McpError) as caught:
        await manager.list_tools(ep)

    message = str(caught.value)
    assert "进程启动后即退出" in message
    assert "配置文件缺失" in message
    assert ENV_SECRET not in message and "***" in message


async def test_calls_fail_fast_after_a_startup_failure():
    manager = _manager()
    ep = stdio_endpoint("crashy", "--crash-on-start")

    with pytest.raises(McpError, match="进程启动后即退出"):
        await manager.call_tool(ep, "pid", {})
    with pytest.raises(McpError, match="近期不可用"):
        await manager.call_tool(ep, "pid", {})
    await manager.aclose()


async def test_unknown_command_is_reported_clearly():
    manager = _manager()
    with pytest.raises(McpError, match="No such file or directory.*definitely-not-a-command"):
        await manager.list_tools(stdio_endpoint("missing", command="definitely-not-a-command"))
    await manager.aclose()


async def test_startup_timeout_stops_the_hung_process():
    manager = _manager(stdio_startup_timeout=1.0)
    ep = stdio_endpoint("hang", "--hang")
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(McpError, match="进程启动超时（超过 1 秒）"):
        await manager.list_tools(ep)

    pool = manager._stdio["hang"]
    assert pool.idle_count == 0 and pool.in_use == 0, "启动超时的进程必须被回收"
    assert loop.time() - started < STDIO_STOP_SECONDS, "回收卡在握手里的进程不该久等"
    await manager.aclose()


async def test_drop_and_aclose_terminate_processes():
    manager = _manager()
    ep = stdio_endpoint()
    outcomes = await asyncio.gather(*(manager.call_tool(ep, "slow_pid", {"seconds": 0.2}) for _ in range(2)))
    pids = [int(o.text.splitlines()[0]) for o in outcomes]

    await manager.drop("demo")

    assert "demo" not in manager._stdio
    assert all([await _until_dead(pid) for pid in pids])

    again = await _pid(manager, ep)  # 取用会重新拉起
    await manager.aclose()
    assert await _until_dead(again)


async def test_pool_is_replaced_when_configuration_changes():
    manager = _manager()
    before = stdio_endpoint(env={"VARIANT": "1"})
    after = stdio_endpoint(env={"VARIANT": "2"})
    old = await _pid(manager, before)
    assert "1" in (await manager.call_tool(before, "env", {"name": "VARIANT"})).text

    outcome = await manager.call_tool(after, "env", {"name": "VARIANT"})

    assert "2" in outcome.text.splitlines()[0]
    assert await _until_dead(old), "旧配置的进程不能留着"
    await manager.aclose()


async def test_idle_processes_are_reaped():
    manager = _manager(stdio_idle_seconds=0.2)
    pid = await _pid(manager, stdio_endpoint())
    await asyncio.sleep(0.3)

    await manager._reap_once()

    assert await _until_dead(pid)
    assert manager._stdio == {}, "空池一并丢弃"
    await manager.aclose()


async def test_calls_work_from_different_tasks_than_the_one_that_started_the_process():
    """生产形态：启动、调用、回收分散在不同的请求任务里"""

    async def request(manager, ep):
        return await manager.call_tool(ep, "pid", {})

    manager = _manager()
    ep = stdio_endpoint()
    first = pid_of(await asyncio.create_task(request(manager, ep)))
    await asyncio.create_task(manager.drop("demo"))
    second = pid_of(await asyncio.create_task(request(manager, ep)))
    await asyncio.create_task(manager.aclose())
    await asyncio.sleep(0.2)

    assert first != second
    assert not process_alive(first) and not process_alive(second)


# ---------------------------------------------------------------------------
# 管理面
# ---------------------------------------------------------------------------

STDIO_PAYLOAD = {
    "name": "local",
    "display_name": "本地演示",
    "description": "跑在服务器上的 MCP 服务",
    "transport": "stdio",
    "command": sys.executable,
    "args": [DEMO_STDIO_SCRIPT],
    "env": [{"name": "DEMO_TOKEN", "value": ENV_SECRET}],
    "timeout_ms": 5000,
}


def _stdio_service(manager: McpManager = None) -> McpService:
    return McpService(
        repo=FakeMcpRepository(),  # type: ignore[arg-type]
        manager=manager or _manager(),
        secrets=SecretBox(generate_key()),
    )


async def test_stdio_config_is_accepted_and_stored_encrypted():
    svc = _stdio_service()

    detail = await svc.create(dict(STDIO_PAYLOAD), user_id="admin-1")

    server = detail["server"]
    assert (server["command"], server["args"]) == (sys.executable, [DEMO_STDIO_SCRIPT])
    assert server["url"] == "" and server["headers"] == []
    assert server["env"] == [{"name": "DEMO_TOKEN", "configured": True}]
    assert sorted(t["name"] for t in detail["tools"]) == DEMO_TOOLS

    record = svc._repo.servers["local"]
    assert ENV_SECRET not in record.secrets_enc, "环境变量里的密钥必须加密落盘"
    assert svc._decrypt(record)["env"] == {"DEMO_TOKEN": ENV_SECRET}
    await svc.aclose()


async def test_stdio_server_round_trip_through_the_gateway():
    svc = _stdio_service()
    await svc.create(dict(STDIO_PAYLOAD), user_id="admin-1")

    export = await svc.enabled_tools()
    outcome = await svc.call("mcp_local__add", {"a": 2, "b": 3}, user_id="u-alice")
    echoed = await svc.call("mcp_local__env", {"name": "DEMO_TOKEN"}, user_id="u-alice")

    assert export["max_wait_seconds"] == pytest.approx(5 + 10 + 60 + 2), "等待上限要盖住进程冷启动"
    assert outcome["ok"] and outcome["text"].startswith("5")
    assert echoed["text"].startswith(ENV_SECRET), "服务自己配置的环境变量要传进去"
    await svc.aclose()


async def test_disabling_and_deleting_release_processes():
    manager = _manager()
    svc = _stdio_service(manager)
    await svc.create(dict(STDIO_PAYLOAD), user_id="admin-1")
    record = svc._repo.servers["local"]
    pid = await _pid(manager, svc._endpoint_for(record, svc._decrypt(record)))

    await svc.set_enabled("local", False, user_id="admin-1")

    assert "local" not in manager._stdio and await _until_dead(pid)
    with pytest.raises(NotFound):
        await svc.call("mcp_local__pid", {}, user_id="u-alice")

    await svc.set_enabled("local", True, user_id="admin-1")
    assert "mcp_local__pid" in [t["name"] for t in (await svc.enabled_tools())["tools"]]
    await svc.call("mcp_local__pid", {}, user_id="u-alice")
    assert "local" in manager._stdio

    await svc.delete("local", user_id="admin-1")
    assert "local" not in manager._stdio
    await svc.aclose()


async def test_blank_env_value_keeps_the_saved_secret_and_absent_removes_it():
    svc = _stdio_service()
    await svc.create(dict(STDIO_PAYLOAD), user_id="admin-1")

    kept = {**STDIO_PAYLOAD, "env": [{"name": "DEMO_TOKEN", "value": ""}]}
    await svc.update("local", kept, user_id="admin-1")
    assert svc._decrypt(svc._repo.servers["local"])["env"] == {"DEMO_TOKEN": ENV_SECRET}

    removed = {**STDIO_PAYLOAD, "env": []}
    await svc.update("local", removed, user_id="admin-1")
    assert svc._decrypt(svc._repo.servers["local"])["env"] == {}
    await svc.aclose()


async def test_stdio_validation_rules():
    svc = _stdio_service()
    record, plain = svc._validate({**STDIO_PAYLOAD, "args": "-y\n  some-mcp\n\n"}, None)
    assert record.command == sys.executable and record.args == ["-y", "some-mcp"]
    assert plain == {"url": "", "headers": {}, "env": {"DEMO_TOKEN": ENV_SECRET}}

    with pytest.raises(InvalidConfig, match="不支持 shell 写法"):
        svc._validate({**STDIO_PAYLOAD, "command": "npx | cat"}, None)
    await svc.aclose()


# ---------------------------------------------------------------------------
# 接口层
# ---------------------------------------------------------------------------


def test_stdio_server_can_be_managed_and_called_over_http(monkeypatch):
    install_test_verifier()
    manager = _manager()
    svc = _stdio_service(manager)
    monkeypatch.setattr(main_module, "_mcp_service", svc)
    monkeypatch.setenv(SERVICE_TOKEN_ENV, SERVICE_TOKEN)
    app = FastAPI()
    app.include_router(mcp_router)

    with TestClient(app) as client:
        created = client.post("/mcp-servers", json=STDIO_PAYLOAD, headers=ADMIN)
        assert created.status_code == 201, created.text
        assert ENV_SECRET not in created.text

        listed = client.get("/mcp-servers/local", headers=ADMIN).json()["data"]
        assert listed["server"]["command"] == sys.executable
        assert [t["name"] for t in listed["tools"]] == DEMO_TOOLS

        called = client.post(
            "/internal/mcp/call", json={"tool": "mcp_local__add", "arguments": {"a": 40, "b": 2}}, headers=INTERNAL
        )
        assert called.status_code == 200, called.text
        assert called.json()["data"]["text"].startswith("42")

        rejected = client.post(
            "/mcp-servers",
            json={**STDIO_PAYLOAD, "name": "bad", "command": "npx | cat"},
            headers=ADMIN,
        )
        assert rejected.status_code == 422 and "可执行文件名" in rejected.json()["detail"]
