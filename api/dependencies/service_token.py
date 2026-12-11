#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""内部接口的服务令牌校验（AKS / agent-server → skill-server 的数据面调用）。

为什么不走用户 JWT：AKS 目前不保留调用者的 JWT（鉴权后只留下 user_id）。
内部接口用三方一致的服务令牌辨认"这是本平台的后端"，用户身份由后端以
X-Folio-User-Id 头如实转交，只用于审计，不用于授权（MCP 服务是全员可用的平台资源）。

环境变量：MCP_SERVICE_TOKEN（建议 `python -c "import secrets; print(secrets.token_urlsafe(32))"`）。
未配置时内部接口返回 503——宁可不可用，也不能不设防地开放工具调用。
"""

from __future__ import annotations

import hmac
import os
from typing import Optional

from fastapi import Header, HTTPException

ENV_KEY = "MCP_SERVICE_TOKEN"
TOKEN_HEADER = "X-Folio-Service-Token"
USER_HEADER = "X-Folio-User-Id"


def service_token_from_env() -> str:
    return os.getenv(ENV_KEY, "").strip()


async def require_service_token(
    x_folio_service_token: Optional[str] = Header(None, alias=TOKEN_HEADER),
    x_folio_user_id: Optional[str] = Header(None, alias=USER_HEADER),
) -> str:
    """校验服务令牌，返回转交来的用户 id（可能为空串）。

    Raises:
        HTTPException: 503 未配置令牌 / 401 令牌缺失或不匹配
    """
    expected = service_token_from_env()
    if not expected:
        raise HTTPException(status_code=503, detail=f"内部接口未配置服务令牌（{ENV_KEY}）")

    provided = (x_folio_service_token or "").strip()
    # 定长比较，不因提前返回而泄露令牌的前缀匹配长度
    if not provided or not hmac.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="服务令牌无效")

    return (x_folio_user_id or "").strip()[:64]
