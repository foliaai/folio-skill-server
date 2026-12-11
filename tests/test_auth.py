#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""鉴权测试：技能写接口必须登录、读接口保持开放、管理员守卫、本地联调旁路。

用静态 JWKS 走真实的 RS256 验签路径（不发网络请求）；SkillService 用桩替代，
只验证"路由 + 鉴权依赖"这一层的装配。
"""

from __future__ import annotations

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from loguru import logger

import api.dependencies._env_file_flag as env_flag_module
import api.routers.skill as skill_router_module
from api.dependencies import auth as auth_dep
from api.dependencies.auth import install_dev_bypass, require_admin
from api.routers.skill import router as skill_router
from auth_helpers import ADMIN, BOOTSTRAP, USER, bearer, install_test_verifier, token


# ---------------------------------------------------------------------------
# 应用与桩
# ---------------------------------------------------------------------------


def _desc():
    from skill_core import SkillDescriptor

    return SkillDescriptor(
        name="demo",
        description="演示技能",
        category="custom",
        tags=(),
        version="1.0.0",
        requires_tools=(),
        fallback_for_tools=(),
        source="custom",
        enabled=True,
        deletable=True,
        path=None,
    )


class _StubService:
    """记录调用的 SkillService 桩"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def create(self, body):
        self.calls.append(("create", body))
        return _desc()

    def update(self, name, body):
        self.calls.append(("update", name))
        return _desc()

    def set_enabled(self, name, enabled):
        self.calls.append(("set_enabled", name, enabled))

    def delete(self, name):
        self.calls.append(("delete", name))

    def list(self, q=None, enabled_only=False):
        return []

    def descriptors_with_version(self, *, enabled_only=True):
        return {"descriptors": [], "version": 1}

    def get(self, name):
        return _desc(), "body", ()

    def cover_url(self, name):
        return None

    def cover_urls(self):
        return {}

    def save_cover(self, name, data, content_type):
        self.calls.append(("save_cover", name))
        return "/skills/demo/cover"

    def clear_cover(self, name):
        self.calls.append(("clear_cover", name))


def _build_app() -> tuple[FastAPI, _StubService]:
    """最小应用：技能路由 + 管理员探针路由；SkillService 用桩替代"""
    stub = _StubService()
    skill_router_module._get_service = lambda: stub

    app = FastAPI()
    app.include_router(skill_router)

    @app.get("/admin-probe")
    async def admin_probe(user=Depends(require_admin)):
        return {"user_id": user.user_id, "role": user.role}

    return app, stub


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    """清掉可能影响判定的环境变量，并让旁路开关默认关闭"""
    monkeypatch.delenv("FOLIO_AUTH_ADMIN_USER_IDS", raising=False)
    monkeypatch.delenv("FOLIO_AUTH_ADMIN_ROLES", raising=False)
    monkeypatch.setattr(env_flag_module, "env_file_flag", lambda key: "")
    monkeypatch.setenv("APP_ENV", "test")


@pytest.fixture
def client():
    install_test_verifier()
    app, _ = _build_app()
    return TestClient(app)


# ---------------------------------------------------------------------------
# 写接口：必须登录
# ---------------------------------------------------------------------------


_WRITE_REQUESTS = [
    ("post", "/skills"),
    ("put", "/skills/demo"),
    ("patch", "/skills/demo/enabled"),
    ("delete", "/skills/demo"),
    ("delete", "/skills/demo/cover"),
]


@pytest.mark.parametrize("method,path", _WRITE_REQUESTS)
def test_write_without_token_is_rejected(client, method, path):
    kwargs = {} if method == "delete" else {"json": {"body": "x", "enabled": True}}
    resp = getattr(client, method)(path, **kwargs)
    assert resp.status_code == 401, f"{method.upper()} {path} 未鉴权却返回 {resp.status_code}"


def test_cover_upload_without_token_is_rejected(client):
    resp = client.post("/skills/demo/cover", files={"file": ("a.png", b"x", "image/png")})
    assert resp.status_code == 401


def test_invalid_or_expired_token_is_rejected(client):
    bogus = bearer("not.a.jwt")
    assert client.post("/skills", json={"body": "x"}, headers=bogus).status_code == 401
    expired = bearer(token(sub="u-alice", expired=True))
    assert client.post("/skills", json={"body": "x"}, headers=expired).status_code == 401


def test_write_with_valid_token_passes_and_audits(client):
    records: list[str] = []
    sink = logger.add(records.append, format="{message}")
    try:
        resp = client.post("/skills", json={"body": "---\nname: demo\n---\nbody"}, headers=USER)
    finally:
        logger.remove(sink)

    assert resp.status_code == 201, resp.text
    assert resp.json()["data"]["name"] == "demo"
    assert any("skill create" in r and "user=u-alice" in r for r in records), "写操作必须留下操作人"


# ---------------------------------------------------------------------------
# 读接口：保持开放
# ---------------------------------------------------------------------------


def test_read_routes_stay_open(client):
    assert client.get("/skills").status_code == 200
    assert client.get("/skills/descriptors").status_code == 200
    assert client.get("/skills/demo").status_code == 200


# ---------------------------------------------------------------------------
# 管理员守卫（MCP 增删改依赖它）
# ---------------------------------------------------------------------------


def test_require_admin(client):
    assert client.get("/admin-probe").status_code == 401

    assert client.get("/admin-probe", headers=USER).status_code == 403

    no_role_claim = bearer(token(sub="u-dave", role=None))
    assert client.get("/admin-probe", headers=no_role_claim).status_code == 403

    resp = client.get("/admin-probe", headers=ADMIN)
    assert resp.status_code == 200 and resp.json() == {"user_id": "u-bob", "role": "admin"}

    assert client.get("/admin-probe", headers=BOOTSTRAP).status_code == 200


# ---------------------------------------------------------------------------
# 本地联调旁路
# ---------------------------------------------------------------------------


def test_dev_bypass_is_identity_aware(monkeypatch):
    install_test_verifier()
    app, _ = _build_app()
    monkeypatch.setattr(env_flag_module, "env_file_flag", lambda key: "1" if key == "DEV_AUTH_BYPASS" else "")
    monkeypatch.setenv("APP_ENV", "development")
    assert install_dev_bypass(app) is True

    client = TestClient(app)
    # 无凭证 → dev-user（admin 角色），没接 auth-server 时也能联调管理功能
    assert client.post("/skills", json={"body": "x"}).status_code == 201
    probe = client.get("/admin-probe")
    assert probe.status_code == 200 and probe.json() == {"user_id": "dev-user", "role": "admin"}

    # 带有效凭证 → 真实身份；旁路不会把真实的普通用户抬成管理员
    assert client.post("/skills", json={"body": "x"}, headers=USER).status_code == 201
    assert client.get("/admin-probe", headers=USER).status_code == 403
    assert client.get("/admin-probe", headers=ADMIN).json()["user_id"] == "u-bob"

    # 带了凭证但验不过 → 401，不静默降级为 dev-user
    assert client.post("/skills", json={"body": "x"}, headers=bearer("bad.token")).status_code == 401


def test_dev_bypass_never_installs_in_production_or_without_flag(monkeypatch):
    install_test_verifier()
    monkeypatch.setattr(env_flag_module, "env_file_flag", lambda key: "1" if key == "DEV_AUTH_BYPASS" else "")
    monkeypatch.setenv("APP_ENV", "production")
    prod_app, _ = _build_app()
    assert install_dev_bypass(prod_app) is False
    assert prod_app.dependency_overrides == {}
    # 生产上即使 .env 里带了开关，写接口依然 401
    assert TestClient(prod_app).post("/skills", json={"body": "x"}).status_code == 401

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setattr(env_flag_module, "env_file_flag", lambda key: "")
    assert install_dev_bypass(FastAPI()) is False


# ---------------------------------------------------------------------------
# 配置装配
# ---------------------------------------------------------------------------


def test_configure_reads_full_settings_from_env(monkeypatch):
    """配置必须从环境变量完整构建：只传 jwks_url 会让管理员白名单永远不生效"""
    monkeypatch.setenv("FOLIO_AUTH_ADMIN_USER_IDS", "first-admin, second-admin")
    monkeypatch.setenv("AUTH_SERVER_URL", "http://folio-auth-api:8003/")
    monkeypatch.delenv("FOLIO_AUTH_JWKS_URL", raising=False)

    auth_dep._configure_auth_core()
    settings = auth_dep.get_verifier_settings()
    assert settings.jwks_url == "http://folio-auth-api:8003/api/auth/jwks"
    assert settings.admin_user_ids == ("first-admin", "second-admin")
    assert settings.admin_roles == ("admin",)


def test_explicit_jwks_url_wins_over_auth_server_url(monkeypatch):
    monkeypatch.setenv("FOLIO_AUTH_JWKS_URL", "http://explicit:9000/jwks")
    monkeypatch.setenv("AUTH_SERVER_URL", "http://folio-auth-api:8003")

    auth_dep._configure_auth_core()
    assert auth_dep.get_verifier_settings().jwks_url == "http://explicit:9000/jwks"


def test_is_admin_matches_require_admin_rules(monkeypatch):
    install_test_verifier()
    from auth_core.claims import CurrentUser

    assert auth_dep.is_admin(CurrentUser(user_id="u-bob", role="admin")) is True
    assert auth_dep.is_admin(CurrentUser(user_id="bootstrap-admin")) is True
    assert auth_dep.is_admin(CurrentUser(user_id="u-alice")) is False
