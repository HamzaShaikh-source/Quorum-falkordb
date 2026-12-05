import logging
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app import db
from app.config import settings
from app.observability import get_issues

router = APIRouter()
logger = logging.getLogger("quorum.health")


@router.get("/health")
def health():
    """No auth. The console polls this to decide between the product and the 'FalkorDB is not set up' screen."""
    payload = db.health_payload()
    payload["contract_version"] = settings.CONTRACT_VERSION
    payload["env"] = settings.ENV
    payload["demo"] = settings.DEMO
    payload["warnings"] = []
    if settings.PERSISTENCE == "memory":
        payload["warnings"].append("PERSISTENCE=memory: data is lost on restart. For tests only.")
    if settings.ENV == "production" and settings.dynamic_tokens_allowed():
        payload["warnings"].append("Dynamic tokens are enabled in production. Set QUORUM_ALLOW_DYNAMIC_TOKENS=false.")
    if settings.ENV == "production" and not settings.DEMO_TOKENS:
        payload["warnings"].append("No API tokens are configured (QUORUM_TOKENS_JSON is empty): every authenticated request will be refused.")
    if settings.ENV == "production" and not settings.mcp_header_required():
        payload["warnings"].append("MCP Authorization header requirement is disabled in production.")
    payload["warnings"].extend(get_issues())
    if payload["status"] != "ok":
        logger.warning("Health check blocked: %s", payload["falkordb"].get("error"))
    return JSONResponse(payload, status_code=200 if payload["status"] == "ok" else 503)
