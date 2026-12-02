"""Creates and drops an isolated schema ONLY in TEST_DATABASE_URL."""

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import os
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
import pytest

from column_mcp.catalog import Column, Table
from column_mcp.config import Settings
from column_mcp.database import Database, QueryError, QueryOptions


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL is not configured"),
]


@pytest.fixture(scope="module")
def postgres_settings():
    dsn = os.environ["TEST_DATABASE_URL"]
    schema = "column_mcp_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as connection:
        settings = Settings(
            host=connection.info.host, port=connection.info.port, dbname=connection.info.dbname,
            user=connection.info.user, password=conninfo_to_dict(dsn).get("password", ""),
            schema=schema, sslmode=connection.info.get_parameters().get("sslmode", "prefer"),
        )
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            for table, org, dlc in [
                ("fclt_org_dlc_key", "fclt_organization_key", "dlc_key"),
                ("FCLT_ORG_DLC_KEY", "FCLT_ORGANIZATION_KEY", "DLC_KEY"),
            ]:
                relation = sql.Identifier(schema, table)
                connection.execute(sql.SQL("CREATE TABLE {} ({} text, {} text)").format(
                    relation, sql.Identifier(org), sql.Identifier(dlc),
                ))
                with connection.cursor() as cursor:
                    cursor.executemany(sql.SQL("INSERT INTO {} VALUES (%s, %s)").format(relation), [
                        ("ORG1", "b"), ("ORG1", "a"), ("ORG1", "a"), ("ORG2", None), ("ORG3", "z"),
                    ])
            connection.execute(sql.SQL("CREATE TABLE {} (money numeric(30,8), event_date date, event_time timestamptz)").format(
                sql.Identifier(schema, "test_types"),
            ))
            connection.execute(sql.SQL("INSERT INTO {} VALUES (%s, %s, %s)").format(sql.Identifier(schema, "test_types")), (
                Decimal("12345678901234567890.12345678"), date(2026, 11, 6), datetime(2026, 11, 6, tzinfo=timezone.utc),
            ))
            connection.execute(sql.SQL("CREATE VIEW {} AS SELECT current_setting('transaction_read_only') AS read_only").format(
                sql.Identifier(schema, "tx_status"),
            ))
            parent = sql.Identifier(schema, "test_parent")
            child = sql.Identifier(schema, "test_child")
            connection.execute(sql.SQL("CREATE TABLE {} (org text, id integer, PRIMARY KEY (org, id))").format(parent))
            connection.execute(sql.SQL("CREATE TABLE {} (org text, parent_id integer, FOREIGN KEY (org, parent_id) REFERENCES {} (org, id))").format(child, parent))
            offered = sql.Identifier(schema, "tip_subject_offered")
            detail = sql.Identifier(schema, "tip_detail")
            connection.execute(sql.SQL(
                "CREATE TABLE {} (offer_dept_name text, subject_id text, term_code text, num_enrolled_students numeric)"
            ).format(offered))
            connection.execute(sql.SQL(
                "CREATE TABLE {} (subject_id text, term_code text, tip_material_status_key text)"
            ).format(detail))
            with connection.cursor() as cursor:
                cursor.executemany(sql.SQL("INSERT INTO {} VALUES (%s, %s, %s, %s)").format(offered), [
                    ("Chemistry", "C1", "fall", 10), ("Chemistry", "C1", "spring", 34),
                    ("Chemistry", "C1", "summer", None), ("Chemistry", "C2", "spring", 8),
                    ("Chemistry", "C3", "spring", None),
                    ("Chemistry", "C4", "fall", 4), ("Chemistry", "C4", "spring", 100),
                    ("Chemistry", "C5", "fall", 1), ("Chemistry", "C5", "spring", 100),
                    ("Biology", "B1", "fall", 4), ("Biology", "B1", "spring", 14),
                    ("Physics", "P1", "spring", None),
                ])
                cursor.executemany(sql.SQL("INSERT INTO {} VALUES (%s, %s, %s)").format(detail), [
                    ("C1", "fall", "U"), ("C1", "fall", "U"), ("C1", "spring", "NM"),
                    ("C2", "spring", "U"), ("C3", "fall", "U"),
                    ("C4", "spring", "NM"), ("C4", "fall", None),
                    ("B1", "spring", "U"), ("P1", "spring", "U"),
                ])
            yield settings
        finally:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture(scope="module")
def postgres_reader(postgres_settings):
    username = "mcp_reader_" + uuid4().hex
    password = uuid4().hex
    role = sql.Identifier(username)
    schema = sql.Identifier(postgres_settings.schema)
    with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True) as connection:
        try:
            connection.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(role, sql.Literal(password)))
        except psycopg.errors.InsufficientPrivilege:
            pytest.skip("TEST_DATABASE_URL role cannot create the disposable query reader")
        try:
            connection.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, role))
            connection.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(schema, role))
            yield replace(postgres_settings, user=username, password=password)
        finally:
            connection.execute(sql.SQL("REVOKE SELECT ON ALL TABLES IN SCHEMA {} FROM {}").format(schema, role))
            connection.execute(sql.SQL("REVOKE USAGE ON SCHEMA {} FROM {}").format(schema, role))
            connection.execute(sql.SQL("DROP ROLE {}").format(role))


@pytest.mark.anyio
async def test_schema_details_reads_physical_types_and_composite_foreign_key(postgres_reader):
    columns, keys = await Database(postgres_reader).schema_details(["test_parent", "test_child"])
    assert ("test_child", "parent_id", "integer", True) in columns
    assert ("test_parent", "id", "integer", False) in columns
    assert keys == [("test_child", "test_parent", ["org", "parent_id"], ["org", "id"])]


@pytest.mark.anyio
async def test_readonly_sql_queries_keep_db_order_and_limit_final_rows(postgres_reader, catalog):
    db = Database(postgres_reader)
    table = catalog[0]
    statement = """WITH matches AS (
                      SELECT dlc_key, count(*) AS total FROM fclt_org_dlc_key
                      WHERE fclt_organization_key = $1 GROUP BY dlc_key
                   ) SELECT dlc_key, total FROM matches ORDER BY total DESC, dlc_key"""
    complete = await db.execute_readonly_query(statement, ["ORG1"], 2, (table,))
    assert complete.model_dump() == {
        "columns": ["dlc_key", "total"], "rows": [["a", 2], ["b", 1]], "returned_count": 2, "has_more": False,
    }
    truncated = await db.execute_readonly_query(statement, ["ORG1"], 1, (table,))
    assert truncated.rows == [["a", 2]] and truncated.has_more
    empty = await db.execute_readonly_query(statement, ["ORG'1"], 2, (table,))
    assert empty.columns == ["dlc_key", "total"] and empty.rows == [] and not empty.has_more
    exact = await db.execute_readonly_query("SELECT 10.1234567890123456789 AS amount FROM fclt_org_dlc_key LIMIT 1", [], 2, (table,))
    assert exact.rows == [["10.1234567890123456789"]]


@pytest.mark.anyio
async def test_readonly_sql_requires_a_reader_and_only_uses_base_tables(postgres_settings, postgres_reader, catalog):
    with pytest.raises(QueryError, match="읽기 전용 DB_USER"):
        await Database(postgres_settings).execute_readonly_query("SELECT * FROM fclt_org_dlc_key", [], 1, (catalog[0],))
    view = Table("TX_STATUS", "testing view", (Column("READ_ONLY", "VARCHAR2", "status"),))
    with pytest.raises(QueryError, match="일반 테이블"):
        await Database(postgres_reader).execute_readonly_query("SELECT * FROM tx_status", [], 1, (view,))


@pytest.mark.anyio
@pytest.mark.parametrize("options,expected,has_more", [
    (QueryOptions(), ["a", "a", "b", "z", None], False),
    (QueryOptions(distinct=True), ["a", "b", "z", None], False),
    (QueryOptions(filters={"FCLT_ORGANIZATION_KEY": "ORG1", "DLC_KEY": "b"}), ["b"], False),
    (QueryOptions(filters={"DLC_KEY": None}), [None], False),
    (QueryOptions(filters={"DLC_KEY": "absent"}), [], False),
    (QueryOptions(filters={"DLC_KEY": "' OR 1=1 --"}), [], False),
    (QueryOptions(limit=2), ["a", "a"], True),
    (QueryOptions(limit=2, offset=2), ["b", "z"], True),
    (QueryOptions(limit=2, offset=4), [None], False),
])
async def test_real_column_queries(postgres_settings, catalog, options, expected, has_more):
    table = catalog[0]
    result = await Database(postgres_settings).query_column(table, table.columns[1], options)
    assert result.values == expected
    assert result.has_more is has_more


@pytest.mark.anyio
async def test_real_averages_filter_materials_and_group_by_subject(postgres_settings):
    db = Database(postgres_settings)
    result = await db.average_subject_enrollment_range(["Chemistry", "Biology", "Physics", "Missing", "Chemistry"])
    assert [(department, Decimal(average) if average is not None else None) for department, average in result.rows] == [
        ("Biology", Decimal(10)), ("Chemistry", Decimal(12)), ("Physics", None),
    ]
    assert (await db.average_subject_enrollment_range(["Missing"])).rows == []


@pytest.mark.anyio
async def test_real_subject_enrollment_pages_keep_raw_rows_and_filter_materials(postgres_settings):
    db = Database(postgres_settings)
    departments = ["Chemistry", "Biology", "Physics", "Missing", "Chemistry"]
    expected = [
        ("Biology", "B1", "4"), ("Biology", "B1", "14"),
        ("Chemistry", "C1", "10"), ("Chemistry", "C1", "34"), ("Chemistry", "C1", None),
        ("Chemistry", "C2", "8"), ("Chemistry", "C3", None), ("Physics", "P1", None),
    ]
    for offset in range(0, len(expected) + 1, 3):
        result = await db.query_subject_enrollment(departments, limit=3, offset=offset)
        assert result.rows == expected[offset:offset + 3]
        assert result.returned_count == len(result.rows)
        assert result.has_more is (offset + 3 < len(expected))
    empty = await db.query_subject_enrollment(["Missing"], limit=3, offset=0)
    assert empty.model_dump() == {"rows": [], "returned_count": 0, "has_more": False}


@pytest.mark.anyio
async def test_real_uppercase_quoted_identifiers(postgres_settings, catalog):
    table = catalog[0]
    db = Database(replace(postgres_settings, identifier_case="preserve"))
    result = await db.query_column(table, table.columns[1], QueryOptions(filters={"FCLT_ORGANIZATION_KEY": "ORG1"}))
    assert result.values == ["a", "a", "b"]


@pytest.mark.anyio
async def test_real_numeric_date_and_timestamp_values(postgres_settings):
    table = Table("TEST_TYPES", "테스트 자료형", (
        Column("MONEY", "NUMBER", "금액"), Column("EVENT_DATE", "DATE", "일자"), Column("EVENT_TIME", "DATE", "시각"),
    ))
    db = Database(postgres_settings)
    results = [await db.query_column(table, column, QueryOptions()) for column in table.columns]
    assert results[0].values == ["12345678901234567890.12345678"]
    assert results[1].values == ["2026-11-06"]
    assert datetime.fromisoformat(results[2].values[0]) == datetime(2026, 11, 6, tzinfo=timezone.utc)


@pytest.mark.anyio
async def test_real_transaction_is_read_only(postgres_settings):
    table = Table("TX_STATUS", "트랜잭션 상태", (Column("READ_ONLY", "VARCHAR2", "읽기 전용 상태"),))
    result = await Database(postgres_settings).query_column(table, table.columns[0], QueryOptions())
    assert result.values == ["on"]


@pytest.mark.anyio
async def test_real_missing_table_error(postgres_settings):
    table = Table("MISSING_TABLE", "없는 테이블", (Column("ID", "NUMBER", "식별자"),))
    with pytest.raises(QueryError, match="DB_SCHEMA"):
        await Database(postgres_settings).query_column(table, table.columns[0], QueryOptions())
