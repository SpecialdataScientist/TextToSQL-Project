from mcp.server.fastmcp.exceptions import ToolError
import pytest

from column_mcp.config import Settings
from column_mcp.results import QueryRows
from column_mcp.server import create_server


class RecordingDatabase:
    def __init__(self):
        self.settings = Settings()
        self.calls = []

    async def query_result(self, statement, params, store, *, raw=False):
        self.calls.append((statement, params, raw))
        return QueryRows(columns=["sample"], rows=[["value"]], row_count=1)


@pytest.mark.anyio
async def test_registration_schemas_and_correct_table_binding(catalog):
    database = RecordingDatabase()
    server = create_server(Settings(), catalog=catalog, database=database)
    all_tools = await server.list_tools()
    row_tools = {tool.name: tool for tool in all_tools if tool.name.startswith("get_")}
    assert len(row_tools) == 97
    assert all(tool.annotations.readOnlyHint for tool in all_tools)
    assert "execute_readonly_query" not in {tool.name for tool in all_tools}
    name = "get_fclt_org_dlc_key_rows"
    assert row_tools[name].description.startswith("Tables: FCLT_ORG_DLC_KEY\n")
    await server.call_tool(name, {
        "columns": ["DLC_KEY"], "filters": [{"column": "FCLT_ORGANIZATION_KEY", "value": "ORG1"}],
        "order_by": [{"column": "DLC_KEY", "direction": "desc"}], "limit": 3, "offset": 2,
    })
    statement, params, raw = database.calls[0]
    assert statement.as_string() == (
        'SELECT "dlc_key" FROM ONLY "public"."fclt_org_dlc_key" WHERE "fclt_organization_key" = %s'
        ' ORDER BY "dlc_key" DESC NULLS LAST, ctid LIMIT %s OFFSET %s'
    )
    assert params == ["ORG1", 3, 2] and not raw


@pytest.mark.anyio
@pytest.mark.parametrize("arguments", [
    {"limit": 0}, {"limit": "5"}, {"limit": True}, {"offset": -1}, {"allowed_tables": []},
    {"columns": ["UNKNOWN"]}, {"filters": [{"column": "DLC_KEY", "operator": "in", "value": "A"}]},
])
async def test_mcp_input_validation(catalog, arguments):
    database = RecordingDatabase()
    server = create_server(Settings(), catalog=catalog[:1], database=database)
    with pytest.raises(ToolError):
        await server.call_tool("get_fclt_org_dlc_key_rows", arguments)
    assert database.calls == []


@pytest.mark.anyio
async def test_report_parameters_are_bound_and_all_tables_are_checked(catalog):
    import json
    from pathlib import Path

    manifest = json.loads(Path(__file__).with_name("report_cases.json").read_text())
    case = manifest["dw_4"]
    database = RecordingDatabase()
    server = create_server(Settings(), catalog=catalog, database=database)
    with pytest.raises(ToolError, match="요청 범위"):
        await server.call_tool(case["tool"], {"criteria": case["criteria"], "allowed_tables": case["table_name"][:-1]})
    assert not database.calls
    criteria = {**case["criteria"], "department_name": "Biology"}
    await server.call_tool(case["tool"], {"criteria": criteria, "allowed_tables": case["table_name"]})
    statement, params, raw = database.calls[0]
    assert raw and "Biology" in params and "Biology" not in statement


def test_http_configuration_and_transport_security(catalog):
    settings = Settings(
        mcp_host="0.0.0.0", mcp_port=9000,
        mcp_allowed_hosts=("service.internal:9000",),
        mcp_allowed_origins=("https://llm.internal",),
    )
    server = create_server(settings, catalog=catalog[:1], database=RecordingDatabase())
    assert server.settings.host == "0.0.0.0"
    assert server.settings.port == 9000
    assert server.settings.streamable_http_path == "/mcp"
    assert server.settings.transport_security.enable_dns_rebinding_protection
    assert server.settings.transport_security.allowed_hosts == ["service.internal:9000"]
    assert server.settings.transport_security.allowed_origins == ["https://llm.internal"]


def test_entrypoint_runs_streamable_http(monkeypatch):
    from unittest.mock import Mock
    import column_mcp.server as module

    server = Mock()
    monkeypatch.setattr(module, "create_server", Mock(return_value=server))
    module.main()
    server.run.assert_called_once_with(transport="streamable-http")
