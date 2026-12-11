#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""从 .env 文件直读开关值（不经 os.environ）。

为什么存在：dotenv 的 load_dotenv 只添加/覆盖键、从不删除；uvicorn --reload 是
同进程重导模块——曾在 .env 里后被删掉的键会永久残留在 os.environ 里，导致
"删行不生效、须重启进程"。DEV_AUTH_BYPASS 这类本地联调专用开关（生产硬拒绝）
因此以文件为唯一事实源：删行 + 保存即切换。

与 folio-agent-server 的 api/dependencies/_env_file_flag.py 同构。
"""

from pathlib import Path


def env_file_flag(key: str) -> str:
    """读仓库根目录 .env 中 key 的值（无该键/文件不可读返回空串；不抛异常）"""
    try:
        # 本文件位于 <root>/api/dependencies/，向上三级是仓库根
        env_path = Path(__file__).resolve().parent.parent.parent / ".env"
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, _, v = stripped.partition("=")
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""
