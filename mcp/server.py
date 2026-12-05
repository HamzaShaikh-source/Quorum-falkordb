# Copyright (c) 2026 Aaditya Arunpal, Hamza Shaikh, and Janani S. All Rights Reserved.
# SPDX-License-Identifier: AGPL-3.0-only
# Dual-licensed under GNU AGPLv3 and Commercial License (see COMMERCIAL_LICENSE.md).

import sys
import os
import asyncio
import logging

os.environ.setdefault("QUORUM_STANDALONE_MCP", "1")
backend_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if backend_path not in sys.path:
    sys.path.insert(0, backend_path)

from mcp.server.mcpserver import MCPServer
from app.config import settings
from app.mcp_embed import active_tools
from app.services import mcp_tools

logger = logging.getLogger("quorum.mcp_standalone")
mcp_server = MCPServer("quorum")

for _tool_name in active_tools():
    _fn = getattr(mcp_tools, _tool_name, None)
    if _fn is not None:
        mcp_server.tool()(mcp_tools.guarded(_fn))


def main():
    import argparse
    import uvicorn

    if settings.PERSISTENCE == "falkordb":
        logger.error(
            "Standalone mcp/server.py cannot run with QUORUM_PERSISTENCE=falkordb. "
            "Use QUORUM_EMBED_MCP=1 on the API server and connect stdio clients via mcp/bridge.py."
        )
        sys.exit(2)

    parser = argparse.ArgumentParser(description="Quorum Standalone MCP Server")
    parser.add_argument("--stdio", action="store_true", help="Run in stdio mode")
    parser.add_argument("--port", type=int, default=8001, help="Port for streamable HTTP transport (default: 8001)")
    parser.add_argument("--host", type=str, default="0.0.0.0", help="Host for streamable HTTP transport")
    args = parser.parse_args()

    if args.stdio:
        asyncio.run(mcp_server.run_stdio_async())
    else:
        from starlette.applications import Starlette
        import contextlib

        stream_app = mcp_server.streamable_http_app()
        sse_app = mcp_server.sse_app()

        @contextlib.asynccontextmanager
        async def lifespan(app):
            async with stream_app.router.lifespan_context(app):
                async with sse_app.router.lifespan_context(app):
                    yield

        app = Starlette(
            routes=[*stream_app.routes, *sse_app.routes],
            lifespan=lifespan,
        )
        uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
