#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""MCP 凭证加密（Fernet 对称加密，密钥来自环境变量 MCP_SECRET_KEY）。

MCP 服务的敏感字段——远程 URL（查询串里常带 key）、请求头、stdio 环境变量——
落盘前整体加密成一个 JSON 密文（mcp_server.secrets_enc）。密钥只存在于服务进程
的环境变量里，数据库泄露不等于凭证泄露。

生成密钥：
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Mapping, Optional

from cryptography.fernet import Fernet, InvalidToken

SECRET_KEY_ENV = "MCP_SECRET_KEY"


class SecretError(Exception):
    """凭证无法加解密（未配置密钥 / 密钥与加密时不一致 / 密文损坏）。"""


def secret_key_from_env() -> str:
    """读 MCP_SECRET_KEY；未配置返回空串"""
    return os.getenv(SECRET_KEY_ENV, "").strip()


def generate_key() -> str:
    """生成一把新的 Fernet 密钥（部署时生成一次，写进各环境的 env 文件）"""
    return Fernet.generate_key().decode()


class SecretBox:
    """对称加解密一个 JSON 对象。"""

    def __init__(self, key: str) -> None:
        try:
            self._fernet = Fernet(key.encode())
        except (TypeError, ValueError) as e:
            raise SecretError(f"{SECRET_KEY_ENV} 不是合法的 Fernet 密钥") from e

    @classmethod
    def from_env(cls) -> Optional["SecretBox"]:
        """按环境变量构造；未配置返回 None（由调用方决定是否拒绝写入）"""
        key = secret_key_from_env()
        return cls(key) if key else None

    def encrypt(self, data: Mapping[str, Any]) -> str:
        if not isinstance(data, Mapping):
            raise SecretError("待加密内容必须是对象")
        payload = json.dumps(dict(data), ensure_ascii=False, sort_keys=True)
        return self._fernet.encrypt(payload.encode("utf-8")).decode("ascii")

    def decrypt(self, token: Optional[str]) -> Dict[str, Any]:
        if not token:
            return {}
        try:
            raw = self._fernet.decrypt(token.encode("ascii"))
            data = json.loads(raw.decode("utf-8"))
        except InvalidToken as e:
            # 最常见的原因：换了 MCP_SECRET_KEY，旧密文再也解不开
            raise SecretError("凭证解密失败：MCP_SECRET_KEY 与加密时不一致") from e
        except (ValueError, UnicodeError) as e:
            raise SecretError("凭证密文损坏") from e
        if not isinstance(data, dict):
            raise SecretError("凭证明文不是对象")
        return data
