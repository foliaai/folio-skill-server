#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""McpRepository 对真实 MySQL 的集成测试（原生 SQL 的唯一验证点）。

默认跳过：设置 MCP_TEST_MYSQL_URL 后才运行，例如
    MCP_TEST_MYSQL_URL='mysql+pymysql://root:test@127.0.0.1:3306/mcp_test?charset=utf8mb4' uv run pytest tests/test_mcp_repo_mysql.py
只对一张一次性的空库运行——测试会创建并清空 mcp_* 表。

数据库账号刻意用**受限账号**：权限与线上 / 开发的一致（SELECT / INSERT / UPDATE / DELETE /
CREATE / DROP / INDEX / ALTER，没有 REFERENCES）。带外键的建表语句只有在这样的账号下
才会暴露失败——用 root 测试会把它掩盖掉。
"""

from __future__ import annotations

import os
from datetime import datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from mcp_repo import (
    MCP_SERVER_TABLE_DDL,
    MCP_TOOL_TABLE_DDL,
    MCP_VERSION_TABLE_DDL,
    STATUS_ERROR,
    STATUS_OK,
    McpRepository,
    McpServerRecord,
    McpToolRecord,
)

# 与线上 / 开发数据库账号一致的权限集合（没有 REFERENCES）
LIMITED_GRANTS = "SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, INDEX, ALTER"
LIMITED_USER = "mcp_limited"
LIMITED_PASSWORD = "limited-pw"

pytestmark = pytest.mark.skipif(
    not os.getenv("MCP_TEST_MYSQL_URL"),
    reason="需要一次性 MySQL：设置 MCP_TEST_MYSQL_URL 后运行",
)


@pytest.fixture(scope="module")
def repo():
    """不在这里建表：第一个用例要在"全新的库、表还不存在"的状态下验证 ensure_tables。

    用 root 建一个受限账号，再通过受限账号访问——复现真实部署的权限条件。
    没有建账号的权限时退回原连接，并打印提示。
    """
    root_url = os.environ["MCP_TEST_MYSQL_URL"]
    root_engine = create_engine(root_url)
    limited_url = make_url(root_url)
    try:
        with root_engine.begin() as conn:
            db_name = root_engine.url.database
            conn.execute(text(f"DROP USER IF EXISTS '{LIMITED_USER}'@'%'"))
            conn.execute(text(f"CREATE USER '{LIMITED_USER}'@'%' IDENTIFIED BY '{LIMITED_PASSWORD}'"))
            conn.execute(text(f"GRANT {LIMITED_GRANTS} ON `{db_name}`.* TO '{LIMITED_USER}'@'%'"))
        limited_url = limited_url.set(username=LIMITED_USER, password=LIMITED_PASSWORD)
        print(f"\n  [setup] 使用受限账号 {LIMITED_USER}（权限: {LIMITED_GRANTS}）")
    except Exception as e:  # noqa: BLE001
        print(f"\n  [setup] 无法创建受限账号，退回原连接（外键问题可能被掩盖）: {e}")
    finally:
        root_engine.dispose()

    # 不能用 str(url)：SQLAlchemy 会把密码打码成 ***
    engine = create_engine(limited_url.render_as_string(hide_password=False), pool_pre_ping=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    repository = McpRepository(session_factory=factory)
    repository._engine = engine  # type: ignore[attr-defined]
    yield repository
    engine.dispose()


@pytest.fixture(autouse=True)
def _clean_tables(repo):
    """每个用例从空表开始，用例之间互不影响。表尚未建成时（首个用例之前）跳过清理。"""
    def clean() -> None:
        with repo._engine.begin() as conn:  # type: ignore[attr-defined]
            existing = {
                row[0]
                for row in conn.execute(text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = DATABASE() AND table_name IN ('mcp_tool', 'mcp_server', 'mcp_version')"
                ))
            }
            for table in ("mcp_tool", "mcp_server"):
                if table in existing:
                    conn.execute(text(f"DELETE FROM {table}"))
            if "mcp_version" in existing:
                conn.execute(text("UPDATE mcp_version SET version = 0 WHERE id = 1"))

    clean()
    yield
    clean()


def _server(name: str, **overrides) -> McpServerRecord:
    base = dict(
        name=name,
        display_name="演示服务",
        description="带中文的描述",
        transport="streamable_http",
        secrets_enc="cipher-text-中文",
        timeout_ms=30000,
        status=STATUS_OK,
        created_by="admin-1",
        last_checked_at=datetime(2026, 11, 26, 12, 0, 0),
    )
    base.update(overrides)
    return McpServerRecord(**base)


def _tool(server_id: int, name: str, *, enabled: bool = True, title: str = "") -> McpToolRecord:
    return McpToolRecord(
        server_id=server_id,
        name=name,
        title=title,
        description=f"{name} 的说明",
        input_schema={"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
        annotations={"readOnlyHint": True, "title": "只读"},
        enabled=enabled,
    )


def test_ensure_tables_is_idempotent(repo):
    repo.ensure_tables()
    repo.ensure_tables()


def test_ddl_needs_no_references_privilege():
    """线上 / 开发的数据库账号没有 REFERENCES 权限：建表语句里不能出现外键"""
    for ddl in (MCP_SERVER_TABLE_DDL, MCP_TOOL_TABLE_DDL, MCP_VERSION_TABLE_DDL):
        upper = ddl.upper()
        assert "FOREIGN KEY" not in upper and "REFERENCES" not in upper


def test_ensure_tables_completes_a_partially_created_set(repo):
    """上次建表中途失败（只建成了 mcp_server）后，再次启动应自动补齐其余表"""
    def existing() -> set:
        with repo._engine.connect() as conn:  # type: ignore[attr-defined]
            return {
                row[0]
                for row in conn.execute(text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = DATABASE() AND table_name LIKE 'mcp\\_%'"
                ))
            }

    repo.ensure_tables()
    with repo._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(text("DROP TABLE mcp_tool"))
        conn.execute(text("DROP TABLE mcp_version"))
    assert existing() == {"mcp_server"}

    repo.ensure_tables()
    assert existing() == {"mcp_server", "mcp_tool", "mcp_version"}
    with repo._engine.connect() as conn:  # type: ignore[attr-defined]
        assert conn.execute(text("SELECT version FROM mcp_version WHERE id = 1")).scalar() == 0


def test_full_server_lifecycle(repo):
    server_id = repo.create_server(_server("alpha"))
    assert server_id > 0

    stored = repo.get_server("alpha")
    assert stored is not None
    assert stored.id == server_id
    assert stored.display_name == "演示服务" and stored.description == "带中文的描述"
    assert stored.secrets_enc == "cipher-text-中文"
    assert stored.enabled is True and stored.status == STATUS_OK
    assert stored.created_by == "admin-1"
    assert stored.last_checked_at == datetime(2026, 11, 26, 12, 0, 0)
    assert stored.created_at is not None and stored.updated_at is not None

    repo.update_server(
        _server(
            "alpha",
            display_name="新名字",
            transport="stdio",
            command="npx",
            args=["-y", "some-mcp-server", "--中文参数"],
            enabled=False,
            timeout_ms=5000,
        )
    )
    updated = repo.get_server("alpha")
    assert updated.display_name == "新名字"
    assert updated.args == ["-y", "some-mcp-server", "--中文参数"]
    assert updated.command == "npx" and updated.enabled is False and updated.timeout_ms == 5000
    assert updated.created_by == "admin-1", "更新不改变创建人"

    repo.set_server_enabled("alpha", True)
    assert repo.get_server("alpha").enabled is True

    repo.set_server_status("alpha", STATUS_ERROR, "外部服务拒绝访问（HTTP 401）")
    broken = repo.get_server("alpha")
    assert broken.status == STATUS_ERROR
    assert "401" in broken.last_error
    assert broken.last_checked_at is not None

    with pytest.raises(LookupError):
        repo.update_server(_server("ghost"))
    with pytest.raises(LookupError):
        repo.set_server_enabled("ghost", True)
    with pytest.raises(LookupError):
        repo.delete_server("ghost")

    repo.delete_server("alpha")
    assert repo.get_server("alpha") is None


def test_tools_snapshot_replace_preserves_switches_and_cascades(repo):
    server_id = repo.create_server(_server("beta", enabled=True))
    repo.replace_tools(server_id, [_tool(server_id, "zeta"), _tool(server_id, "alpha"), _tool(server_id, "mid")])

    names = [t.name for t in repo.list_tools(server_id)]
    assert names == ["alpha", "mid", "zeta"], "按 启用状态倒序、名称正序"

    fetched = repo.list_tools(server_id)[0]
    assert fetched.input_schema["required"] == ["q"], "JSON 列读回应为对象"
    assert fetched.annotations == {"readOnlyHint": True, "title": "只读"}
    assert fetched.description == "alpha 的说明"

    repo.set_tool_enabled(server_id, "alpha", False)
    assert [t.name for t in repo.list_tools(server_id)] == ["mid", "zeta", "alpha"], "启用的在前（按名称），已停用的在后"
    with pytest.raises(LookupError):
        repo.set_tool_enabled(server_id, "nope", False)

    # 刷新：仍存在的保留开关，消失的移除，新出现的默认启用
    repo.replace_tools(server_id, [_tool(server_id, "alpha"), _tool(server_id, "zeta", enabled=True), _tool(server_id, "new")])
    states = {t.name: t.enabled for t in repo.list_tools(server_id)}
    assert states == {"alpha": False, "zeta": True, "new": True}

    stats = repo.tool_stats()[server_id]
    assert (stats.tool_count, stats.enabled_tool_count) == (3, 2)

    # 关闭单个工具 → 不出现在对话侧的清单里
    repo.set_tool_enabled(server_id, "zeta", False)
    assert [tool.name for _, tool in repo.list_enabled_tools()] == ["new"]

    # 关闭整个服务 → 一个都不出现
    repo.set_server_enabled("beta", False)
    assert repo.list_enabled_tools() == []

    # 删除服务 → 工具清单级联删除
    repo.set_server_enabled("beta", True)
    repo.delete_server("beta")
    assert repo.list_tools(server_id) == []
    assert repo.tool_stats().get(server_id) is None


def test_list_enabled_tools_is_ordered_by_server_then_tool(repo):
    first = repo.create_server(_server("srv-a"))
    second = repo.create_server(_server("srv-b"))
    repo.replace_tools(first, [_tool(first, "z"), _tool(first, "a")])
    repo.replace_tools(second, [_tool(second, "m")])

    pairs = [(server, tool.name) for server, tool in repo.list_enabled_tools()]
    assert pairs == [("srv-a", "a"), ("srv-a", "z"), ("srv-b", "m")]


def test_enabled_server_timeouts_covers_only_enabled_servers(repo):
    first = repo.create_server(_server("slow", timeout_ms=120000))
    repo.create_server(_server("quick", timeout_ms=5000))
    repo.create_server(_server("off", enabled=False, timeout_ms=999999))
    repo.replace_tools(first, [_tool(first, "a")])

    assert repo.enabled_server_timeouts() == {
        "slow": ("streamable_http", 120000),
        "quick": ("streamable_http", 5000),
    }
    repo.set_server_enabled("off", True)
    assert repo.enabled_server_timeouts()["off"] == ("streamable_http", 999999)


def test_version_counter(repo):
    before = repo.version()
    assert repo.bump_version() == before + 1
    assert repo.version() == before + 1


def test_long_error_message_is_truncated_to_column_size(repo):
    repo.create_server(_server("gamma"))
    repo.set_server_status("gamma", STATUS_ERROR, "错" * 5000)
    stored = repo.get_server("gamma")
    assert len(stored.last_error) <= 1024
    repo.delete_server("gamma")
