#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""MCP 服务 REST 路由：管理面（JWT）+ 数据面内部接口（服务令牌）。

MCP 与技能同域管理。管理面：GET 要求登录；增删改、启停、刷新、逐工具启停要求管理员。
内部接口 /internal/mcp/* 只给 AKS 与 agent-server 调用（X-Folio-Service-Token），
用户身份由它们以 X-Folio-User-Id 转交，仅用于审计。
"""

from fastapi import APIRouter, Depends, HTTPException
from loguru import logger

from api.dependencies.auth import get_current_user, is_admin, require_admin
from api.dependencies.service_token import require_service_token
from api.schemas import (
    ApiResponse,
    McpCallRequest,
    McpCallResponse,
    McpEnabledToolsResponse,
    McpSecretEntryResponse,
    McpServerDetailResponse,
    McpServerEnabledRequest,
    McpServerListResponse,
    McpServerResponse,
    McpServerTestResponse,
    McpServerUpsertRequest,
    McpToolEnabledRequest,
)
from auth_core.claims import CurrentUser
from knowledge_connector import NAME, configured, connector
from mcp_manager import McpError as TransportError
from mcp_secrets import SecretError
from mcp_service import (
    ConnectionFailed,
    DuplicateName,
    InvalidConfig,
    NotConfigured,
    NotFound,
    parse_full_tool_name,
)

router = APIRouter(tags=["MCP"])


# ---------------------------------------------------------------------------
# 依赖
# ---------------------------------------------------------------------------


def _get_service():
    """取 McpService；启动时表没建成则 MCP 接口整体不可用（503），不影响技能功能。"""
    from main import get_mcp_service

    try:
        return get_mcp_service()
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail="MCP 网关未就绪，请查看 skill-server 启动日志") from e


def _tool_view(tool: dict) -> dict:
    return {
        "name": tool["name"],
        "full_name": tool["full_name"],
        "title": tool.get("title") or "",
        "description": tool.get("description") or "",
        "input_schema": tool.get("input_schema") or {},
        "annotations": tool.get("annotations"),
        "enabled": bool(tool.get("enabled", True)),
        "updated_at": tool["updated_at"].isoformat() if tool.get("updated_at") else None,
    }


def _server_view(server: dict) -> McpServerResponse:
    headers = [
        McpSecretEntryResponse(name=h["name"], configured=bool(h.get("configured", True)))
        for h in server.get("headers") or []
    ]
    env = [
        McpSecretEntryResponse(name=h["name"], configured=bool(h.get("configured", True)))
        for h in server.get("env") or []
    ]
    return McpServerResponse(
        **{k: v for k, v in server.items() if k not in ("headers", "env", "created_at", "updated_at", "last_checked_at")},
        headers=headers,
        env=env,
        created_at=server["created_at"].isoformat() if server.get("created_at") else None,
        updated_at=server["updated_at"].isoformat() if server.get("updated_at") else None,
        last_checked_at=(
            server["last_checked_at"].isoformat() if server.get("last_checked_at") else None
        ),
    )


def _raise_http(e: Exception) -> None:
    if isinstance(e, PermissionError):
        raise HTTPException(status_code=403, detail="内置服务只读")
    if isinstance(e, NotFound):
        raise HTTPException(status_code=404, detail=str(e))
    if isinstance(e, DuplicateName):
        raise HTTPException(status_code=409, detail=str(e))
    if isinstance(e, (InvalidConfig, ConnectionFailed)):
        # 连不上也用 422：请求本身没问题，是这份配置不可用，原因写清楚给管理员看
        raise HTTPException(status_code=422, detail=str(e))
    if isinstance(e, (NotConfigured, SecretError)):
        raise HTTPException(status_code=503, detail=str(e))
    if isinstance(e, LookupError):
        raise HTTPException(status_code=404, detail=str(e.args[0]) if e.args else "不存在")

    logger.exception(f"MCP 操作异常: {e}")
    raise HTTPException(status_code=500, detail="内部服务器错误")


# ---------------------------------------------------------------------------
# 管理面
# ---------------------------------------------------------------------------


@router.get("/mcp-servers", response_model=ApiResponse[McpServerListResponse])
async def list_mcp_servers(user: CurrentUser = Depends(get_current_user), include_builtin: bool = False):
    """MCP 服务列表。can_manage 告诉前端当前用户能否增删改。"""
    svc = _get_service()
    servers = await svc.list_servers()
    if include_builtin and configured() and connector.status != "conflict" and not any(s["name"] == NAME for s in servers):
        servers.insert(0, connector.view()["server"])
    return ApiResponse.success(
        McpServerListResponse(servers=[_server_view(s) for s in servers], can_manage=is_admin(user))
    )


@router.post("/mcp-servers/test", response_model=ApiResponse[McpServerTestResponse])
async def test_mcp_server(
    req: McpServerUpsertRequest,
    _: CurrentUser = Depends(require_admin),
):
    """测试一份配置（不保存）：真实连接并列出工具。"""
    svc = _get_service()
    try:
        tools = await svc.test_config(req.model_dump())
    except Exception as e:  # noqa: BLE001
        _raise_http(e)
    return ApiResponse.success(McpServerTestResponse(tools=[_tool_view(t) for t in tools]))


@router.post("/mcp-servers", response_model=ApiResponse[McpServerDetailResponse], status_code=201)
async def create_mcp_server(
    req: McpServerUpsertRequest,
    admin: CurrentUser = Depends(require_admin),
):
    """新增 MCP 服务。连接成功并拉到工具清单才会保存。"""
    svc = _get_service()
    try:
        detail = await svc.create(req.model_dump(), user_id=admin.user_id)
    except Exception as e:  # noqa: BLE001
        _raise_http(e)
    return ApiResponse.success(_detail_response(detail))


@router.get("/mcp-servers/{name}", response_model=ApiResponse[McpServerDetailResponse])
async def get_mcp_server(name: str, _: CurrentUser = Depends(get_current_user), include_builtin: bool = False):
    """MCP 服务详情（含工具清单）。"""
    svc = _get_service()
    try:
        detail = await svc.get_server(name)
    except NotFound as exc:
        if name != NAME or not include_builtin or not configured() or connector.status == "conflict":
            _raise_http(exc)
        detail = connector.view()
    except Exception as e:  # noqa: BLE001
        _raise_http(e)
    return ApiResponse.success(_detail_response(detail))


@router.put("/mcp-servers/{name}", response_model=ApiResponse[McpServerDetailResponse])
async def update_mcp_server(
    name: str,
    req: McpServerUpsertRequest,
    admin: CurrentUser = Depends(require_admin),
):
    """编辑 MCP 服务。密钥留空表示沿用已保存的值。"""
    svc = _get_service()
    try:
        detail = await svc.update(name, req.model_dump(), user_id=admin.user_id)
    except Exception as e:  # noqa: BLE001
        _raise_http(e)
    return ApiResponse.success(_detail_response(detail))


@router.patch("/mcp-servers/{name}/enabled", response_model=ApiResponse[McpServerDetailResponse])
async def set_mcp_server_enabled(
    name: str,
    req: McpServerEnabledRequest,
    admin: CurrentUser = Depends(require_admin),
):
    """启用 / 停用。停用后首页与知识库立刻拿不到该服务的工具。"""
    svc = _get_service()
    try:
        detail = await svc.set_enabled(name, req.enabled, user_id=admin.user_id)
    except Exception as e:  # noqa: BLE001
        _raise_http(e)
    return ApiResponse.success(_detail_response(detail))


@router.post("/mcp-servers/{name}/refresh", response_model=ApiResponse[McpServerDetailResponse])
async def refresh_mcp_server_tools(name: str, admin: CurrentUser = Depends(require_admin)):
    """重新拉取工具清单（保留仍存在的工具的启停状态）。"""
    svc = _get_service()
    try:
        detail = await svc.refresh_tools(name, user_id=admin.user_id)
    except Exception as e:  # noqa: BLE001
        _raise_http(e)
    return ApiResponse.success(_detail_response(detail))


@router.patch(
    "/mcp-servers/{name}/tools/{tool_name}/enabled",
    response_model=ApiResponse,
)
async def set_mcp_tool_enabled(
    name: str,
    tool_name: str,
    req: McpToolEnabledRequest,
    admin: CurrentUser = Depends(require_admin),
):
    """单独启用 / 关闭某个工具（收敛暴露给模型的工具数量）。"""
    svc = _get_service()
    try:
        await svc.set_tool_enabled(name, tool_name, req.enabled, user_id=admin.user_id)
    except Exception as e:  # noqa: BLE001
        _raise_http(e)
    return ApiResponse.success()


@router.delete("/mcp-servers/{name}", response_model=ApiResponse)
async def delete_mcp_server(name: str, admin: CurrentUser = Depends(require_admin)):
    """删除 MCP 服务及其工具清单。"""
    svc = _get_service()
    try:
        await svc.delete(name, user_id=admin.user_id)
    except Exception as e:  # noqa: BLE001
        _raise_http(e)
    return ApiResponse.success()


def _detail_response(detail: dict) -> McpServerDetailResponse:
    return McpServerDetailResponse(
        server=_server_view(detail["server"]),
        tools=[_tool_view(t) for t in detail["tools"]],
    )


# ---------------------------------------------------------------------------
# 数据面：内部接口（AKS / agent-server → skill-server）
# ---------------------------------------------------------------------------


@router.get("/internal/mcp/tools", response_model=ApiResponse[McpEnabledToolsResponse])
async def internal_enabled_tools(_: str = Depends(require_service_token)):
    """已启用服务的已启用工具，带版本号。对话侧每轮拉一次，版本号没变就用本地缓存。"""
    svc = _get_service()
    try:
        data = await svc.enabled_tools()
    except Exception as e:  # noqa: BLE001 —— 库不可用：让对话侧沿用它们自己上次的结果
        logger.error(f"导出外部工具清单失败: {e}")
        raise HTTPException(status_code=503, detail="外部工具清单暂不可用") from e
    return ApiResponse.success(McpEnabledToolsResponse(**data))


@router.post("/internal/mcp/call", response_model=ApiResponse[McpCallResponse])
async def internal_call_tool(
    req: McpCallRequest,
    user_id: str = Depends(require_service_token),
):
    """代理一次外部工具调用。"""
    svc = _get_service()
    try:
        parse_full_tool_name(req.tool)
        result = await svc.call(req.tool, req.arguments, user_id=user_id)
    except (NotFound, InvalidConfig) as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except TransportError as e:
        # 连接层失败：502 + 原因，对话侧把原因作为工具结果告诉模型
        raise HTTPException(status_code=502, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        logger.exception(f"外部工具调用异常: tool={req.tool} user={user_id}: {e}")
        raise HTTPException(status_code=500, detail="外部工具调用失败") from e
    return ApiResponse.success(McpCallResponse(**result))
