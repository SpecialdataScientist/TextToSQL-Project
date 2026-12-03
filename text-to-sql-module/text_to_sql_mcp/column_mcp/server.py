"""Register bounded table and business queries on the MCP server."""

import logging

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ListToolsRequest, ListToolsResult, ToolAnnotations

from .business_tools import register_business_tools
from .catalog import Table, load_catalog
from .config import Settings
from .database import Database
from .results import ResultStore
from .row_sort import sort_rows


def create_server(
    settings: Settings | None = None,
    *,
    catalog: tuple[Table, ...] | None = None,
    database: Database | None = None,
) -> FastMCP:
    tables = catalog if catalog is not None else load_catalog()
    config = settings if settings is not None else Settings.from_env()
    db = database if database is not None else Database(config)
    store = ResultStore()
    server = FastMCP(
        "PostgreSQL Column Query",
        host=config.mcp_host,
        port=config.mcp_port,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(config.mcp_allowed_hosts),
            allowed_origins=list(config.mcp_allowed_origins),
        ),
        instructions="조회 목적에 맞는 업무 도구나 테이블 행 조회 도구를 골라 인자를 전달합니다.",
    )
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    register_business_tools(server, db, tables, store, read_only)
    server.add_tool(
        sort_rows, description="전달받은 행을 열 기준으로 정렬합니다.",
        annotations=read_only, structured_output=True,
    )
    server.custom_route("/results/{result_id}", methods=["GET"])(store.download)

    @server._mcp_server.list_tools()
    async def list_page(request: ListToolsRequest) -> ListToolsResult:
        tools = await server.list_tools()
        cursor = request.params.cursor if request and request.params else None
        start = int(cursor) if cursor else 0
        if request is None:
            return ListToolsResult(tools=tools)
        end = start + 40
        return ListToolsResult(tools=tools[start:end], nextCursor=str(end) if end < len(tools) else None)

    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    create_server().run(transport="streamable-http")
