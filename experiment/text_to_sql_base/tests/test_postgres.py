"""Exercise the API against a disposable schema and login in TEST_DATABASE_URL."""

import json
import os
from uuid import uuid4

from fastapi.testclient import TestClient
import psycopg
from psycopg import sql
import pytest

from base_server.api import create_app


pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL is not configured")


@pytest.fixture(scope="module")
def postgres():
    suffix = uuid4().hex
    schema = f"base_test_{suffix}"
    username = f"base_reader_{suffix}"
    password = uuid4().hex
    schema_id, reader = sql.Identifier(schema), sql.Identifier(username)
    connection_string = os.environ["TEST_DATABASE_URL"]
    with psycopg.connect(connection_string, autocommit=True) as owner:
        owner.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(reader, sql.Literal(password)))
        try:
            owner.execute(sql.SQL("CREATE SCHEMA {}").format(schema_id))
            try:
                dlc = sql.Identifier(schema, "fclt_org_dlc_key")
                offered = sql.Identifier(schema, "tip_subject_offered")
                detail = sql.Identifier(schema, "tip_detail")
                upper = sql.Identifier(schema, "FCLT_ORG_DLC_KEY")
                owner.execute(sql.SQL("CREATE TABLE {} (fclt_organization_key text, dlc_key text)").format(dlc))
                owner.execute(sql.SQL("INSERT INTO {} SELECT 'ORG', lpad((i / 2)::text, 3, '0') "
                                      "FROM generate_series(0, 224) AS i").format(dlc))
                owner.execute(sql.SQL('CREATE TABLE {} ("DLC_KEY" text)').format(upper))
                owner.execute(sql.SQL("INSERT INTO {} VALUES ('UPPER')").format(upper))
                owner.execute(sql.SQL("CREATE TABLE {} (subject_id text, num_enrolled_students numeric)").format(offered))
                owner.execute(sql.SQL("CREATE TABLE {} (subject_id text, isbn text)").format(detail))
                owner.execute(sql.SQL("INSERT INTO {} VALUES ('C1', 10.25), ('C1', 20.25), ('C2', 3), ('C3', 9)").format(offered))
                owner.execute(sql.SQL("INSERT INTO {} VALUES ('C1', '100'), ('C2', NULL), ('C3', '200')").format(detail))
                owner.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema_id, reader))
                owner.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(schema_id, reader))
                yield {
                    "db_host": owner.info.host, "db_port": owner.info.port, "db_name": owner.info.dbname,
                    "db_user": username, "db_password": password, "db_schema": schema,
                }
            finally:
                owner.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema_id))
        finally:
            owner.execute(sql.SQL("DROP ROLE {}").format(reader))


def test_postgres_join_cte_and_window(settings, postgres, scripted_llm):
    statement = """WITH joined AS (
                     SELECT offered.subject_id, sum(offered.num_enrolled_students) AS total
                     FROM tip_subject_offered AS offered
                     JOIN tip_detail AS detail USING (subject_id)
                     WHERE ascii(detail.isbn) > 0 AND offered.num_enrolled_students BETWEEN 5 AND 100
                     GROUP BY offered.subject_id)
                   SELECT subject_id, total, row_number() OVER (ORDER BY total DESC) AS position
                   FROM joined ORDER BY position"""
    llm = scripted_llm([json.dumps({"sql": statement}), "자료가 있는 과목 중 C1의 등록 인원 합계가 가장 높습니다."])
    with TestClient(create_app(settings.model_copy(update=postgres), llm_client_factory=llm)) as client:
        response = client.post("/base/chat", json={"query": "자료가 있는 과목의 등록 인원을 비교해줘",
                                                   "table_name": ["TIP_SUBJECT_OFFERED", "TIP_DETAIL"]})
    body = response.json()
    assert response.status_code == 200, body
    assert body["data"]["rows"] == [["C1", "30.50", 1], ["C3", "9", 2]]
    assert body["meta_data"][0]["columns"] == ["subject_id", "total", "position"]


def test_full_postgres_file(settings, postgres, scripted_llm):
    llm = scripted_llm([json.dumps({"sql": "SELECT dlc_key FROM fclt_org_dlc_key ORDER BY dlc_key"}), "조회했습니다."])
    with TestClient(create_app(settings.model_copy(update=postgres), llm_client_factory=llm)) as client:
        response = client.post("/base/chat", json={"query": "DLC 키를 정렬해줘", "table_name": ["FCLT_ORG_DLC_KEY"]})
        assert response.status_code == 200, response.json()
        body = response.json()
        meta = body["meta_data"][0]
        assert meta["row_count"] == 225
        downloaded = client.get(meta["download_url"])
    rows = [[f"{index // 2:03}"] for index in range(225)]
    assert body["data"]["rows"] == rows[:200]
    assert downloaded.status_code == 200
    assert [json.loads(line) for line in downloaded.text.splitlines()] == rows


def test_quoted_identifiers(settings, postgres, scripted_llm):
    llm = scripted_llm([json.dumps({"sql": 'SELECT "DLC_KEY" FROM "FCLT_ORG_DLC_KEY"'}), "UPPER입니다."])
    with TestClient(create_app(settings.model_copy(update={**postgres, "db_identifier_case": "preserve"}),
                               llm_client_factory=llm)) as client:
        response = client.post("/base/chat", json={"query": "DLC 키를 보여줘", "table_name": ["FCLT_ORG_DLC_KEY"]})
    assert response.status_code == 200, response.json()
    assert response.json()["data"]["rows"] == [["UPPER"]]


def test_query_timeout(settings, postgres, scripted_llm):
    llm = scripted_llm([json.dumps({"sql": "SELECT dlc_key FROM fclt_org_dlc_key"})])
    settings = settings.model_copy(update={**postgres, "db_statement_timeout_ms": 50})
    with psycopg.connect(os.environ["TEST_DATABASE_URL"]) as owner:
        owner.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(
            sql.Identifier(postgres["db_schema"], "fclt_org_dlc_key"),
        ))
        with TestClient(create_app(settings, llm_client_factory=llm)) as client:
            response = client.post("/base/chat", json={"query": "DLC 키를 보여줘", "table_name": ["FCLT_ORG_DLC_KEY"]})
    assert response.status_code == 504, response.json()
    assert response.json()["data"] is None


def test_rejects_owner_role(settings, postgres, scripted_llm):
    llm = scripted_llm([json.dumps({"sql": "SELECT dlc_key FROM fclt_org_dlc_key"})])
    with psycopg.connect(os.environ["TEST_DATABASE_URL"]) as owner:
        settings = settings.model_copy(update={**postgres, "db_user": owner.info.user,
                                              "db_password": owner.info.password})
        with TestClient(create_app(settings, llm_client_factory=llm)) as client:
            response = client.post("/base/chat", json={"query": "DLC 키를 보여줘", "table_name": ["FCLT_ORG_DLC_KEY"]})
    assert response.status_code == 500, response.json()
    assert response.json()["data"] is None and len(llm.calls) == 1
