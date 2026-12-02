"""A subprocess fixture exercising Streamable HTTP with a fake DB."""

from column_mcp.config import Settings
from column_mcp.results import QueryRows
from column_mcp.server import create_server


class FixtureDatabase:
    settings = Settings.from_env()

    async def query_result(self, statement, params, store, *, raw=False):
        return QueryRows(columns=["sample_value"], rows=[[params[0]]], row_count=1)


if __name__ == "__main__":
    create_server(database=FixtureDatabase()).run(transport="streamable-http")
