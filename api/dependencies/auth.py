#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""认证依赖（委托 folio-auth-core 统一验签，对齐 AKS / agent-server 模式）。

签发完全由 folio-auth-server 承担，本服务只验 RS256 JWT。

环境变量：
    AUTH_SERVER_URL              folio-auth-server 地址（默认 http://localhost:8003）
    FOLIO_AUTH_JWKS_URL          直接指定 JWKS 端点（设置后优先于 AUTH_SERVER_URL 推导）
    FOLIO_AUTH_ADMIN_ROLES       视为管理员的角色集合（默认 admin）
    FOLIO_AUTH_ADMIN_USER_IDS    引导管理员 user_id 白名单（逗号分隔；首个管理员授角色前使用）
    APP_ENV                      development / production；DEV_AUTH_BYPASS 在 production 下硬拒绝

路由约定：
    - 读接口（GET /skills*、封面图）不鉴权：AKS 不带凭证调用它们，封面还要供 <img> 直接加载；
    - 技能写接口要求登录（get_current_user_id）；
    - MCP 服务的增删改要求管理员（require_admin）。
"""

from __future__ import annotations

import os
from dataclasses import replace

from fastapi import HTTPException, Request
from loguru import logger

from auth_core import AuthCoreSettings, configure_verifier
from auth_core.claims import CurrentUser
from auth_core.deps import get_current_user, get_current_user_id, require_admin
from auth_core.settings import get_auth_core_settings

__all__ = ["get_current_user", "get_current_user_id", "require_admin", "is_admin"]


def _configure_auth_core() -> None:
    """按本服务环境装配 auth-core 校验器（import 时执行一次）。

    配置必须从环境变量完整构建，而不是只传 jwks_url：管理员判定依赖
    FOLIO_AUTH_ADMIN_ROLES / FOLIO_AUTH_ADMIN_USER_IDS，漏掉它们 require_admin 永远 403。
    """
    settings = get_auth_core_settings()

    # 显式 FOLIO_AUTH_JWKS_URL 优先；否则由 AUTH_SERVER_URL 推导；都没有则用包默认值
    server_base = (os.getenv("AUTH_SERVER_URL") or "").strip().rstrip("/")
    if not os.getenv("FOLIO_AUTH_JWKS_URL", "").strip() and server_base:
        settings = replace(settings, jwks_url=f"{server_base}/api/auth/jwks")

    configure_verifier(settings)


async def _dev_bypass_current_user(request: Request) -> CurrentUser:
    """
    身份感知旁路（仅 DEV_AUTH_BYPASS 激活时被装进 dependency_overrides）：
    - 无凭证 → dev-user，角色为 admin（本地联调没有管理员账号可登录，否则管理功能没法试）；
    - 带有效 Bearer JWT → 验签后返回**真实**用户（真实账号流量与 dev-user 天然隔离）；
    - 带了凭证但验不过 → 401。客户端声称了身份却无效属于客户端故障，响亮失败而非
      静默改写成 dev-user——否则过期 token 的流量会悄悄落进 dev-user 命名空间。

    这段代码在生产永不执行（install_dev_bypass 有 APP_ENV=production 硬拒绝）。
    """
    authorization = request.headers.get("Authorization", "")
    scheme, _, param = authorization.partition(" ")
    token = param.strip() if scheme.strip().lower() == "bearer" else ""
    if not token:
        return CurrentUser(user_id="dev-user", role="admin")
    try:
        from auth_core.verifier import get_verifier

        return await get_verifier().verify(token)
    except Exception as e:  # noqa: BLE001 —— 带了无效凭证：按正常链路语义拒绝
        logger.warning(f"dev bypass: token 验签失败，拒绝（401）: {e}")
        raise HTTPException(status_code=401, detail="无效的登录凭证") from e


async def _dev_bypass_user_id(request: Request) -> str:
    user = await _dev_bypass_current_user(request)
    return user.user_id


async def _dev_bypass_admin(request: Request) -> CurrentUser:
    """旁路下的管理员守卫：与正式链路同一套判定——旁路不能把真实的普通用户抬成管理员。"""
    user = await _dev_bypass_current_user(request)
    if is_admin(user):
        return user
    raise HTTPException(status_code=403, detail="需要管理员权限")


def get_verifier_settings() -> AuthCoreSettings:
    from auth_core.verifier import get_verifier

    return get_verifier().settings


def is_admin(user: CurrentUser) -> bool:
    """不抛异常的管理员判定（列表接口用它给前端返回 can_manage）。规则与 require_admin 一致。"""
    settings = get_verifier_settings()
    return user.role in settings.admin_roles or user.user_id in settings.admin_user_ids


def install_dev_bypass(app) -> bool:
    """
    本地联调旁路：开启时把鉴权依赖替换为身份感知的旁路实现（见 _dev_bypass_current_user）。
    仅非 production 环境生效；返回是否已安装。

    DEV_AUTH_BYPASS 的唯一事实源是仓库根目录的 .env 文件（直读，不读 os.environ）。
    生产容器里没有这个文件，所以这个开关在生产上无法被 env_file 意外打开。
    """
    from api.dependencies._env_file_flag import env_file_flag

    if env_file_flag("DEV_AUTH_BYPASS") not in ("1", "true", "yes"):
        return False
    if (os.getenv("APP_ENV") or "").strip().lower() == "production":
        logger.error("DEV_AUTH_BYPASS is set but APP_ENV=production — refusing")
        return False

    app.dependency_overrides[get_current_user] = _dev_bypass_current_user
    app.dependency_overrides[get_current_user_id] = _dev_bypass_user_id
    app.dependency_overrides[require_admin] = _dev_bypass_admin
    logger.warning("DEV_AUTH_BYPASS active: auth bypassed (dev only, identity-aware)")
    return True


_configure_auth_core()
