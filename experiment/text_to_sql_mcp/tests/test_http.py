"""Exercise real HTTP processes using the SDK client, including MCP sessions."""

import asyncio
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager
import os
import socket
import subprocess
import sys
import tempfile
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest

from column_mcp.config import DEFAULT_ALLOWED_HOSTS, DEFAULT_ALLOWED_ORIGINS, PROJECT_ROOT


@asynccontextmanager
async def http_transport(url):
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(10, read=30), follow_redirects=True, trust_env=False,
    ) as client:
        async with streamable_http_client(url, http_client=client) as streams:
            yield streams


@contextmanager
def running_http_server(script):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    env = {name: value for name, value in os.environ.items() if not name.startswith(("DB_", "MCP_"))}
    env.update({
        "DB_HOST": "localhost", "DB_PORT": "5432", "DB_NAME": "", "DB_USER": "", "DB_PASSWORD": "",
        "DB_SCHEMA": "public", "DB_IDENTIFIER_CASE": "lower", "DB_SSLMODE": "prefer",
        "DB_CONNECT_TIMEOUT": "10", "DB_STATEMENT_TIMEOUT_MS": "30000",
        "MCP_HOST": "127.0.0.1", "MCP_PORT": str(port),
        "MCP_ALLOWED_HOSTS": ",".join(DEFAULT_ALLOWED_HOSTS),
        "MCP_ALLOWED_ORIGINS": ",".join(DEFAULT_ALLOWED_ORIGINS),
        "PYTHONPATH": str(PROJECT_ROOT),
    })
    with tempfile.TemporaryFile(mode="w+t") as log:
        process = subprocess.Popen(
            [sys.executable, str(script)], cwd=PROJECT_ROOT, env=env,
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                pytest.fail("HTTP server did not become ready within 20 seconds")
            if process.poll() is not None:
                log.seek(0)
                pytest.fail("HTTP server exited during startup:\n" + log.read())
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


@pytest.fixture(scope="module")
def http_servers():
    with ExitStack() as stack:
        yield {
            "real": stack.enter_context(running_http_server(PROJECT_ROOT / "server.py")),
            "fixture": stack.enter_context(running_http_server(PROJECT_ROOT / "tests/http_fixture_server.py")),
        }


@pytest.mark.anyio
async def test_http_initialization_paginates_tools_and_checks_scope(http_servers):
    async with http_transport(http_servers["real"]) as (read, write, get_session_id):
        async with ClientSession(read, write) as session:
            initialized = await session.initialize()
            assert initialized.serverInfo.name == "PostgreSQL Column Query"
            assert get_session_id()
            page = await session.list_tools()
            names = {tool.name for tool in page.tools}
            assert len(page.tools) == 40 and page.nextCursor
            while page.nextCursor:
                page = await session.list_tools(cursor=page.nextCursor)
                assert names.isdisjoint(tool.name for tool in page.tools)
                names.update(tool.name for tool in page.tools)
            assert sum(name.startswith("get_") and name.endswith("_rows") for name in names) == 97
            assert "execute_readonly_query" not in names
            assert "get_fclt_org_dlc_key_dlc_key" not in names
            response = await session.call_tool("get_fclt_org_dlc_key_rows", {})
            assert response.isError and "DB_NAME" in response.content[0].text
            invalid_scope = await session.call_tool("get_fclt_org_dlc_key_rows", {"allowed_tables": []})
            assert invalid_scope.isError and "요청 범위" in invalid_scope.content[0].text
            invalid_filter = await session.call_tool("get_fclt_org_dlc_key_rows", {
                "filters": [{"column": "UNKNOWN", "value": 1}],
            })
            assert invalid_filter.isError and "컬럼명" in invalid_filter.content[0].text


@pytest.mark.anyio
async def test_http_sorts_complete_rows_without_database_credentials(http_servers):
    async with http_transport(http_servers["real"]) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            rows = [["B", None, "b"], ["A", 2, "first"], ["A", None, "a"], ["A", 3, "highest"],
                    ["A", 2, "second"], ["A", 2, "first"], [None, 4, "last"]]
            result = await session.call_tool("sort_rows", {
                "rows": rows, "order_by": [{"column_index": 0}, {"column_index": 1, "direction": "desc"}],
            })
            assert not result.isError, result.content
            assert result.structuredContent == {"rows": [rows[index] for index in (3, 1, 4, 5, 2, 0, 6)]}

            lower = "10.00000000000000000001"
            higher = "10.00000000000000000002"
            result = await session.call_tool("sort_rows", {
                "rows": [[higher], [2.5], [None], [lower], [2]],
                "order_by": [{"column_index": 0, "value_type": "numeric"}],
            })
            assert not result.isError, result.content
            ordered = result.structuredContent["rows"]
            assert ordered == [[2], [2.5], [lower], [higher], [None]]
            assert [type(row[0]) for row in ordered] == [int, float, str, str, type(None)]

            for rows, expected in [
                ([["2"], ["10"]], [["10"], ["2"]]),
                ([[True], [False]], [[False], [True]]),
                ([[10], [2.5], [None]], [[2.5], [10], [None]]),
                ([], []),
            ]:
                result = await session.call_tool("sort_rows", {"rows": rows, "order_by": [{"column_index": 0}]})
                assert not result.isError, result.content
                assert result.structuredContent == {"rows": expected}


@pytest.mark.anyio
async def test_http_rejects_invalid_sort_inputs(http_servers):
    async with http_transport(http_servers["real"]) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            for invalid in [
                {"rows": [[1], [2, 3]]}, {"rows": [[]]}, {"rows": [[{}]]}, {"rows": [[1], ["2"]]},
                {"order_by": []}, {"order_by": [{"column_index": -1}]}, {"order_by": [{"column_index": True}]},
                {"order_by": [{"column_index": 1}]}, {"order_by": [{"column_index": 0, "direction": "down"}]},
                {"rows": [["NaN"]], "order_by": [{"column_index": 0, "value_type": "numeric"}]},
                {"rows": [[True]], "order_by": [{"column_index": 0, "value_type": "numeric"}]},
            ]:
                arguments = {"rows": [[1], [2]], "order_by": [{"column_index": 0}], **invalid}
                result = await session.call_tool("sort_rows", arguments)
                assert result.isError, invalid


@pytest.mark.anyio
async def test_http_successful_structured_tool_call(http_servers):
    async with http_transport(http_servers["fixture"]) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("get_fclt_org_dlc_key_rows", {
                "columns": ["DLC_KEY"], "filters": [{"column": "DLC_KEY", "value": "selected"}],
            })
            assert not result.isError
            assert result.structuredContent == {
                "columns": ["sample_value"], "rows": [["selected"]], "row_count": 1, "result_id": None,
            }


@pytest.mark.anyio
async def test_http_clients_have_independent_sessions(http_servers):
    async with AsyncExitStack() as stack:
        sessions = []
        session_ids = []
        for _ in range(2):
            read, write, get_session_id = await stack.enter_async_context(http_transport(http_servers["fixture"]))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            sessions.append(session)
            session_ids.append(get_session_id())
        assert all(session_ids) and session_ids[0] != session_ids[1]
        results = await asyncio.gather(*(
            session.call_tool("get_fclt_org_dlc_key_rows", {"filters": [{"column": "DLC_KEY", "value": value}]})
            for session, value in zip(sessions, ("first-client", "second-client"))
        ))
        assert [result.structuredContent["rows"] for result in results] == [[["first-client"]], [["second-client"]]]


@pytest.mark.anyio
@pytest.mark.parametrize("headers,status", [
    ({}, 200),
    ({"Host": "mcp-server:8000"}, 200),
    ({"Host": "untrusted.internal:8000"}, 421),
    ({"Origin": "http://localhost:3000"}, 200),
    ({"Origin": "http://127.0.0.1:3000"}, 200),
    ({"Origin": "https://untrusted.internal"}, 403),
    ({"Host": "mcp-server:8000", "Origin": "https://untrusted.internal"}, 403),
])
async def test_http_host_and_origin_validation(http_servers, headers, status):
    headers = {"Accept": "application/json, text/event-stream", **headers}
    async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
        response = await client.post(http_servers["fixture"], headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        })
        assert response.status_code == status
        if status == 200:
            await client.delete(http_servers["fixture"], headers={
                **headers, "Mcp-Session-Id": response.headers["Mcp-Session-Id"],
            })
