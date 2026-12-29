#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""skill-service 请求/响应 Pydantic 模型。"""

from __future__ import annotations

from typing import Any, Generic, List, Literal, Optional, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


# ---------------------------------------------------------------------------
# 统一响应（对齐知识系统 ApiResponse）
# ---------------------------------------------------------------------------


class ApiResponse(BaseModel, Generic[T]):
    """统一 API 响应格式。"""

    code: int = Field(default=200, description="状态码")
    message: str = Field(default="success", description="响应消息")
    data: Optional[T] = Field(default=None, description="响应数据")

    @classmethod
    def success(cls, data: Any = None, message: str = "success") -> "ApiResponse":
        return cls(code=200, message=message, data=data)

    @classmethod
    def error(cls, message: str, code: int = 400, data: Any = None) -> "ApiResponse":
        return cls(code=code, message=message, data=data)


# ---------------------------------------------------------------------------
# 技能相关
# ---------------------------------------------------------------------------


class SkillDescriptorResponse(BaseModel):
    """技能描述符响应。"""

    name: str
    description: str
    category: str
    tags: List[str] = []
    version: str = "1.0.0"
    requires_tools: List[str] = []
    fallback_for_tools: List[str] = []
    source: str  # "builtin" | "custom"
    enabled: bool = True
    deletable: bool = False
    cover_url: Optional[str] = Field(
        default=None,
        description="自定义封面相对路径（图片存 MinIO，地址记在 skill.cover_object_key）",
    )


class SkillDetailResponse(BaseModel):
    """技能详情响应（含正文）。"""

    descriptor: SkillDescriptorResponse
    body: str
    files: List[str] = []


class SkillCreateRequest(BaseModel):
    """创建自定义技能请求。"""

    body: str = Field(..., description="完整 SKILL.md 内容（含 frontmatter）")


class SkillUpdateRequest(BaseModel):
    """编辑自定义技能请求。"""

    body: str = Field(..., description="完整 SKILL.md 内容（含 frontmatter）")


class SkillEnabledRequest(BaseModel):
    """启停技能请求。"""

    enabled: bool = Field(..., description="true=启用, false=停用")


class DescriptorsResponse(BaseModel):
    """/descriptors 响应（供各后端拉取）。"""

    descriptors: List[SkillDescriptorResponse]
    version: int


# ---------------------------------------------------------------------------
# MCP 服务（与技能同域管理；连接由 skill-server 统一代理）
# ---------------------------------------------------------------------------


class McpSecretEntry(BaseModel):
    """请求头 / 环境变量的一行。value 留空表示沿用已保存的值（编辑时不必重新输入密钥）。"""

    name: str = Field(default="", max_length=128)
    value: str = Field(default="", max_length=4096)


class McpSecretEntryResponse(BaseModel):
    """对外只返回名称，绝不回显值"""

    name: str
    configured: bool = True


class McpServerUpsertRequest(BaseModel):
    """新增 / 编辑 MCP 服务"""

    name: str = Field(
        ...,
        max_length=64,
        description="标识：小写字母开头，小写字母/数字/中划线/下划线，最长 40；创建后不可改",
    )
    display_name: str = Field(default="", max_length=128, description="显示名称，留空则用标识")
    description: str = Field(default="", max_length=1024)
    transport: Literal["streamable_http", "sse", "stdio"] = Field(
        default="streamable_http", description="传输方式"
    )
    url: str = Field(default="", max_length=2048, description="远程服务的 MCP 端点")
    command: str = Field(default="", max_length=512, description="stdio：启动命令")
    args: List[str] = Field(default_factory=list, description="stdio：命令参数")
    headers: List[McpSecretEntry] = Field(default_factory=list, description="随请求发送的请求头（含认证）")
    env: List[McpSecretEntry] = Field(default_factory=list, description="stdio：环境变量")
    timeout_ms: int = Field(default=30000, ge=1000, le=300000, description="单次调用超时（毫秒）")
    enabled: bool = Field(default=True, description="启用后其工具对首页和知识库可见")


class McpServerEnabledRequest(BaseModel):
    enabled: bool


class McpToolEnabledRequest(BaseModel):
    enabled: bool


class McpToolResponse(BaseModel):
    name: str
    full_name: str = Field(..., description="对话侧使用的工具全名 mcp_<服务>__<工具>")
    title: str = ""
    description: str = ""
    input_schema: dict = Field(default_factory=dict)
    annotations: Optional[dict] = None
    enabled: bool = True
    updated_at: Optional[str] = None


class McpServerResponse(BaseModel):
    """MCP 服务的脱敏视图"""

    builtin: bool = False
    read_only: bool = False
    name: str
    display_name: str
    description: str
    transport: str
    url: str = Field(default="", description="已脱敏：查询串的值被遮盖")
    command: str = ""
    args: List[str] = Field(default_factory=list)
    headers: List[McpSecretEntryResponse] = Field(default_factory=list)
    env: List[McpSecretEntryResponse] = Field(default_factory=list)
    timeout_ms: int = 30000
    enabled: bool = True
    status: str = Field(default="unchecked", description="ok | error | unchecked")
    last_error: Optional[str] = None
    last_checked_at: Optional[str] = None
    tool_count: int = 0
    enabled_tool_count: int = 0
    created_by: str = ""
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class McpServerListResponse(BaseModel):
    servers: List[McpServerResponse]
    can_manage: bool = Field(..., description="当前用户是否为管理员（可增删改）")


class McpServerDetailResponse(BaseModel):
    server: McpServerResponse
    tools: List[McpToolResponse]


class McpServerTestResponse(BaseModel):
    """测试连接的结果：连接成功时列出发现的工具"""

    tools: List[McpToolResponse]


class McpEnabledTool(BaseModel):
    """导出给 AKS / agent-server 的工具（已启用服务的已启用工具）"""

    name: str
    server: str
    title: str = ""
    description: str = ""
    input_schema: dict = Field(default_factory=dict)
    annotations: Optional[dict] = None


class McpEnabledToolsResponse(BaseModel):
    version: int = Field(..., description="版本号：变化即表示工具清单有更新")
    tools: List[McpEnabledTool]
    max_wait_seconds: Optional[float] = Field(
        default=None,
        description="对话侧等待一次调用的上限（秒）= 最慢服务的超时 + 建连余量；没有工具时为空",
    )


class McpCallRequest(BaseModel):
    tool: str = Field(..., max_length=128, description="工具全名 mcp_<服务>__<工具>")
    arguments: dict = Field(default_factory=dict)


class McpCallResponse(BaseModel):
    ok: bool
    is_error: bool = Field(default=False, description="外部服务自己报告工具执行出错")
    text: str
    duration_ms: int = 0
