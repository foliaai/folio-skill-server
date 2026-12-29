# Skill Server · 第一方连接器与管理视图

[返回 RFC-001](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/README.md) · [实测与待验项](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/00_shared/07_local_validation.md)

设计中的代码片段用于说明方案，行号以提案时的代码为准。当前实现见[内部路由](../../../api/routers/knowledge.py)、[第一方连接器](../../../knowledge_connector.py)和[接口测试](../../../tests/test_mcp_api.py)。

[协议](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/00_shared/01_protocol.md) · [验收](02_testing_and_acceptance.md)

**范围**：仍只有 Skill Server 管理 MCP 连接。第一方地址来自部署，服务不是新建一条可编辑的 `mcp_server` 表记录；不改通用 stdio/SSE/HTTP 外部连接器，不改 `folio-skill-core`，不新增 MySQL 迁移。

```python
# CURRENT CODE — mcp_service.py:681 — DO NOT MODIFY HERE
outcome = await self._manager.call_tool(ep, route[1], arguments or {})
```

此调用只返回 `CallOutcome.text`。不把授权头写入现有缓存的 `ServerEndpoint.headers`，也不在 `result_to_text` 之后重新解析 JSON。新增 `knowledge_connector.py` 和 `api/routers/knowledge.py`，用 `main.py` 装配：

```python
# Proposed: KnowledgeConnector.call; per_call_client supplies a fresh request context
async def call(self, req, grant):
    name = self.approved_names[req.tool]
    async with self.per_call_client(grant) as client:
        result = await client.call_tool(name, req.arguments, meta=req.trace_meta())
    return checked_envelope(req, result.structured_content, result.is_error)
```

## 1. 发现与调用

1. `KNOWLEDGE_MCP_URL` 为经过部署审核的单一内部地址；校验目标 origin、固定路径和服务端身份，不允许跟随重定向、动态拼接 URL、环境代理或复用普通外部服务凭证。用户授权只出现在单请求上下文。SDK 的 `Client.call_tool(...,meta=...)` 和 `streamable_http_client` 已在 Skill 本地 2.3.0 环境核对；先按单次连接实现，任何连接池优化都要先验证并发隔离。
2. 启动或后台使用不带用户授权的连接获取 `tools/list`，检查六个裸名完整集合、唯一性、只读约定、输入与输出版本，跨页收齐。`revision` 为规范化清单版本。发布不可变快照，建议 60s 后台刷新，失败标异常；保留最后一次验证通过的定义最多 5 分钟用于展示，不能据此认定服务健康。缺失、同名、额外工具或不兼容 schema 阻止整组启用。数字计入装配监控。
3. 对 Agent 返回 `{v:1,revision,tools:[{name,full_name,description,input_schema,output_schema}]}`。`tool` 只接受全名精确查表，禁止拆前缀决定服务；再映射为 AKS 裸名。`_meta` 只从已验证的运行时字段构造。核对响应 ID、工具名、版本、来源引用闭合性和结果上限；出错返回协议错误码，不把上游原始异常塞进提示词。
4. `mcp_service.py` 现有 `enabled_tools()`、`_max_total_tools` 及旧内部 API 不导出系统项，避免旧 Agent 暴露无授权入口。预检存量服务名及工具全名冲突，有冲突则阻断新模式并交管理员处理，不能自动重命名、禁用或删除现有服务。新建、测试、编辑时禁止占用保留名。既有外部服务不得拿到系统连接器的认证方式。

## 2. 管理界面与降级

`api/schemas.py` 的 `McpServerResponse` 增 `builtin:bool=false,read_only:bool=false`。管理页显式请求内置条目后在 `api/routers/mcp.py` 合并合成视图，`can_manage` 仍表示全局管理员，不能让只读服务影响其他服务。详情也要求显式请求内置项；没有参数时返回旧逻辑。首版不要输出真实目标地址、内部错误、headers 或环境配置。

```json
{
  "name":"folio_knowledge","display_name":"Folio 知识库","description":"内置知识工具",
  "builtin":true,"read_only":true,"transport":"streamable_http","url":"",
  "enabled":true,"status":"ok","tool_count":6,"enabled_tool_count":6
}
```

`status=unchecked|ok|error` 表示尚未探测、可发现或不可用，不代表某用户有权限。启用由部署决定；详情的 `tools` 复用 `_tool_view` 各字段，失败且无快照时显示未知或不可用，不虚报六项健康。任何管理员的 `PUT`、启停、删、刷新、单工具启停在路由和服务层拒绝系统对象，返回 `403`；创建或测试占用名称返回 `409`。不向通用数据面引入新的默认服务。

后台刷新与调用均需超时、显式取消和清理。用户拒绝不计为服务故障，不能触发现有全局连接失败冷却。客户端不做静默重试。网关断连与 AKS 拒绝分开编码；没有可靠错误类别时采用保守失败，不能诱导换路。管理面异常不得阻塞已有外部服务使用。
