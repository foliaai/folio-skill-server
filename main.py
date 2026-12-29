#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""Skill Service 入口。

独立进程部署，独占共享 MySQL，对外暴露 REST API。同时是技能与 MCP 服务的统一管理面
（"AI 资源管理"），并作为 MCP 网关代理首页 / 知识库对话的外部工具调用。

启动方式:
    uv run uvicorn main:app --reload --host 0.0.0.0 --port 8001
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import AsyncGenerator, Optional

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger
from knowledge_connector import configured, connector

# 加载 .env
load_dotenv()

# ---------------------------------------------------------------------------
# 全局 SkillService / McpService 实例
# ---------------------------------------------------------------------------

_skill_service = None
_mcp_service = None


def get_skill_service():
    """获取全局 SkillService 实例。"""
    if _skill_service is None:
        raise RuntimeError("SkillService 尚未初始化")
    return _skill_service


def get_mcp_service():
    """获取全局 McpService 实例（MCP 表未建成时为 None）。"""
    if _mcp_service is None:
        raise RuntimeError("McpService 尚未初始化")
    return _mcp_service


# ---------------------------------------------------------------------------
# MySQL 连接（skill-service 自己管理，不依赖 agent_infra_service 的工厂）
# ---------------------------------------------------------------------------


def _create_engine_and_session():
    """从环境变量创建 SQLAlchemy engine 和 session 工厂。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    host = os.getenv("MYSQL_HOST", "127.0.0.1")
    port = int(os.getenv("MYSQL_PORT", "3306"))
    user = os.getenv("MYSQL_USER", "root")
    password = os.getenv("MYSQL_PASSWORD", "")
    database = os.getenv("MYSQL_DATABASE", "default")

    url = f"mysql+pymysql://{user}:{password}@{host}:{port}/{database}?charset=utf8mb4"
    engine = create_engine(url, pool_pre_ping=True, pool_recycle=3600)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    return engine, session_factory


# ---------------------------------------------------------------------------
# MCP 网关初始化
# ---------------------------------------------------------------------------


def _init_mcp_gateway(session_factory) -> bool:
    """装配 MCP 网关（管理面 + 数据面）。返回是否就绪。

    任何失败都不阻断技能服务：MCP 接口返回 503，技能功能照常。
    """
    global _mcp_service
    try:
        from mcp_manager import McpManager
        from mcp_repo import McpRepository
        from mcp_secrets import SECRET_KEY_ENV, SecretBox, SecretError, secret_key_from_env
        from mcp_service import McpService

        mcp_repo = McpRepository(session_factory=session_factory)
        mcp_repo.ensure_tables()
        # 密钥缺失或格式错误都不算初始化失败：MCP 列表照常可读，增删改会被拒绝并提示原因
        secrets = None
        try:
            secrets = SecretBox.from_env()
        except SecretError as e:
            logger.error(f"{e}——MCP 服务的增删改将被拒绝，直到修正 {SECRET_KEY_ENV}")
        if secrets is None and not secret_key_from_env():
            logger.warning(
                f"未配置 {SECRET_KEY_ENV}：MCP 服务的增删改会被拒绝（凭证无法加密落盘）"
            )
        _mcp_service = McpService(repo=mcp_repo, manager=McpManager(), secrets=secrets)
        logger.info("MCP 网关已就绪 (mcp_server, mcp_tool, mcp_version)")
        return True
    except Exception as e:  # noqa: BLE001
        logger.error(f"MCP 网关初始化失败，MCP 接口将不可用: {e}")
        return False


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    global _skill_service

    logger.info("Skill Service 启动中...")

    from skill_core import SkillRegistry
    from skill_core.adapters.mysql_repo import MySQLSkillRepository

    engine, session_factory = _create_engine_and_session()

    repo = MySQLSkillRepository(session_factory=session_factory)
    repo.ensure_tables()

    import skill_core as _sc
    builtin_dir = Path(_sc.__file__).resolve().parent / "skills"
    if not builtin_dir.is_dir():
        builtin_dir = Path("./skills")
        builtin_dir.mkdir(exist_ok=True)

    registry = SkillRegistry(builtin_dir=builtin_dir, repo=repo)

    from cover_repo import SkillCoverRepository
    from cover_store import CoverStore
    from minio_store import minio_from_env
    from skill_service import SkillService

    cover_repo = SkillCoverRepository(session_factory=session_factory)
    cover_repo.ensure_columns()
    minio = minio_from_env()
    covers = CoverStore(cover_repo, minio)
    _skill_service = SkillService(registry=registry, repo=repo, covers=covers)
    logger.info(
        f"Skill Service 已就绪 (builtin_dir={builtin_dir}, "
        f"covers=minio://{minio.bucket}/skill-covers)"
    )

    _init_mcp_gateway(session_factory)

    refresh = asyncio.create_task(connector.refresh(_mcp_service)) if configured() else None
    try:
        yield
    finally:
        if refresh:
            refresh.cancel()
            with suppress(asyncio.CancelledError):
                await refresh

    logger.info("Skill Service 关闭中...")
    if _mcp_service is not None:
        try:
            await _mcp_service.aclose()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"MCP 网关关闭忽略: {e}")
    engine.dispose()
    logger.info("Skill Service 已关闭")


# ---------------------------------------------------------------------------
# FastAPI App
# ---------------------------------------------------------------------------


app = FastAPI(
    title="Skill Service",
    description="技能与 MCP 服务管理（独立进程，独占 MySQL），并作为 MCP 网关代理外部工具调用",
    version="0.2.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 本地联调鉴权旁路（DEV_AUTH_BYPASS 且非 production；生产永不生效）
try:
    from api.dependencies.auth import install_dev_bypass

    install_dev_bypass(app)
except Exception as e:  # noqa: BLE001
    logger.debug(f"dev bypass check skipped: {e}")

# 注册路由
from api.routers.mcp import router as mcp_router
from api.routers.knowledge import router as knowledge_router
from api.routers.skill import router as skill_router

app.include_router(skill_router)
app.include_router(mcp_router)
app.include_router(knowledge_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "skill-service"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8001, reload=True)
