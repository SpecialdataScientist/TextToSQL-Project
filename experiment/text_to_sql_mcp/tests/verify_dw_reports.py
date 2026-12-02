"""Verify every report on the independently loaded DW, without invoking an LLM."""

import argparse
import asyncio
import json
import logging
from pathlib import Path
import sys

import httpx
import psycopg
from psycopg import sql

from column_mcp.config import Settings
from column_mcp.server import create_server


PROJECT = Path(__file__).resolve().parents[2]
CASES = Path(__file__).with_name("report_cases.json")
BENCHMARK = PROJECT / "text_to_sql_agent/tests/test_doc/mcp_based_gen_sql_test.json"
REFERENCE = PROJECT / "text_to_sql_db/tests/test_doc/get_gold_answer.json"
sys.path.insert(0, str(PROJECT / "text_to_sql_agent/tests/scripts"))
from compare_answers import compare


async def verify(ids: set[str]):
    manifest = json.loads(CASES.read_text(encoding="utf-8"))
    questions = json.loads(BENCHMARK.read_text(encoding="utf-8"))
    assert set(manifest) == {case["id"] for case in questions}
    settings = Settings.from_env()
    server = create_server(settings)
    reference = {case["id"]: case["sql"] for case in json.loads(REFERENCE.read_text(encoding="utf-8"))}
    tools = {tool.name for tool in await server.list_tools()}
    assert sum(tool.startswith("get_") and tool.endswith("_rows") for tool in tools) == 97
    assert {case["tool"] for case in manifest.values()} <= tools
    limit = asyncio.Semaphore(4)

    async def run(case, client):
        case_id = case["id"]
        spec = manifest[case_id]
        async with limit:
            try:
                _, data = await server.call_tool(spec["tool"], {
                    "criteria": spec["criteria"], "allowed_tables": spec["table_name"],
                })
                rows = data["rows"]
                if data["result_id"]:
                    async with client.stream("GET", f"/results/{data['result_id']}") as response:
                        response.raise_for_status()
                        rows = [json.loads(line) async for line in response.aiter_lines()]
                    assert data["rows"] == rows[:len(data["rows"])]
                    assert len(data["rows"]) <= 200
                assert data["row_count"] == len(rows)
                async with await psycopg.AsyncConnection.connect(**settings.connection_kwargs()) as connection:
                    await connection.set_read_only(True)
                    await connection.execute(sql.SQL("SET LOCAL search_path = {}, pg_catalog").format(sql.Identifier(settings.schema)))
                    expected = await (await connection.execute(reference[case_id])).fetchall()
                return case_id, compare(rows, expected), bool(compare(rows, case["answer"]))
            except Exception as exc:
                return case_id, str(exc), False

    selected = [case for case in questions if not ids or case["id"] in ids]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.streamable_http_app()),
                                 base_url="http://mcp.test") as client:
        outcomes = await asyncio.gather(*(run(case, client) for case in selected))
    failures = [(case, reason) for case, reason, _ in outcomes if reason is not None]
    for case, reason in failures:
        print(f"{case}: {reason}")
    print(f"{len(outcomes) - len(failures)}/{len(outcomes)} cases match the reference SQL on this DW")
    snapshot_drifts = [case for case, reason, drift in outcomes if drift and reason is None]
    if snapshot_drifts:
        print("Stored-answer differences despite reference SQL match: " + ", ".join(snapshot_drifts))
    return bool(failures)


if __name__ == "__main__":
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser()
    parser.add_argument("ids", nargs="*")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(verify(set(args.ids))))
