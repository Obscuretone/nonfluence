"""Serve scoped Nonfluence MCP over a Unix socket behind the HTTPS proxy."""

import argparse
import os
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import Router

from .mcp_server import make_server
from .mcp_tokens import load_tokens, token_scope
from .nira_hq import ReadOnlyNiraHQ
from .references import nira_hq_url
from .storage import open_store


def make_app(read_store, write_store, credentials, host, *, nira_hq=None):
    read_app = make_server(read_store, None, nira_hq=nira_hq, http_host=host).streamable_http_app()
    write_app = make_server(write_store, None, nira_hq=nira_hq, http_host=host).streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app):
        load_tokens(credentials)
        async with read_app.router.lifespan_context(read_app), write_app.router.lifespan_context(write_app):
            yield

    lifecycle = Router(lifespan=lifespan)

    async def app(scope, receive, send):
        if scope["type"] != "http":
            await lifecycle(scope, receive, send)
            return
        if scope["path"] != "/mcp/":
            await JSONResponse({"error": "Not found"}, status_code=404)(scope, receive, send)
            return

        headers = Headers(scope=scope)
        authorization = headers.getlist("authorization")
        try:
            permission = token_scope(credentials, authorization[0]) if len(authorization) == 1 else None
        except (OSError, ValueError):
            await JSONResponse({"error": "MCP credentials unavailable"}, status_code=503)(scope, receive, send)
            return
        if permission is None:
            response = JSONResponse(
                {"error": "Provide a valid bearer token"}, status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="Nonfluence"', "Cache-Control": "no-store"},
            )
            await response(scope, receive, send)
            return

        async def send_private(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], (b"cache-control", b"no-store")]
            await send(message)

        target = write_app if permission == "write" else read_app
        await target(scope, receive, send_private)

    return app


def main():
    parser = argparse.ArgumentParser()
    storage = parser.add_mutually_exclusive_group(required=True)
    storage.add_argument("--db", type=Path)
    storage.add_argument("--mariadb-config", type=Path)
    parser.add_argument("--space", default="personal")
    parser.add_argument("--host", required=True)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--credentials", required=True, type=Path)
    parser.add_argument("--nira-hq-token-file", type=Path)
    parser.add_argument("--nira-hq-url", default=os.environ.get("NONFLUENCE_NIRA_HQ_URL"))
    args = parser.parse_args()
    base_url = nira_hq_url(args.nira_hq_url)
    read_store = open_store(args.db, args.mariadb_config, args.space, nira_url=base_url)
    write_store = open_store(args.db, args.mariadb_config, args.space, write=True, nira_url=base_url)
    nira_hq = ReadOnlyNiraHQ(args.nira_hq_token_file, base_url) if args.nira_hq_token_file else None
    app = make_app(read_store, write_store, args.credentials, args.host, nira_hq=nira_hq)
    uvicorn.run(app, uds=str(args.socket), access_log=False, proxy_headers=False, workers=1)


if __name__ == "__main__":
    main()
