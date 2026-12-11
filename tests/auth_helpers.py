#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""测试用 token 工具：用静态 JWKS 走真实的 RS256 验签路径（不发网络请求）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from auth_core import AuthCoreSettings, configure_verifier

_ISSUER = "folio-auth"
_KID = "test-key"

_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = jwt.algorithms.RSAAlgorithm.to_jwk(_PRIVATE_KEY.public_key(), as_dict=True)
_JWK.update({"kid": _KID, "alg": "RS256", "use": "sig"})
JWKS = {"keys": [_JWK]}

# 白名单里的引导管理员（测试 FOLIO_AUTH_ADMIN_USER_IDS 这条判定路径）
BOOTSTRAP_ADMIN = "bootstrap-admin"


def install_test_verifier() -> None:
    """把进程级验签器换成静态 JWKS 版本"""
    configure_verifier(
        AuthCoreSettings(jwks_url="http://test/jwks", admin_user_ids=(BOOTSTRAP_ADMIN,)),
        static_jwks=JWKS,
    )


def token(*, sub: str, role: str | None = "user", expired: bool = False) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": sub,
        "iss": _ISSUER,
        "iat": now,
        "exp": now - timedelta(minutes=5) if expired else now + timedelta(hours=1),
    }
    if role is not None:
        payload["role"] = role
    return jwt.encode(payload, _PRIVATE_KEY, algorithm="RS256", headers={"kid": _KID})


def bearer(token_value: str) -> dict:
    return {"Authorization": f"Bearer {token_value}"}


# 常用身份：普通用户 / 管理员角色 / 白名单引导管理员
USER = bearer(token(sub="u-alice", role="user"))
ADMIN = bearer(token(sub="u-bob", role="admin"))
BOOTSTRAP = bearer(token(sub=BOOTSTRAP_ADMIN, role="user"))


__all__ = [
    "ADMIN",
    "BOOTSTRAP",
    "BOOTSTRAP_ADMIN",
    "USER",
    "bearer",
    "install_test_verifier",
    "token",
]
