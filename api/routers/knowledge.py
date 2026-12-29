"""Internal adapter. Never accepts a user bearer or an arbitrary MCP endpoint."""
import os
import secrets
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field

from knowledge_connector import TOOLS, configured, connector


class Call(BaseModel):
    model_config = ConfigDict(extra="forbid")
    v: Literal[1]
    turn_id: str = Field(min_length=1, max_length=128)
    call_id: str = Field(min_length=1, max_length=128)
    tool: str
    arguments: dict


def _agent(request: Request):
    token = os.getenv("KNOWLEDGE_AGENT_SKILL_TOKEN")
    if (not token or "authorization" in request.headers or
            not secrets.compare_digest(token.encode(), request.headers.get("X-Folio-Workload", "").encode())):
        raise HTTPException(403, "FORBIDDEN")
    if not configured() or connector.status == "conflict":
        raise HTTPException(409, "REVISION_MISMATCH")


router = APIRouter(prefix="/internal/knowledge/v1", dependencies=[Depends(_agent)])


@router.get("/tools")
async def tools():
    if connector.status == "unchecked":
        raise HTTPException(503, "GATEWAY_UNAVAILABLE")
    try:
        return await connector.discover()
    except ValueError:
        raise HTTPException(409, "REVISION_MISMATCH") from None
    except Exception:
        raise HTTPException(503, "AKS_UNAVAILABLE") from None


_STATUS = {"SCOPE_DENIED": 403, "FORBIDDEN": 403, "GRANT_EXPIRED": 401, "UNAUTHENTICATED": 401,
           "TARGET_UNAVAILABLE": 404, "INVALID_ARGUMENT": 422, "RESULT_TOO_LARGE": 413,
           "RESULT_MISMATCH": 409, "BUDGET_EXHAUSTED": 429, "AKS_UNAVAILABLE": 503,
           "INVALID_RESULT": 502, "TIMEOUT": 504}


@router.post("/call")
async def call(req: Call, request: Request):
    grant = request.headers.get("X-Folio-Knowledge-Grant")
    if not grant:
        raise HTTPException(403, "FORBIDDEN")
    if req.tool not in TOOLS:
        raise HTTPException(422, "INVALID_ARGUMENT")
    if connector.status != "ok" or not connector.snapshot:
        raise HTTPException(409, "REVISION_MISMATCH")
    started = time.monotonic()
    try:
        data = await connector.call(req, grant)
        code = data.get("error", {}).get("code")
    except TimeoutError:
        code = "TIMEOUT"
    except LookupError:
        code = "RESULT_MISMATCH"
    except (ValueError, TypeError):
        code = "INVALID_RESULT"
    except Exception:
        code = "AKS_UNAVAILABLE"
    logger.info("[audit] knowledge tool={} outcome={} elapsed_ms={}", TOOLS[req.tool],
                code or "ok", round((time.monotonic() - started) * 1000))
    if code:
        code = code if code in _STATUS else "INVALID_RESULT"
        return JSONResponse({"v": 1, "turn_id": req.turn_id, "call_id": req.call_id,
                             "error": {"code": code, "message": code}}, status_code=_STATUS[code])
    return JSONResponse(data, headers={"Cache-Control": "no-store"})
