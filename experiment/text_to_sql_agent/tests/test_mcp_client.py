from contextlib import asynccontextmanager
from types import SimpleNamespace

from mcp.types import Tool
import pytest

from agent_server import mcp_client
from agent_server.config import Settings
from agent_server.errors import AgentError, ToolInputError
from agent_server.mcp_client import McpGateway, connect_mcp
from agent_server.schemas import CallArguments, SearchArguments


@pytest.mark.anyio
async def test_real_paginated_catalog_search_and_last_page_call(mcp_url):
    async with connect_mcp(Settings(mcp_url=mcp_url)) as gateway:
        assert len(gateway.tools) == 165
        first = gateway.search(SearchArguments(query="sample", limit=2))
        assert [tool["name"] for tool in first["tools"]] == ["get_sample_000", "get_sample_001"]
        assert first["total_matches"] == 160
        assert first["has_more"] and first["next_offset"] == 2
        second = gateway.search(SearchArguments(query="SAMPLE", limit=2, offset=2))
        assert [tool["name"] for tool in second["tools"]] == ["get_sample_002", "get_sample_003"]
        empty = gateway.search(SearchArguments(query="아무것도일치하지않음"))
        assert empty == {"tools": [], "total_matches": 0, "has_more": False, "next_offset": None}
        assert gateway.search(SearchArguments(query=""))["total_matches"] == 165
        assert gateway.search(SearchArguments(query="DLC"))["tools"][0]["name"] == "get_fclt_org_dlc_key_dlc_key"
        result, is_error = await gateway.call(CallArguments(name="get_z_page_last", arguments={"value": "last-page"}))
        assert not is_error
        assert result["content"][0]["text"] == "last-page"


@pytest.mark.anyio
@pytest.mark.parametrize("table_names,allows_enrollment", [
    (None, True), (["TIP_DETAIL", "TIP_SUBJECT_OFFERED"], True),
    (["TIP_SUBJECT_OFFERED"], False), (["TIP_DETAIL"], False), ([], False),
])
async def test_enrollment_search_and_call_scope_excludes_calculation_tools(mcp_url, table_names, allows_enrollment):
    async with connect_mcp(Settings(mcp_url=mcp_url), table_names=table_names) as gateway:
        sorter = gateway.search(SearchArguments(query="sort_rows"))
        assert [tool["name"] for tool in sorter["tools"]] == ["sort_rows"]
        for name, arguments in [
            ("calculate_numbers", {"operation": "add", "values": [2, 3]}),
            ("average_subject_enrollment_range", {"department_names": ["Biology"]}),
        ]:
            assert gateway.search(SearchArguments(query=name))["total_matches"] == 0
            with pytest.raises(ToolInputError):
                await gateway.call(CallArguments(name=name, arguments=arguments))

        enrollment = "get_subject_enrollment_with_materials"
        assert gateway.search(SearchArguments(query=enrollment))["total_matches"] == int(allows_enrollment)
        arguments = CallArguments(name=enrollment, arguments={"department_names": ["Biology"]})
        if allows_enrollment:
            result, is_error = await gateway.call(arguments)
            assert not is_error
            assert result["structuredContent"] == {
                "rows": [["Biology", "B1", 3], ["Biology", "B1", 7]], "returned_count": 2, "has_more": False,
            }
        else:
            with pytest.raises(ToolInputError):
                await gateway.call(arguments)


@pytest.mark.anyio
async def test_schema_rejection_never_calls_mcp():
    class NeverCalled:
        async def call_tool(self, *_args):
            pytest.fail("invalid input must not be forwarded")

    gateway = McpGateway(NeverCalled(), [Tool(
        name="registered", inputSchema={"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1}},
                                      "additionalProperties": False},
    )])
    for name, arguments in [("unknown", {}), ("registered", {"limit": "1"}), ("registered", {"limit": 0})]:
        with pytest.raises(ToolInputError):
            await gateway.call(CallArguments(name=name, arguments=arguments))


@pytest.mark.anyio
async def test_repeated_cursor_is_rejected(monkeypatch):
    class FakeSession:
        def __init__(self, *_args, **_kwargs):
            self.cursors = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def initialize(self):
            return None

        async def list_tools(self, cursor=None):
            self.cursors.append(cursor)
            return SimpleNamespace(tools=[], nextCursor="repeat")

    @asynccontextmanager
    async def fake_transport(*_args, **_kwargs):
        yield (None, None, None)

    monkeypatch.setattr(mcp_client, "ClientSession", FakeSession)
    monkeypatch.setattr(mcp_client, "streamable_http_client", fake_transport)
    with pytest.raises(AgentError, match="커서"):
        async with connect_mcp(Settings()):
            pytest.fail("repeated cursors must fail during listing")
