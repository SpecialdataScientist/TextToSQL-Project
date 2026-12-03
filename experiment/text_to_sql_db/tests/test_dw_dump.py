from io import BytesIO
import os
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest

from seed_db.config import Settings
from seed_db.dw_database import restore_dw
from seed_db.dw_dump import DumpReader, DumpTable, InsertBatch
from seed_db.schema import Column, SeedError, Table


DUMP = r"""CREATE DATABASE dw;
USE dw;
/*!50503 SET NAMES utf8mb4 */;
DROP TABLE IF EXISTS `COURSE`;
CREATE TABLE `COURSE` (
  `NOTES` varchar(127) DEFAULT NULL,
  `ENROLLMENT` int DEFAULT NULL,
  `RATE` float DEFAULT NULL,
  KEY `COURSE_ENROLLMENT_IDX` (`ENROLLMENT`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
INSERT INTO `COURSE` VALUES ('한글, it\'s a ''test''\n\\\Z',-42,1.25e-1),('',0,NULL),(NULL,NULL,1);
CREATE TABLE `EMPTY` (
  `TITLE` varchar(127) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
-- Dump completed on 2025-05-12 23:30:47
"""

CATALOG = (
    Table("COURSE", (Column("ENROLLMENT", "NUMBER"), Column("NOTES", "VARCHAR2"), Column("RATE", "NUMBER")), "Courses"),
    Table("EMPTY", (Column("TITLE", "VARCHAR2"),), "Empty table"),
)
DECODED_TEXT = "한글, it's a 'test'\n\\\x1a"


def test_decodes_dw_dump_in_source_column_order():
    events = list(DumpReader(BytesIO(DUMP.encode())))
    table, batch, empty_table = events
    assert isinstance(table, DumpTable)
    assert [column.name for column in table.columns] == ["notes", "enrollment", "rate"]
    assert table.indexes == (("course_enrollment_idx", "enrollment"),)
    assert list(batch.rows()) == [[DECODED_TEXT, "-42", "1.25e-1"], ["", "0", None], [None, None, "1"]]
    assert empty_table.name == "empty"


@pytest.mark.parametrize(("old", "replacement", "message"), [
    ("1.25e-1", " ", "행 값 또는 컬럼 수"),
    ("-42", "1.5", "정수가 필요"),
    ("''\\n", r"''\0", "문자열 값이 잘못"),
    ("-- Dump completed on", "-- Truncated", "덤프 완료 표시"),
])
def test_rejects_malformed_dump(old, replacement, message):
    broken = DUMP.replace(old, replacement)
    assert broken != DUMP
    with pytest.raises(SeedError, match=message):
        for event in DumpReader(BytesIO(broken.encode())):
            if isinstance(event, InsertBatch):
                list(event.rows())


@pytest.fixture
def dw_database():
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("TEST_DATABASE_URL is not configured")
    settings = Settings(schema=f"dw_test_{uuid4().hex}")
    with psycopg.connect(dsn, autocommit=True) as connection:
        try:
            yield connection, settings
        finally:
            if connection.execute("SELECT to_regclass('_text_to_sql_seed.dw_imports')").fetchone()[0]:
                connection.execute(
                    "DELETE FROM _text_to_sql_seed.dw_imports WHERE schema_name = %s", (settings.schema,),
                )
            connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(settings.schema)))


@pytest.mark.integration
def test_import_and_repeat_verify(dw_database, tmp_path):
    connection, settings = dw_database
    path = tmp_path / "dw.sql"
    path.write_text(DUMP, encoding="utf-8")
    result = restore_dw(connection, CATALOG, settings, path=path)
    assert result["status"] == "imported"
    assert result["indexes"] == 1
    assert result["rows_by_table"] == {"course": 3, "empty": 0}
    assert restore_dw(connection, CATALOG, settings, path=path)["status"] == "skipped"
    assert restore_dw(connection, CATALOG, settings, path=path, verify_only=True)["sha256"] == result["sha256"]

    rows = connection.execute(sql.SQL("SELECT * FROM {} ORDER BY enrollment NULLS LAST").format(
        sql.Identifier(settings.schema, "course"),
    )).fetchall()
    assert rows == [(DECODED_TEXT, -42, 0.125), ("", 0, None), (None, None, 1.0)]
    path.write_text(DUMP.replace("-42", "-41"), encoding="utf-8")
    with pytest.raises(SeedError, match="SHA-256"):
        restore_dw(connection, CATALOG, settings, path=path)


@pytest.mark.integration
def test_late_parse_failure_rolls_back_import(dw_database, tmp_path):
    connection, settings = dw_database
    path = tmp_path / "dw.sql"
    path.write_text(DUMP.replace("-- Dump completed on", "-- Truncated"), encoding="utf-8")
    with pytest.raises(SeedError, match="덤프 완료 표시"):
        restore_dw(connection, CATALOG, settings, path=path)
    assert connection.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema = %s", (settings.schema,),
    ).fetchone()[0] == 0
    path.write_text(DUMP, encoding="utf-8")
    assert restore_dw(connection, CATALOG, settings, path=path)["status"] == "imported"


@pytest.mark.integration
def test_existing_target_is_preserved(dw_database, tmp_path):
    connection, settings = dw_database
    path = tmp_path / "dw.sql"
    path.write_text(DUMP, encoding="utf-8")
    connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(settings.schema)))
    table = sql.Identifier(settings.schema, "course")
    connection.execute(sql.SQL("CREATE TABLE {} (value integer)").format(table))
    connection.execute(sql.SQL("INSERT INTO {} VALUES (27)").format(table))
    with pytest.raises(SeedError, match="대상 객체가 이미 존재"):
        restore_dw(connection, CATALOG, settings, path=path)
    assert connection.execute(sql.SQL("SELECT value FROM {}").format(table)).fetchone() == (27,)
