#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""MCP 命名、脱敏、schema 规整、凭证加密的单元测试。"""

from __future__ import annotations

import pytest

from mcp_secrets import SECRET_KEY_ENV, SecretBox, SecretError, generate_key, secret_key_from_env
from mcp_service import (
    MAX_TOOL_NAME_LENGTH,
    InvalidConfig,
    coerce_schema,
    full_tool_name,
    mask_url,
    parse_full_tool_name,
    tool_part,
)


# ---------------------------------------------------------------------------
# 工具命名：固定前缀 + 长度约束 + 唯一性
# ---------------------------------------------------------------------------


def test_full_tool_name_has_fixed_prefix():
    assert full_tool_name("demo", "add") == "mcp_demo__add"
    # 外部工具名与内置工具同名也不会冲突——内置工具没有 mcp_ 前缀
    assert full_tool_name("tools", "web_search") != "web_search"


def test_unsafe_characters_are_sanitized():
    assert full_tool_name("demo", "do.it/now") == "mcp_demo__do_it_now"
    # 每个非安全字符（含空格）各替换成一个下划线
    assert full_tool_name("demo", "查询 天气") == "mcp_demo__" + "_" * 5


def test_long_names_fit_limit_and_stay_unique():
    server = "s" * 40
    a = full_tool_name(server, "x" * 200)
    b = full_tool_name(server, "y" * 200)
    assert len(a) <= MAX_TOOL_NAME_LENGTH and len(b) <= MAX_TOOL_NAME_LENGTH
    assert a.startswith(f"mcp_{server}__") and a != b


def test_names_that_sanitize_identically_stay_distinct():
    """清洗后撞名的两个工具名，靠原始名的哈希保持可区分"""
    first = full_tool_name("demo", "a.b" * 60)
    second = full_tool_name("demo", "a_b" * 60)
    assert tool_part("demo", "a.b" * 60)[:12] == tool_part("demo", "a_b" * 60)[:12]
    assert first != second


def test_worst_case_fits_exactly():
    longest = full_tool_name("s" * 40, "t" * 100)
    assert len(longest) <= MAX_TOOL_NAME_LENGTH
    assert longest.isascii() and all(c.isalnum() or c in "_-" for c in longest)


def test_parse_roundtrip_and_rejections():
    assert parse_full_tool_name("mcp_demo__add") == ("demo", "add")
    # 工具段允许下划线，所以带 "__" 的工具段也是合法的全名。服务名段是贪婪匹配，
    # 这种名字会被解析成 ("a__b", "c")——歧义无害：调用路由靠全名精确查找，不依赖这次拆分
    assert parse_full_tool_name("mcp_a__b__c") == ("a__b", "c")

    for bad in ("demo__add", "mcp_Demo__add", "mcp_demo_", "mcp_demo__", "mcp_demo__do.it", "", "web_search"):
        with pytest.raises(InvalidConfig):
            parse_full_tool_name(bad)


# ---------------------------------------------------------------------------
# URL 脱敏
# ---------------------------------------------------------------------------


def test_mask_url_hides_credentials():
    assert mask_url("https://h.example/p/mcp?key=abc&x=1") == "https://h.example/p/mcp?key=***&x=***"
    assert mask_url("https://user:pw@h.example/mcp") == "https://***@h.example/mcp"
    assert mask_url("https://h.example/mcp") == "https://h.example/mcp"
    assert mask_url("http://h.example:8000/mcp?token=") == "http://h.example:8000/mcp?token=***"


def test_mask_url_edge_cases():
    assert mask_url("") == ""
    assert mask_url("http://[::1]:8000/mcp?a=1") == "http://[::1]:8000/mcp?a=***"


# ---------------------------------------------------------------------------
# schema 规整
# ---------------------------------------------------------------------------


def test_coerce_schema_repairs_and_bails_out():
    assert coerce_schema(None) == {"type": "object", "properties": {}}
    assert coerce_schema({}) == {"type": "object", "properties": {}}
    assert coerce_schema("not a dict") == {"type": "object", "properties": {}}
    assert coerce_schema({"type": "string"})["type"] == "object"
    good = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    assert coerce_schema(good) == good


def test_oversized_schema_falls_back_to_permissive():
    huge = {"type": "object", "properties": {f"k{i}": {"type": "string", "description": "x" * 500} for i in range(300)}}
    assert coerce_schema(huge) == {"type": "object", "properties": {}}


# ---------------------------------------------------------------------------
# 凭证加密
# ---------------------------------------------------------------------------


def test_secret_box_roundtrip():
    box = SecretBox(generate_key())
    plain = {"url": "https://x.example/mcp", "headers": {"Authorization": "Bearer s3cr3t-value"}}
    token = box.encrypt(plain)
    assert "s3cr3t" not in token and "x.example" not in token
    assert box.decrypt(token) == plain
    assert box.decrypt("") == {}
    assert box.decrypt(None) == {}


def test_wrong_key_cannot_decrypt():
    token = SecretBox(generate_key()).encrypt({"headers": {"X-API-Key": "k"}})
    with pytest.raises(SecretError, match="MCP_SECRET_KEY"):
        SecretBox(generate_key()).decrypt(token)


def test_malformed_key_and_ciphertext_are_rejected():
    with pytest.raises(SecretError):
        SecretBox("not-a-fernet-key")
    with pytest.raises(SecretError):
        SecretBox(generate_key()).decrypt("garbage")


def test_encrypt_accepts_only_objects():
    box = SecretBox(generate_key())
    with pytest.raises(SecretError):
        box.encrypt(["not", "a", "dict"])  # type: ignore[arg-type]


def test_from_env(monkeypatch):
    monkeypatch.delenv(SECRET_KEY_ENV, raising=False)
    assert secret_key_from_env() == ""
    assert SecretBox.from_env() is None

    key = generate_key()
    monkeypatch.setenv(SECRET_KEY_ENV, f"  {key}  ")
    assert SecretBox.from_env() is not None
