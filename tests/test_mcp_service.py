#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""MCP 管理面（mcp_service）测试：校验、凭证、启停与版本号、导出与调用路由。

用内存仓储 + 进程内演示服务，不依赖 MySQL 与网络。
"""

from __future__ import annotations

import json

import pytest
from mcp.server.mcpserver import MCPServer

from mcp_fakes import SAMPLE_PAYLOAD, STATUS_ERROR, STATUS_OK, make_service, patch_inprocess, patch_unreachable
from mcp_manager import McpError as TransportError
from mcp_secrets import SecretBox, generate_key
from mcp_service import (
    MAX_TOTAL_TOOLS,
    ConnectionFailed,
    DuplicateName,
    InvalidConfig,
    McpError,
    NotConfigured,
    NotFound,
    full_tool_name,
)

ALL_TOOLS = ["mcp_demo__add", "mcp_demo__fail", "mcp_demo__greet"]


def _payload(**overrides) -> dict:
    data = json.loads(json.dumps(SAMPLE_PAYLOAD))
    data.update(overrides)
    return data


async def _created(**overrides) -> object:
    svc = make_service()
    await svc.create(_payload(**overrides), user_id="admin-1")
    return svc


def _names(export: dict) -> list:
    return sorted(t["name"] for t in export["tools"])


# ---------------------------------------------------------------------------
# 新增：连接成功才保存，凭证加密落盘
# ---------------------------------------------------------------------------


async def test_create_is_rejected_when_connection_fails():
    svc = make_service(reachable=False)
    with pytest.raises(ConnectionFailed, match="测试模拟"):
        await svc.create(_payload(), user_id="admin-1")
    assert svc._repo.list_servers() == []
    assert svc._repo.version() == 0, "保存失败不应推进版本号"


async def test_create_stores_encrypted_secrets_and_tool_snapshot():
    svc = make_service()
    detail = await svc.create(_payload(), user_id="admin-1")

    repo = svc._repo
    stored = await svc._db(repo.get_server, "demo")
    assert stored is not None
    assert "TOPSECRET" not in stored.secrets_enc and "mcp.example.com" not in stored.secrets_enc
    plain = svc._secrets.decrypt(stored.secrets_enc)  # type: ignore[union-attr]
    assert plain == {
        "url": "https://mcp.example.com/mcp?key=TOPSECRET-QUERY",
        "headers": {"Authorization": "Bearer TOPSECRET-BEARER", "X-API-Key": "TOPSECRET-APIKEY"},
        "env": {},  # 远程服务没有环境变量；三种传输的机密结构保持一致
    }
    assert stored.command is None and stored.args == []
    assert stored.status == STATUS_OK and stored.created_by == "admin-1" and stored.enabled
    assert stored.last_checked_at is not None

    assert [t["name"] for t in detail["tools"]] == ["add", "fail", "greet"]
    assert detail["server"]["tool_count"] == 3
    assert await svc._db(repo.version) == 1


async def test_views_never_expose_secrets():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    for view in (await svc.list_servers(), await svc.get_server("demo")):
        dumped = json.dumps(view, default=str)
        assert "TOPSECRET" not in dumped
    server = (await svc.get_server("demo"))["server"]
    assert server["url"] == "https://mcp.example.com/mcp?key=***"
    assert server["headers"] == [
        {"name": "Authorization", "configured": True},
        {"name": "X-API-Key", "configured": True},
    ]


async def test_duplicate_name_is_rejected():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    with pytest.raises(DuplicateName):
        await svc.create(_payload(), user_id="admin-1")


async def test_display_name_defaults_to_identifier():
    svc = make_service()
    detail = await svc.create(_payload(display_name="   "), user_id="admin-1")
    assert detail["server"]["display_name"] == "demo"


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": "Bad-Name"},
        {"name": "1abc"},
        {"name": "a" * 41},
        {"name": ""},
        {"url": "ftp://mcp.example.com/mcp"},
        {"url": "mcp.example.com/mcp"},
        {"url": "https://mcp.example.com/m cp"},
        {"transport": "stdio", "command": "", "url": ""},
        {"transport": "stdio", "command": "npx | cat", "url": ""},
        {"transport": "stdio", "command": "npx", "url": "", "env": [{"name": "BAD-NAME", "value": "x"}]},
        {"transport": "carrier-pigeon"},
        {"timeout_ms": 500},
        {"timeout_ms": 300001},
        {"timeout_ms": "abc"},
        {"headers": [{"name": "Bad Header", "value": "x"}]},
        {"headers": [{"name": "X-A", "value": "a\nb"}]},
        {"headers": [{"name": f"H{i}", "value": "v"} for i in range(33)]},
    ],
)
async def test_invalid_configs_are_rejected(overrides):
    svc = make_service()
    with pytest.raises(InvalidConfig):
        await svc.create(_payload(**overrides), user_id="admin-1")
    assert svc._repo.list_servers() == []


# ---------------------------------------------------------------------------
# 编辑：留空沿用已保存的密钥
# ---------------------------------------------------------------------------


async def test_update_keeps_secrets_left_blank_and_overrides_filled_ones():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    svc._endpoints.clear()  # 确保走的是库里的密文，而不是内存缓存

    await svc.update(
        "demo",
        _payload(
            display_name="新名字",
            headers=[
                {"name": "Authorization", "value": ""},  # 留空：沿用
                {"name": "X-API-Key", "value": "NEW-KEY"},  # 填了：覆盖
                # 没出现在表单里的会被删除（这里没有多余的旧请求头）
                {"name": "X-Extra", "value": "E"},  # 新增
            ],
        ),
        user_id="admin-2",
    )
    stored = svc._repo.get_server("demo")
    plain = svc._secrets.decrypt(stored.secrets_enc)  # type: ignore[union-attr]
    assert plain["headers"] == {
        "Authorization": "Bearer TOPSECRET-BEARER",
        "X-API-Key": "NEW-KEY",
        "X-Extra": "E",
    }
    assert stored.display_name == "新名字"
    assert stored.created_by == "admin-1", "创建人不随编辑改变"
    assert svc._repo.version() == 2


async def test_update_omitted_secret_entries_are_removed():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    svc._endpoints.clear()
    await svc.update("demo", _payload(headers=[]), user_id="admin-1")
    stored = svc._repo.get_server("demo")
    assert svc._secrets.decrypt(stored.secrets_enc)["headers"] == {}  # type: ignore[union-attr]


async def test_update_rejects_name_change_and_unknown_server():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    with pytest.raises(InvalidConfig, match="不可修改"):
        await svc.update("demo", _payload(name="other"), user_id="admin-1")
    with pytest.raises(NotFound):
        await svc.update("nope", _payload(name="nope"), user_id="admin-1")


async def test_update_with_unreachable_config_leaves_saved_copy_untouched():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    before = svc._repo.get_server("demo")
    patch_unreachable(svc._manager)
    with pytest.raises(ConnectionFailed):
        await svc.update("demo", _payload(url="https://changed.example.com/mcp"), user_id="admin-1")
    assert svc._repo.get_server("demo") == before


async def test_test_config_uses_saved_secrets_for_blank_values():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    tools = await svc.test_config(_payload(headers=[{"name": "Authorization", "value": ""}]))
    assert sorted(t["name"] for t in tools) == ["add", "fail", "greet"]
    assert svc._repo.version() == 1, "测试连接不落盘、不推进版本号"


async def test_test_config_reports_connection_failure():
    svc = make_service(reachable=False)
    with pytest.raises(ConnectionFailed):
        await svc.test_config(_payload())


# ---------------------------------------------------------------------------
# 启停、版本号与导出
# ---------------------------------------------------------------------------


async def test_enabled_tools_export_and_version_cache():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")

    export = await svc.enabled_tools()
    assert _names(export) == ALL_TOOLS and export["version"] == 1
    # 默认 30 秒超时：对话侧最多等 30 + 建连余量 10 + 往返余量 2 = 42 秒
    assert export["max_wait_seconds"] == 42.0
    add = next(t for t in export["tools"] if t["name"] == "mcp_demo__add")
    assert add["server"] == "demo" and sorted(add["input_schema"]["properties"]) == ["a", "b"]

    calls = 0
    original = svc._repo.list_enabled_tools

    def counting():
        nonlocal calls
        calls += 1
        return original()

    svc._repo.list_enabled_tools = counting  # type: ignore[method-assign]
    await svc.enabled_tools()
    await svc.enabled_tools()
    assert calls == 0, "版本号没变时不应重复读库"

    # 任何变更都会推进版本号 → 下一次拉取重建一次，随后继续命中缓存
    await svc.set_tool_enabled("demo", "fail", False, user_id="admin-1")
    await svc.enabled_tools()
    await svc.enabled_tools()
    assert calls == 1
    assert _names(await svc.enabled_tools()) == ["mcp_demo__add", "mcp_demo__greet"]


async def test_disabling_server_removes_its_tools_and_blocks_calls():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")

    await svc.set_enabled("demo", False, user_id="admin-1")
    assert _names(await svc.enabled_tools()) == []
    with pytest.raises(NotFound):
        await svc.call("mcp_demo__add", {"a": 1, "b": 2}, user_id="u-alice")

    await svc.set_enabled("demo", True, user_id="admin-1")
    assert _names(await svc.enabled_tools()) == ALL_TOOLS


async def test_single_tool_can_be_switched_off():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")

    await svc.set_tool_enabled("demo", "fail", False, user_id="admin-1")
    assert _names(await svc.enabled_tools()) == ["mcp_demo__add", "mcp_demo__greet"]
    with pytest.raises(NotFound):
        await svc.call("mcp_demo__fail", {}, user_id="u-alice")
    # 其余工具不受影响
    result = await svc.call("mcp_demo__add", {"a": 1, "b": 2}, user_id="u-alice")
    assert result["ok"] and "3" in result["text"]

    with pytest.raises(NotFound):
        await svc.set_tool_enabled("demo", "no_such_tool", False, user_id="admin-1")


async def test_refresh_keeps_admin_switches():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    await svc.set_tool_enabled("demo", "add", False, user_id="admin-1")

    detail = await svc.refresh_tools("demo", user_id="admin-1")
    states = {t["name"]: t["enabled"] for t in detail["tools"]}
    assert states == {"add": False, "fail": True, "greet": True}
    assert svc._repo.version() == 3, "刷新清单也要推进版本号"


async def test_refresh_failure_records_status_and_reason():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    patch_unreachable(svc._manager, detail="外部服务拒绝访问（HTTP 401），请检查认证配置")

    with pytest.raises(ConnectionFailed):
        await svc.refresh_tools("demo", user_id="admin-1")
    stored = svc._repo.get_server("demo")
    assert stored.status == STATUS_ERROR
    assert "HTTP 401" in stored.last_error


async def test_delete_removes_server_and_tools():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    await svc.delete("demo", user_id="admin-1")
    with pytest.raises(NotFound):
        await svc.get_server("demo")
    assert _names(await svc.enabled_tools()) == []
    with pytest.raises(NotFound):
        await svc.delete("demo", user_id="admin-1")


async def test_total_tool_cap_limits_export():
    svc = make_service()
    svc._max_total_tools = 2
    await svc.create(_payload(), user_id="admin-1")
    export = await svc.enabled_tools()
    assert len(export["tools"]) == 2
    with pytest.raises(NotFound):
        await svc.call("mcp_demo__greet", {}, user_id="u-alice")  # 第三个未导出


# ---------------------------------------------------------------------------
# 调用路由
# ---------------------------------------------------------------------------


async def test_call_routes_full_name_to_original_tool():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")

    result = await svc.call("mcp_demo__add", {"a": 40, "b": 2}, user_id="u-alice")
    assert result["ok"] is True and result["is_error"] is False and "42" in result["text"]

    failed = await svc.call("mcp_demo__fail", {}, user_id="u-alice")
    assert failed["ok"] is False and failed["is_error"] is True


async def test_call_rejects_unknown_and_malformed_names():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    with pytest.raises(NotFound):
        await svc.call("mcp_demo__no_such_tool", {}, user_id="u-alice")
    with pytest.raises(NotFound):
        await svc.call("mcp_other__add", {}, user_id="u-alice")
    with pytest.raises(InvalidConfig):
        await svc.call("web_search", {}, user_id="u-alice")  # 内置工具名不在这个命名空间


async def test_call_raises_when_transport_fails():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    patch_unreachable(svc._manager)
    with pytest.raises(TransportError):
        await svc.call("mcp_demo__add", {"a": 1, "b": 2}, user_id="u-alice")


async def test_long_or_odd_tool_names_are_still_routable():
    """MCP SDK 对超长、带点号或斜杠的工具名只告警不拒绝，现实中确实会遇到。"""
    server = MCPServer("odd")

    @server.tool(name="x" * 100)
    def long_named() -> str:
        """名字特别长"""
        return "long"

    @server.tool(name="do.it/now")
    def odd() -> str:
        """带特殊字符"""
        return "odd"

    svc = make_service()
    patch_inprocess(svc._manager, server)
    await svc.create(_payload(name="odd"), user_id="admin-1")

    names = _names(await svc.enabled_tools())
    assert names == sorted([full_tool_name("odd", "x" * 100), full_tool_name("odd", "do.it/now")])
    assert "mcp_odd__do_it_now" in names
    truncated = next(n for n in names if n != "mcp_odd__do_it_now")
    assert len(truncated) <= 64, "超长工具名必须被截到模型允许的长度"
    assert truncated.startswith("mcp_odd__xxx"), "截断后仍保留原名的开头，便于辨认"
    assert truncated != full_tool_name("odd", "y" * 100), "不同的原名截断后仍可区分"

    for name in names:
        result = await svc.call(name, {}, user_id="u-alice")
        assert result["ok"], name


async def test_call_records_audit_line():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    from loguru import logger

    records: list[str] = []
    sink = logger.add(records.append, format="{message}")
    try:
        await svc.call("mcp_demo__add", {"a": 1, "b": 2}, user_id="u-alice")
    finally:
        logger.remove(sink)
    assert any("mcp call" in r and "mcp_demo__add" in r and "user=u-alice" in r for r in records)


# ---------------------------------------------------------------------------
# 未配置密钥 / 密钥更换
# ---------------------------------------------------------------------------


async def test_without_secret_key_reads_work_but_writes_are_rejected():
    svc = make_service(secrets=None)
    assert await svc.list_servers() == []
    with pytest.raises(NotConfigured, match="MCP_SECRET_KEY"):
        await svc.create(_payload(), user_id="admin-1")


async def test_changed_key_is_reported_not_silently_ignored():
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")
    svc._secrets = SecretBox(generate_key())

    with pytest.raises(NotConfigured, match="MCP_SECRET_KEY"):
        await svc.get_server("demo")
    # 列表仍可打开，只是看不到地址
    listing = await svc.list_servers()
    assert [s["name"] for s in listing] == ["demo"] and listing[0]["url"] == ""


async def test_full_tool_name_matches_export():
    assert full_tool_name("demo", "add") == "mcp_demo__add"
    assert MAX_TOTAL_TOOLS >= len(ALL_TOOLS)


async def test_mcp_error_hierarchy():
    for exc in (NotFound("x"), DuplicateName("x"), InvalidConfig("x"), ConnectionFailed("x"), NotConfigured("x")):
        assert isinstance(exc, McpError)


async def test_update_with_blank_url_keeps_the_saved_address():
    """接口返回的 URL 是脱敏的；编辑时不清空已保存的真实地址"""
    svc = make_service()
    await svc.create(_payload(), user_id="admin-1")

    await svc.update("demo", _payload(url="", display_name="改名"), user_id="admin-1")

    stored = await svc._db(svc._repo.get_server, "demo")
    assert svc._secrets.decrypt(stored.secrets_enc)["url"] == SAMPLE_PAYLOAD["url"]  # type: ignore[union-attr]
    assert stored.display_name == "改名"

    with pytest.raises(InvalidConfig, match="URL"):
        await svc.create(_payload(name="fresh", url=""), user_id="admin-1")

