#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""MCP 接口层测试：鉴权与权限、服务令牌、错误映射、响应不泄露凭证。

走真实的 RS256 验签（静态 JWKS）；McpService 用内存仓储 + 进程内演示服务。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import main as main_module
import knowledge_connector
from api.dependencies.service_token import ENV_KEY as SERVICE_TOKEN_ENV
from api.routers.knowledge import connector, router as knowledge_router
from api.routers.mcp import router as mcp_router
from auth_helpers import ADMIN, BOOTSTRAP, USER, install_test_verifier
from mcp_fakes import SAMPLE_PAYLOAD, make_service, patch_unreachable

SERVICE_TOKEN = "unit-test-service-token-0123456789"
INTERNAL = {"X-Folio-Service-Token": SERVICE_TOKEN, "X-Folio-User-Id": "u-alice"}
ALL_TOOLS = ["mcp_demo__add", "mcp_demo__fail", "mcp_demo__greet"]


@pytest.fixture
def app(monkeypatch):
    install_test_verifier()
    monkeypatch.setattr(main_module, "_mcp_service", make_service())
    monkeypatch.setenv(SERVICE_TOKEN_ENV, SERVICE_TOKEN)
    application = FastAPI()
    application.include_router(mcp_router)
    return application


@pytest.fixture
def client(app):
    return TestClient(app)


@pytest.fixture
def with_server(client):
    """预先建好一个 MCP 服务"""
    resp = client.post("/mcp-servers", json=SAMPLE_PAYLOAD, headers=ADMIN)
    assert resp.status_code == 201, resp.text
    return client


def _assert_no_secrets(resp) -> None:
    assert "TOPSECRET" not in resp.text, "接口响应泄露了凭证"


# ---------------------------------------------------------------------------
# 管理面：登录与管理员
# ---------------------------------------------------------------------------


def test_list_requires_login_and_reports_can_manage(client):
    assert client.get("/mcp-servers").status_code == 401

    resp = client.get("/mcp-servers", headers=USER)
    assert resp.status_code == 200 and resp.json()["data"] == {"servers": [], "can_manage": False}

    assert client.get("/mcp-servers", headers=ADMIN).json()["data"]["can_manage"] is True
    assert client.get("/mcp-servers", headers=BOOTSTRAP).json()["data"]["can_manage"] is True


_MANAGEMENT_WRITES = [
    ("post", "/mcp-servers", SAMPLE_PAYLOAD),
    ("post", "/mcp-servers/test", SAMPLE_PAYLOAD),
    ("put", "/mcp-servers/demo", SAMPLE_PAYLOAD),
    ("delete", "/mcp-servers/demo", None),
    ("patch", "/mcp-servers/demo/enabled", {"enabled": False}),
    ("post", "/mcp-servers/demo/refresh", None),
    ("patch", "/mcp-servers/demo/tools/add/enabled", {"enabled": False}),
]


@pytest.mark.asyncio
async def test_knowledge_docker_endpoint(monkeypatch):
    @asynccontextmanager
    async def transport(url, *, http_client):
        assert not http_client.follow_redirects and not http_client.trust_env
        assert http_client.headers["X-Folio-Workload"] == "fixture"
        assert http_client.headers["X-Folio-Knowledge-Grant"] == "turn"
        yield url

    monkeypatch.setattr(knowledge_connector, "streamable_http_client", transport)
    monkeypatch.setattr(knowledge_connector, "Client", lambda stream, **kwargs: stream)
    monkeypatch.setenv("KNOWLEDGE_SKILL_AKS_TOKEN", "fixture")
    for host in ("aks-api", "aks-api-jp"):
        url = f"http://{host}:8000/internal/knowledge/mcp"
        monkeypatch.setenv("KNOWLEDGE_MCP_URL", url)
        async with knowledge_connector._connect("turn") as target:
            assert target == url
    for addr in ("aks-api:8001", "aks-api.invalid:8000", "host.docker.internal:8000",
                 "skill-service:8001", "user@aks-api:8000", "aks-api:8000/other"):
        monkeypatch.setenv("KNOWLEDGE_MCP_URL", f"http://{addr}/internal/knowledge/mcp")
        with pytest.raises(ValueError):
            async with knowledge_connector._connect():
                pytest.fail("unexpected endpoint")


def test_knowledge_direct_requires_agent_token(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_AGENT_SKILL_TOKEN", "caller")
    monkeypatch.setenv("KNOWLEDGE_MCP_URL", "http://aks-api:8000/internal/knowledge/mcp")
    monkeypatch.setattr(connector, "status", "ok")

    async def discover():
        return {"tools": []}

    monkeypatch.setattr(connector, "discover", discover)
    app = FastAPI()
    app.include_router(knowledge_router)
    client = TestClient(app)
    path = "/internal/knowledge/v1/tools"
    caller = {"X-Folio-Workload": "caller"}
    assert client.get(path).status_code == 403
    assert client.get(path, headers={"X-Folio-Workload": "wrong"}).status_code == 403
    assert client.get(path, headers=caller).status_code == 200
    monkeypatch.delenv("KNOWLEDGE_AGENT_SKILL_TOKEN")
    assert client.get(path, headers=caller).status_code == 403


def test_builtin_management(client, monkeypatch):
    """AC-SKL-001: explicit read-only view, no changes to the external export."""
    monkeypatch.setenv("KNOWLEDGE_MCP_URL", "http://localhost:8000/internal/knowledge/mcp")
    assert not client.get("/mcp-servers", headers=ADMIN).json()["data"]["servers"]
    servers = client.get("/mcp-servers?include_builtin=true", headers=USER).json()["data"]["servers"]
    assert len(servers) == 1 and servers[0]["builtin"] and servers[0]["read_only"]
    assert not servers[0]["url"]
    detail = client.get("/mcp-servers/folio_knowledge?include_builtin=true", headers=ADMIN)
    assert detail.json()["data"]["server"]["read_only"]
    assert client.get("/mcp-servers/folio_knowledge", headers=ADMIN).status_code == 404
    for method, path, body in _MANAGEMENT_WRITES:
        if body is not None and "name" in body:
            body = {**body, "name": "folio_knowledge"}
        resp = client.request(method, path.replace("demo", "folio_knowledge"), headers=ADMIN, json=body)
        assert resp.status_code == (409 if "demo" not in path else 403)


def test_builtin_conflict_does_not_shadow_external_details(client, monkeypatch):
    """AC-E2E-005: old records still win while the background preflight is pending."""
    monkeypatch.setenv("KNOWLEDGE_MCP_URL", "http://localhost:8000/internal/knowledge/mcp")
    existing = dict(name="folio_knowledge", display_name="External", description="", transport="stdio")

    async def servers():
        return [existing]

    async def detail(name):
        return dict(server=existing, tools=[])

    monkeypatch.setattr(main_module._mcp_service, "list_servers", servers)
    monkeypatch.setattr(main_module._mcp_service, "get_server", detail)
    result = client.get("/mcp-servers/folio_knowledge?include_builtin=true", headers=USER)
    assert result.json()["data"]["server"]["display_name"] == "External"


@pytest.mark.parametrize("method,path,body", _MANAGEMENT_WRITES)
def test_management_writes_need_a_logged_in_user(client, method, path, body):
    resp = getattr(client, method)(path, json=body) if body is not None else getattr(client, method)(path)
    assert resp.status_code == 401, f"{method.upper()} {path} 未鉴权却返回 {resp.status_code}"


@pytest.mark.parametrize("method,path,body", _MANAGEMENT_WRITES)
def test_management_writes_are_admin_only(with_server, method, path, body):
    resp = (
        getattr(with_server, method)(path, json=body, headers=USER)
        if body is not None
        else getattr(with_server, method)(path, headers=USER)
    )
    assert resp.status_code == 403, f"普通用户执行 {method.upper()} {path} 却返回 {resp.status_code}"


def test_admin_can_create_and_response_hides_secrets(client):
    resp = client.post("/mcp-servers", json=SAMPLE_PAYLOAD, headers=ADMIN)
    assert resp.status_code == 201, resp.text
    _assert_no_secrets(resp)
    data = resp.json()["data"]
    assert data["server"]["name"] == "demo"
    assert data["server"]["url"] == "https://mcp.example.com/mcp?key=***"
    assert [h["name"] for h in data["server"]["headers"]] == ["Authorization", "X-API-Key"]
    assert [t["name"] for t in data["tools"]] == ["add", "fail", "greet"]


def test_detail_is_readable_by_any_logged_in_user(with_server):
    resp = with_server.get("/mcp-servers/demo", headers=USER)
    assert resp.status_code == 200
    _assert_no_secrets(resp)
    assert resp.json()["data"]["server"]["enabled"] is True


def test_unknown_server_is_404(with_server):
    assert with_server.get("/mcp-servers/nope", headers=ADMIN).status_code == 404
    assert with_server.delete("/mcp-servers/nope", headers=ADMIN).status_code == 404


def test_duplicate_is_409(with_server):
    resp = with_server.post("/mcp-servers", json=SAMPLE_PAYLOAD, headers=ADMIN)
    assert resp.status_code == 409 and "已存在" in resp.json()["detail"]


@pytest.mark.parametrize(
    "override,fragment",
    [
        ({"name": "Bad Name"}, "标识"),
        ({"url": "ftp://x.example/mcp"}, "URL"),
        ({"transport": "stdio", "command": "", "url": ""}, "启动命令"),
        ({"transport": "stdio", "command": "FOO=bar npx", "url": ""}, "可执行文件名"),
    ],
)
def test_invalid_config_is_422_with_a_readable_reason(client, override, fragment):
    payload = {**SAMPLE_PAYLOAD, **override}
    resp = client.post("/mcp-servers", json=payload, headers=ADMIN)
    assert resp.status_code == 422, resp.text
    assert fragment in resp.json()["detail"]


def test_out_of_range_timeout_is_rejected_by_the_request_model(client):
    """超时范围在请求模型层就被拦下（1000~300000 毫秒），到不了服务层"""
    resp = client.post("/mcp-servers", json={**SAMPLE_PAYLOAD, "timeout_ms": 10}, headers=ADMIN)
    assert resp.status_code == 422
    assert any(item["loc"][-1] == "timeout_ms" for item in resp.json()["detail"])
    assert client.get("/mcp-servers", headers=ADMIN).json()["data"]["servers"] == []


def test_unreachable_config_is_422_and_nothing_is_saved(monkeypatch):
    monkeypatch.setattr(main_module, "_mcp_service", make_service(reachable=False))
    application = FastAPI()
    application.include_router(mcp_router)
    client = TestClient(application)

    resp = client.post("/mcp-servers", json=SAMPLE_PAYLOAD, headers=ADMIN)
    assert resp.status_code == 422
    assert "测试模拟" in resp.json()["detail"]
    assert client.get("/mcp-servers", headers=ADMIN).json()["data"]["servers"] == []


def test_test_endpoint_lists_tools_without_saving(client):
    resp = client.post("/mcp-servers/test", json=SAMPLE_PAYLOAD, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    _assert_no_secrets(resp)
    assert [t["name"] for t in resp.json()["data"]["tools"]] == ["add", "fail", "greet"]
    assert client.get("/mcp-servers", headers=ADMIN).json()["data"]["servers"] == []


# ---------------------------------------------------------------------------
# 管理面：启停、刷新、逐工具启停
# ---------------------------------------------------------------------------


def test_disable_and_re_enable_a_server(with_server):
    resp = with_server.patch("/mcp-servers/demo/enabled", json={"enabled": False}, headers=ADMIN)
    assert resp.status_code == 200 and resp.json()["data"]["server"]["enabled"] is False
    assert with_server.get("/internal/mcp/tools", headers=INTERNAL).json()["data"]["tools"] == []

    resp = with_server.patch("/mcp-servers/demo/enabled", json={"enabled": True}, headers=ADMIN)
    assert resp.json()["data"]["server"]["enabled"] is True
    assert sorted(t["name"] for t in with_server.get("/internal/mcp/tools", headers=INTERNAL).json()["data"]["tools"]) == ALL_TOOLS


def test_single_tool_toggle_is_reflected_in_export(with_server):
    resp = with_server.patch("/mcp-servers/demo/tools/fail/enabled", json={"enabled": False}, headers=ADMIN)
    assert resp.status_code == 200

    detail = with_server.get("/mcp-servers/demo", headers=USER).json()["data"]
    assert {t["name"]: t["enabled"] for t in detail["tools"]} == {"add": True, "fail": False, "greet": True}
    exported = sorted(t["name"] for t in with_server.get("/internal/mcp/tools", headers=INTERNAL).json()["data"]["tools"])
    assert exported == ["mcp_demo__add", "mcp_demo__greet"]

    assert with_server.patch("/mcp-servers/demo/tools/nope/enabled", json={"enabled": False}, headers=ADMIN).status_code == 404


def test_refresh_keeps_tool_switches(with_server):
    with_server.patch("/mcp-servers/demo/tools/add/enabled", json={"enabled": False}, headers=ADMIN)
    resp = with_server.post("/mcp-servers/demo/refresh", headers=ADMIN)
    assert resp.status_code == 200
    assert {t["name"]: t["enabled"] for t in resp.json()["data"]["tools"]}["add"] is False


def test_delete_removes_server(with_server):
    assert with_server.delete("/mcp-servers/demo", headers=ADMIN).status_code == 200
    assert with_server.get("/mcp-servers", headers=ADMIN).json()["data"]["servers"] == []


# ---------------------------------------------------------------------------
# 内部接口：服务令牌
# ---------------------------------------------------------------------------


def test_internal_endpoints_need_the_service_token_configured(client, monkeypatch):
    monkeypatch.delenv(SERVICE_TOKEN_ENV, raising=False)
    assert client.get("/internal/mcp/tools").status_code == 503
    assert client.post("/internal/mcp/call", json={"tool": "mcp_demo__add"}).status_code == 503


def test_internal_endpoints_reject_missing_or_wrong_token(client):
    assert client.get("/internal/mcp/tools").status_code == 401
    assert client.get("/internal/mcp/tools", headers={"X-Folio-Service-Token": "wrong"}).status_code == 401
    assert client.post("/internal/mcp/call", json={"tool": "x"}, headers={"X-Folio-Service-Token": SERVICE_TOKEN[:10]}).status_code == 401
    # 用户 JWT 不能当服务令牌用
    assert client.get("/internal/mcp/tools", headers=ADMIN).status_code == 401


def test_internal_tools_returns_enabled_tools_with_version(with_server):
    resp = with_server.get("/internal/mcp/tools", headers=INTERNAL)
    assert resp.status_code == 200
    _assert_no_secrets(resp)
    data = resp.json()["data"]
    assert sorted(t["name"] for t in data["tools"]) == ALL_TOOLS
    assert data["version"] == 1
    assert data["max_wait_seconds"] == 42.0
    add = next(t for t in data["tools"] if t["name"] == "mcp_demo__add")
    assert add["server"] == "demo" and "两数相加" in add["description"]


def test_internal_call_proxies_the_tool(with_server):
    resp = with_server.post("/internal/mcp/call", json={"tool": "mcp_demo__add", "arguments": {"a": 40, "b": 2}}, headers=INTERNAL)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["ok"] is True and data["is_error"] is False and "42" in data["text"]

    failed = with_server.post("/internal/mcp/call", json={"tool": "mcp_demo__fail"}, headers=INTERNAL).json()["data"]
    assert failed["ok"] is False and failed["is_error"] is True


def test_internal_call_unknown_tool_is_404(with_server):
    for name in ("mcp_demo__nope", "web_search", "garbage"):
        resp = with_server.post("/internal/mcp/call", json={"tool": name}, headers=INTERNAL)
        assert resp.status_code == 404, name


def test_internal_call_transport_failure_is_502_with_reason(with_server, monkeypatch):
    patch_unreachable(main_module._mcp_service._manager)
    resp = with_server.post("/internal/mcp/call", json={"tool": "mcp_demo__add", "arguments": {"a": 1, "b": 2}}, headers=INTERNAL)
    assert resp.status_code == 502
    assert "测试模拟" in resp.json()["detail"]


def test_gateway_not_ready_is_503_not_a_crash(monkeypatch):
    monkeypatch.setattr(main_module, "_mcp_service", None)
    application = FastAPI()
    application.include_router(mcp_router)
    client = TestClient(application)

    resp = client.get("/mcp-servers", headers=ADMIN)
    assert resp.status_code == 503 and "未就绪" in resp.json()["detail"]
    assert client.post("/internal/mcp/call", json={"tool": "mcp_demo__add"}, headers=INTERNAL).status_code == 503
