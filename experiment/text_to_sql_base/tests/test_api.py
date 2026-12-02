from itertools import islice
import json
import os
from time import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from base_server.api import create_app
from base_server import results


REQUEST = {"query": "DLC 키를 보여줘", "table_name": ["FCLT_ORG_DLC_KEY"]}
SELECT = "SELECT dlc_key FROM fclt_org_dlc_key ORDER BY dlc_key"


class Cursor:
    description = [SimpleNamespace(name="dlc_key")]

    def __init__(self, rows):
        self.rows = iter(rows)

    async def fetchmany(self, limit):
        return list(islice(self.rows, limit))


class DatabaseStub:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []
        self.store = None

    async def execute(self, query, store):
        self.statements.append(query)
        self.store = store
        return await store.collect(Cursor(self.rows))


def test_agent_request_shape_and_query_pipeline(settings, scripted_llm):
    database = DatabaseStub([("DLC01",), ("DLC01",), ("DLC02",)])
    llm = scripted_llm([json.dumps({"sql": SELECT}), "DLC01, DLC01, DLC02가 조회됐습니다."])
    history = [{"role": "user", "content": f"이전 질문 {index}"} for index in range(4)]
    with TestClient(create_app(settings, llm_client_factory=llm, database=database)) as client:
        response = client.post("/base/chat", json={**REQUEST, "provider": "local", "history": history})
        assert client.get("/health").json() == {"status": "ok"}
        schema = client.get("/openapi.json").json()["components"]["schemas"]["ChatRequest"]
        assert set(schema["properties"]) == {"query", "history", "provider", "table_name"}

    body = response.json()
    assert response.status_code == 200, body
    assert set(body) == {"status", "msg", "meta_data", "elapsed_time", "data"}
    assert body["status"] == "success" and body["elapsed_time"] > 0
    assert body["data"] == {"rows": [["DLC01"], ["DLC01"], ["DLC02"]], "generated_sql": SELECT,
                            "answer": "DLC01, DLC01, DLC02가 조회됐습니다."}
    meta = body["meta_data"][0]
    assert meta["llm_calls"] == 2 and meta["question_token"] == 22 and meta["answer_token"] == 8
    assert meta["model_name"] == "test-model" and meta["columns"] == ["dlc_key"] and meta["row_count"] == 3
    sql_messages = llm.calls[0]["messages"]
    assert sql_messages[1:-1] == history[-3:]
    sql_input = json.loads(sql_messages[-1]["content"])
    assert sql_input["tables"][0]["table_name"] == "FCLT_ORG_DLC_KEY"
    assert len(sql_input["tables"]) == 1
    assert "CREATE TABLE FCLT_ORG_DLC_KEY" in sql_input["tables"][0]["schema"]
    assert database.statements[0].tables == ("fclt_org_dlc_key",)
    assert "ONLY public.fclt_org_dlc_key" in database.statements[0].sql
    answer_input = json.loads(llm.calls[1]["messages"][-1]["content"])
    assert answer_input["rows"] == body["data"]["rows"] and answer_input["is_preview"] is False


def test_omitted_scope_and_zero_rows(settings, scripted_llm):
    database = DatabaseStub([])
    llm = scripted_llm([json.dumps({"sql": SELECT})])
    with TestClient(create_app(settings, llm_client_factory=llm, database=database)) as client:
        response = client.post("/base/chat", json={"query": REQUEST["query"]})
    body = response.json()
    assert response.status_code == 200, body
    assert body["data"] == {"rows": [], "generated_sql": SELECT, "answer": "조회 결과가 0건입니다."}
    assert body["meta_data"][0]["row_count"] == 0
    assert len(llm.calls) == 1
    assert len(json.loads(llm.calls[0]["messages"][-1]["content"])["tables"]) == 97


@pytest.mark.parametrize("change", [
    {"table_name": []}, {"table_name": ["UNKNOWN"]}, {"provider": "other"}, {"expand_table_scope_on_limit": True},
])
def test_rejects_invalid_requests_before_llm(settings, scripted_llm, change):
    llm = scripted_llm([])
    with TestClient(create_app(settings, llm_client_factory=llm)) as client:
        response = client.post("/base/chat", json={**REQUEST, **change})
    assert response.status_code == 422
    assert response.json()["data"] is None
    assert not llm.calls


@pytest.mark.parametrize("statement", [
    "DELETE FROM fclt_org_dlc_key",
    "WITH w AS (DELETE FROM fclt_org_dlc_key RETURNING *) SELECT * FROM w",
    "SELECT * FROM tip_detail",
    "SELECT * FROM pg_catalog.pg_class",
    "SELECT * FROM fclt_org_dlc_key FOR UPDATE",
    "SELECT * FROM fclt_org_dlc_key; SELECT * FROM fclt_org_dlc_key",
    "SELECT dlc_key FROM fclt_org_dlc_key WHERE dlc_key = $1",
    "SELECT random() FROM fclt_org_dlc_key",
])
def test_unsupported_sql_never_reaches_database(settings, scripted_llm, statement):
    database = DatabaseStub([])
    llm = scripted_llm([json.dumps({"sql": statement})])
    with TestClient(create_app(settings, llm_client_factory=llm, database=database)) as client:
        response = client.post("/base/chat", json=REQUEST)
    assert response.status_code == 502
    assert response.json()["data"] is None
    assert not database.statements
    assert len(llm.calls) == 1


@pytest.mark.parametrize("content,code", [("invalid JSON", 502), ('{"sql":null}', 422)])
def test_generation_errors(settings, scripted_llm, content, code):
    database = DatabaseStub([])
    with TestClient(create_app(settings, llm_client_factory=scripted_llm([content]), database=database)) as client:
        response = client.post("/base/chat", json=REQUEST)
    assert response.status_code == code and not database.statements


@pytest.mark.parametrize("row_limit,byte_limit", [(2, 128 * 1024), (200, 12)])
def test_preview_download_preserves_order_and_duplicates(settings, scripted_llm, monkeypatch, row_limit, byte_limit):
    monkeypatch.setattr(results, "PREVIEW_ROWS", row_limit)
    monkeypatch.setattr(results, "PREVIEW_BYTES", byte_limit)
    llm = scripted_llm([json.dumps({"sql": SELECT}), "미리보기에는 A가 있습니다."])
    original = [("A",), ("A",), ("B",), ("C",)]
    database = DatabaseStub(original)
    with TestClient(create_app(settings, llm_client_factory=llm, database=database)) as client:
        response = client.post("/base/chat", json=REQUEST)
        assert response.status_code == 200, response.json()
        body = response.json()
        meta = body["meta_data"][0]
        assert body["data"]["rows"] == [["A"], ["A"]]
        assert "전체 4행 중 2행" in body["data"]["answer"]
        assert meta["row_count"] == 4
        download = client.get(meta["download_url"])
        assert download.status_code == 200
        assert download.headers["content-type"] == "application/x-ndjson"
        assert [json.loads(line) for line in download.text.splitlines()] == [list(row) for row in original]
        stored = next(database.store.path.glob("*.ndjson"))
        expired_at = time() - results.RESULT_TTL_SECONDS - 1
        os.utime(stored, (expired_at, expired_at))
        assert client.get(meta["download_url"]).status_code == 404
    assert json.loads(llm.calls[1]["messages"][-1]["content"])["is_preview"] is True


def test_answer_failure_discards_export(settings, scripted_llm, monkeypatch):
    monkeypatch.setattr(results, "PREVIEW_ROWS", 1)
    database = DatabaseStub([("A",), ("B",)])
    llm = scripted_llm([json.dumps({"sql": SELECT}), RuntimeError("secret upstream information")])
    with TestClient(create_app(settings, llm_client_factory=llm, database=database)) as client:
        response = client.post("/base/chat", json=REQUEST)
        assert not list(database.store.path.iterdir())
    assert response.status_code == 502
    assert "secret" not in response.text and response.json()["data"] is None


def test_request_timeout(settings, scripted_llm):
    settings = settings.model_copy(update={"request_timeout_seconds": 0.01})
    llm = scripted_llm([], delay=1)
    with TestClient(create_app(settings, llm_client_factory=llm)) as client:
        response = client.post("/base/chat", json=REQUEST)
    assert response.status_code == 504 and response.json()["data"] is None
