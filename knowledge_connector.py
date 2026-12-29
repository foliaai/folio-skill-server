"""First-party discovery and structured MCP calls, isolated from third-party credentials."""
import asyncio
import hashlib
import json
import os
import ssl
import time
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

NAME = "folio_knowledge"
DOCKER_MCP_URLS = {
    "http://aks-api:8000/internal/knowledge/mcp",
    "http://aks-api-jp:8000/internal/knowledge/mcp",
}
TOOLS = {f"mcp_{NAME}__{k}": k for k in (
    "list_documents", "get_knowledge_base_overview", "get_document_info",
    "search_knowledge_base", "grep_chunks", "read_chunks",
)}


def configured():
    return bool(os.getenv("KNOWLEDGE_MCP_URL"))


@asynccontextmanager
async def _connect(grant=None):
    url = os.environ["KNOWLEDGE_MCP_URL"]
    parts = urlsplit(url)
    if (parts.path != "/internal/knowledge/mcp" or parts.query or parts.fragment or parts.username is not None
            or not parts.hostname):
        raise ValueError("invalid knowledge endpoint")
    if parts.scheme == "https":
        verify = ssl.create_default_context(cafile=os.getenv("KNOWLEDGE_CA_FILE"))
        if os.getenv("KNOWLEDGE_CLIENT_CERT"):
            verify.load_cert_chain(os.environ["KNOWLEDGE_CLIENT_CERT"], os.environ["KNOWLEDGE_CLIENT_KEY"])
    elif parts.scheme == "http" and (parts.hostname in {"localhost", "127.0.0.1", "::1"} or url in DOCKER_MCP_URLS):
        verify = True
    else:
        raise ValueError("knowledge MCP outside trusted Docker endpoints or loopback requires TLS")
    headers = {"X-Folio-Workload": os.environ["KNOWLEDGE_SKILL_AKS_TOKEN"]}
    if grant:
        headers["X-Folio-Knowledge-Grant"] = grant
    async with httpx2.AsyncClient(headers=headers, verify=verify, trust_env=False, follow_redirects=False,
                                  timeout=45) as http:
        async with Client(streamable_http_client(url, http_client=http), read_timeout_seconds=45) as client:
            yield client


class KnowledgeConnector:
    def __init__(self):
        self.snapshot = None
        self.checked = 0.0
        self.status = "unchecked"
        self.lock = asyncio.Lock()

    async def discover(self):
        async with self.lock:
            if self.status == "ok" and time.monotonic() - self.checked < 60:
                return self.snapshot
            self.status = "error"
            found = {}
            async with asyncio.timeout(5), _connect() as client:
                cursor = None
                while True:
                    page = await client.list_tools(cursor=cursor)
                    for t in page.tools:
                        full = f"mcp_{NAME}__{t.name}"
                        if (full not in TOOLS or full in found or not t.annotations or not t.annotations.read_only_hint
                                or t.input_schema.get("additionalProperties") is not False
                                or (t.output_schema or {}).get("properties", {}).get("v") != {"const": 1}):
                            raise ValueError("invalid knowledge schema")
                        found[full] = dict(full_name=full, name=t.name, input_schema=t.input_schema,
                                           output_schema=t.output_schema, description=t.description or "")
                    cursor = page.next_cursor
                    if not cursor:
                        break
            if found.keys() != TOOLS.keys():
                raise ValueError("incomplete tool list")
            tools = [found[key] for key in TOOLS]
            revision = hashlib.sha256(json.dumps(tools, sort_keys=True).encode()).hexdigest()
            self.snapshot = {"v": 1, "revision": revision, "tools": tools}
            self.checked, self.status = time.monotonic(), "ok"
            return self.snapshot

    async def refresh(self, service):
        while True:
            try:
                if not service or any(s["name"] == NAME for s in await service.list_servers()):
                    self.status = "conflict"
                else:
                    await self.discover()
            except Exception:
                self.status = "error"
            await asyncio.sleep(60)

    def view(self):
        tools = self.snapshot["tools"] if self.snapshot and time.monotonic() - self.checked <= 300 else []
        return {"server": dict(name=NAME, display_name="Folio 知识库", description="查询范围跟随当前对话的知识库设置",
                               transport="streamable_http", builtin=True, read_only=True, status=self.status,
                               tool_count=len(tools), enabled_tool_count=len(tools)), "tools": tools}

    async def call(self, req, grant):
        name = TOOLS[req.tool]
        trace = {"folio.ai/turn_id": req.turn_id, "folio.ai/call_id": req.call_id}
        async with asyncio.timeout(45), _connect(grant) as client:
            result = await client.call_tool(name, req.arguments, meta=trace)
        data = result.structured_content
        if not isinstance(data, dict) or len(json.dumps(data, ensure_ascii=False).encode()) > 256 * 1024:
            raise ValueError
        if (data.get("v"), data.get("tool"), data.get("turn_id"), data.get("call_id")) != (
            1, name, req.turn_id, req.call_id
        ):
            raise LookupError
        if result.is_error:
            if not data.get("error", {}).get("code"):
                raise ValueError
            return data
        sources = data["sources"]
        keys = {s["key"] for s in sources}
        if len(keys) != len(sources) or "error" in data or data["status"] not in {"ok", "empty", "partial"}:
            raise ValueError
        payload = data["data"]
        for row in [payload, *payload.get("items", []), *payload.get("hits", [])]:
            if not set(row.get("source_keys", [])).issubset(keys):
                raise ValueError
        return data


connector = KnowledgeConnector()
