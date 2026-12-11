#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""MCP 数据面（mcp_manager）测试：结果归一、失败原因与脱敏、代理策略、快速失败、进程内调用。"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import httpx2
import mcp_manager
import pytest
from mcp_manager import (
    DEFAULT_MAX_RESULT_CHARS,
    McpError,
    McpManager,
    ServerEndpoint,
    result_to_text,
    root_causes,
)

from mcp_fakes import build_demo_server, patch_inprocess, patch_unreachable

EP = ServerEndpoint(name="demo", transport="streamable_http", url="https://mcp.example.com/mcp?key=TOPSECRET-QUERY",
                    headers={"X-API-Key": "TOPSECRET-APIKEY"})


# ---------------------------------------------------------------------------
# 结果归一
# ---------------------------------------------------------------------------


def _result(blocks, *, is_error=False, structured=None):
    return SimpleNamespace(content=blocks, is_error=is_error, structured_content=structured)


def test_text_blocks_are_joined():
    result = _result([SimpleNamespace(type="text", text="第一段"), SimpleNamespace(type="text", text="第二段")])
    assert result_to_text(result) == ("第一段\n第二段", False)


def test_non_text_blocks_become_placeholders():
    big_image = "A" * 5000
    result = _result([
        SimpleNamespace(type="image", data=big_image, mime_type="image/png"),
        SimpleNamespace(type="audio", data=big_image, mime_type="audio/mpeg"),
        SimpleNamespace(type="resource", resource=SimpleNamespace(text="资源正文", uri="mem://a", mime_type="text/plain")),
        SimpleNamespace(type="resource", resource=SimpleNamespace(text=None, uri="mem://b", mime_type="application/pdf")),
        SimpleNamespace(type="resource_link", uri="https://x", name="链接"),
        SimpleNamespace(type="mystery", model_dump=lambda mode="json": {"kind": "mystery", "v": 1}),
    ])
    text, is_error = result_to_text(result)
    assert big_image not in text, "base64 原文不能进入模型上下文"
    assert "[图片 image/png，未展示]" in text
    assert "[音频 audio/mpeg，未播放]" in text
    assert "资源正文" in text
    assert "[二进制资源 mem://b application/pdf，未展开]" in text
    assert "[资源链接 https://x 链接]" in text
    assert '{"kind": "mystery", "v": 1}' in text
    assert is_error is False


def test_tool_error_is_flagged_and_prefixed():
    text, is_error = result_to_text(_result([SimpleNamespace(type="text", text="查不到数据")], is_error=True))
    assert is_error is True
    assert text.startswith("外部工具报告执行出错：\n查不到数据")


def test_structured_content_is_appended():
    text, _ = result_to_text(_result([], structured={"result": 42}))
    assert '"result": 42' in text


def test_empty_and_oversized_results():
    text, _ = result_to_text(_result([]))
    assert text == "(工具没有返回任何内容)"

    long_text = "字" * (DEFAULT_MAX_RESULT_CHARS + 500)
    text, _ = result_to_text(_result([SimpleNamespace(type="text", text=long_text)]))
    assert len(text) < len(long_text)
    assert "已截断" in text


# ---------------------------------------------------------------------------
# 失败原因：展开包装、抹掉密钥
# ---------------------------------------------------------------------------


def test_root_causes_unwraps_exception_groups():
    leaf = RuntimeError("真实原因")
    group = ExceptionGroup("unhandled errors in a TaskGroup", [ExceptionGroup("inner", [leaf])])
    assert root_causes(group) == [leaf]
    assert root_causes(leaf) == [leaf]


def test_safe_detail_masks_url_headers_and_query():
    exc = RuntimeError(
        f"failed to reach {EP.url} with X-API-Key: {EP.headers['X-API-Key']} "
        "and https://other.example/x?token=OTHER-SECRET-99"
    )
    detail = McpManager._safe_detail(exc, EP)
    assert "TOPSECRET" not in detail
    assert "OTHER-SECRET-99" not in detail
    assert len(detail) <= 300


def test_safe_detail_reports_http_status_from_nested_leaf():
    resp = httpx2.Response(status_code=401, request=httpx2.Request("GET", "https://mcp.example.com/mcp"))
    leaf = httpx2.HTTPStatusError("Unauthorized", request=resp.request, response=resp)
    detail = McpManager._safe_detail(ExceptionGroup("tg", [RuntimeError("wrapper")]), EP)
    assert "HTTP 401" in McpManager._safe_detail(ExceptionGroup("tg", [leaf]), EP)
    assert detail  # 无状态码时退回到第一个叶子的描述


def test_safe_detail_uses_class_name_when_message_is_empty():
    assert McpManager._safe_detail(RuntimeError(), EP) == "RuntimeError"


# ---------------------------------------------------------------------------
# 代理策略
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,trusted",
    [
        ("http://127.0.0.1:8000/mcp", False),
        ("http://localhost:8000/mcp", False),
        ("http://[::1]:8000/mcp", False),
        ("http://192.168.19.12:8000/mcp", False),
        ("http://10.0.0.5/mcp", False),
        ("http://172.16.0.9/mcp", False),
        ("http://169.254.1.1/mcp", False),
        ("http://folio-auth-api:8003/mcp", False),
        ("http://skill-service/mcp", False),
        ("https://mcp.example.com/mcp", True),
        ("https://mcp.github.com/mcp", True),
        ("", True),
    ],
)
def test_trust_env_policy(url, trusted):
    """内网、回环、容器名直连；公网域名才沿用环境代理配置"""
    assert McpManager.trust_env(url) is trusted


def test_make_http_client_sets_trust_env():
    ep = ServerEndpoint(name="x", transport="streamable_http", url="http://127.0.0.1:1/mcp", headers={"X-A": "1"})
    http = McpManager.make_http_client(ep.url, headers=ep.headers)
    try:
        assert http.trust_env is False
        assert http.headers["X-A"] == "1"
    finally:
        asyncio.run(http.aclose())


# ---------------------------------------------------------------------------
# 可达性探测：认证被拒时说清发了什么（只提请求头名称，不提值）
# ---------------------------------------------------------------------------


class _FakeProbeHttp:
    """替身 HTTP 客户端：GET 一律返回给定状态码，并记下实际发出的请求头"""

    def __init__(self, status):
        self.status = status
        self.sent_headers = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    @contextlib.asynccontextmanager
    async def stream(self, method, url, headers=None):
        self.sent_headers = headers
        yield SimpleNamespace(status_code=self.status)


def _patch_probe(monkeypatch, status):
    """只替换 mcp_manager 里引用的 HTTP 客户端，不动真正的 httpx2 模块"""
    fake = _FakeProbeHttp(status)
    real = mcp_manager.httpx2
    namespace = SimpleNamespace(**{name: getattr(real, name) for name in (
        "AsyncClient", "Timeout", "ConnectTimeout", "ConnectError", "TimeoutException", "HTTPError", "InvalidURL",
    )})
    namespace.AsyncClient = lambda **kwargs: fake
    monkeypatch.setattr(mcp_manager, "httpx2", namespace)
    return fake


async def test_probe_auth_rejection_names_sent_headers_without_values(monkeypatch):
    http = _patch_probe(monkeypatch, 401)
    ep = ServerEndpoint(name="x", transport="streamable_http", url="https://mcp.example.com/mcp",
                        headers={"Authorization": "Bearer SECRET-TOKEN-VALUE", "X-Other": "1"})
    reason = await McpManager()._probe(ep)
    assert "HTTP 401" in reason
    assert http.sent_headers == ep.headers, "探测要带上配置的请求头"
    assert "Authorization、X-Other" in reason
    assert "Bearer <令牌>" in reason
    assert "SECRET-TOKEN-VALUE" not in reason, "原因里不能出现请求头的值"


async def test_probe_auth_rejection_without_any_header(monkeypatch):
    _patch_probe(monkeypatch, 403)
    ep = ServerEndpoint(name="x", transport="streamable_http", url="https://mcp.example.com/mcp")
    reason = await McpManager()._probe(ep)
    assert "HTTP 403" in reason
    assert "没有请求头" in reason


async def test_probe_auth_rejection_abbreviates_many_headers(monkeypatch):
    _patch_probe(monkeypatch, 401)
    ep = ServerEndpoint(name="x", transport="streamable_http", url="https://mcp.example.com/mcp",
                        headers={f"X-H{i}": str(i) for i in range(6)})
    reason = await McpManager()._probe(ep)
    assert "X-H0、X-H1、X-H2、X-H3 等" in reason
    assert "X-H5" not in reason


# ---------------------------------------------------------------------------
# 进程内调用
# ---------------------------------------------------------------------------


@pytest.fixture
def manager():
    m = McpManager()
    patch_inprocess(m, build_demo_server())
    return m


async def test_list_tools_and_call_over_inprocess_connection(manager):
    tools = await manager.list_tools(EP)
    assert sorted(t.name for t in tools) == ["add", "fail", "greet"]
    add = next(t for t in tools if t.name == "add")
    assert sorted(add.input_schema["properties"]) == ["a", "b"]
    assert "两数相加" in add.description

    out = await manager.call_tool(EP, "add", {"a": 40, "b": 2})
    assert out.ok and not out.is_error and "42" in out.text


async def test_tool_failure_is_returned_not_raised(manager):
    out = await manager.call_tool(EP, "fail", {})
    assert out.ok is False and out.is_error is True
    assert "执行出错" in out.text


async def test_unknown_tool_is_reported(manager):
    out = await manager.call_tool(EP, "no_such_tool", {})
    assert out.is_error is True and "Unknown tool" in out.text


async def test_unsupported_transport_is_rejected():
    with pytest.raises(McpError, match="暂不支持"):
        await McpManager().list_tools(ServerEndpoint(name="x", transport="carrier-pigeon"))


# ---------------------------------------------------------------------------
# 快速失败
# ---------------------------------------------------------------------------


async def test_unreachable_fails_fast_with_reason():
    m = McpManager()
    patch_unreachable(m, detail="无法连接到 127.0.0.1（连接被拒绝）")
    with pytest.raises(McpError, match="连接被拒绝"):
        await m.call_tool(EP, "add", {"a": 1, "b": 2})

    # 第二次不再等超时，直接告知近期不可用
    with pytest.raises(McpError, match="近期不可用"):
        await m.call_tool(EP, "add", {"a": 1, "b": 2})

    m.forget_failure(EP.name)
    with pytest.raises(McpError, match="连接被拒绝"):
        await m.call_tool(EP, "add", {"a": 1, "b": 2})


async def test_list_tools_reports_probe_reason_and_marks_down():
    m = McpManager()
    patch_unreachable(m, detail="外部服务拒绝访问（HTTP 401），请检查认证配置")
    with pytest.raises(McpError, match="HTTP 401"):
        await m.list_tools(EP)
    with pytest.raises(McpError, match="近期不可用"):
        await m.call_tool(EP, "add", {})


async def test_success_clears_expired_failure_state(manager):
    import time

    # 故障标记有效期内直接快速失败，不会真正尝试
    manager._mark_down(EP, "旧故障")
    with pytest.raises(McpError, match="近期不可用"):
        await manager.call_tool(EP, "add", {"a": 1, "b": 1})

    # 标记过期后重新尝试；成功即清除故障状态
    manager._down[EP.name] = (time.monotonic() - 1, "旧故障")
    out = await manager.call_tool(EP, "add", {"a": 1, "b": 1})
    assert out.ok
    assert EP.name not in manager._down


async def test_aclose_is_safe():
    await McpManager().aclose()
