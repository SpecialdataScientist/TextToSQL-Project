"""Restore and verify the BeaverBench DW data in PostgreSQL."""

from pathlib import Path

import psycopg
from psycopg import sql

from .config import Settings
from .dw_dump import DumpReader, DumpTable
from .schema import PROJECT_ROOT, SeedError, Table


DW_DUMP = PROJECT_ROOT / "dw_db/dw.sql"
IMPORT_SCHEMA = "_text_to_sql_seed"


def _describe(connection, schema: str, table: DumpTable, description: str) -> None:
    target = sql.Identifier(schema, table.name)
    definitions = sql.SQL(", ").join(
        sql.SQL("{} {}").format(sql.Identifier(column.name), sql.SQL(column.definition))
        for column in table.columns
    )
    connection.execute(sql.SQL("CREATE TABLE {} ({})").format(target, definitions))
    connection.execute(sql.SQL("COMMENT ON TABLE {} IS {}").format(target, sql.Literal(description)))


def _read_dump(connection, schema: str, catalog: dict[str, Table], path: Path, restore: bool):
    tables = {}
    row_counts = {}
    try:
        with path.open("rb") as stream:
            dump = DumpReader(stream)
            for item in dump:
                if isinstance(item, DumpTable):
                    metadata = catalog.get(item.name)
                    if metadata is None or {column.name for column in item.columns} != {
                        column.name.lower() for column in metadata.columns
                    }:
                        raise SeedError(f"dw.sql의 {item.name} 테이블 정의가 카탈로그의 컬럼명과 다릅니다.")
                    tables[item.name] = item
                    row_counts[item.name] = 0
                    if restore:
                        _describe(connection, schema, item, metadata.description)
                elif restore:
                    target = sql.Identifier(schema, item.table.name)
                    columns = sql.SQL(", ").join(sql.Identifier(c.name) for c in item.table.columns)
                    command = sql.SQL("COPY {} ({}) FROM STDIN").format(target, columns)
                    with connection.cursor() as cursor, cursor.copy(command) as copy:
                        for row in item.rows():
                            copy.write_row(row)
                            row_counts[item.table.name] += 1
                else:
                    row_counts[item.table.name] += sum(1 for _ in item.rows())
    except OSError as exc:
        raise SeedError(f"dw.sql을 읽을 수 없습니다: {path.name}") from exc

    if tables.keys() != catalog.keys():
        raise SeedError("dw.sql의 테이블 목록이 카탈로그와 다릅니다.")
    return tables, row_counts, dump.digest.hexdigest()


def _verify(connection, schema: str, tables: dict[str, DumpTable], row_counts: dict[str, int]) -> None:
    indexes = set(connection.execute(
        """SELECT t.relname, i.relname, a.attname
           FROM pg_catalog.pg_index x
           JOIN pg_catalog.pg_class t ON t.oid = x.indrelid
           JOIN pg_catalog.pg_class i ON i.oid = x.indexrelid
           JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
           JOIN pg_catalog.pg_am m ON m.oid = i.relam
           JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid AND a.attnum = x.indkey[0]
           WHERE n.nspname = %s AND m.amname = 'btree'
             AND x.indisvalid AND NOT x.indisunique AND x.indnatts = 1
             AND x.indpred IS NULL AND x.indexprs IS NULL""",
        (schema,),
    ))
    for table in tables.values():
        columns = connection.execute(
            """SELECT c.column_name, c.data_type, c.character_maximum_length, c.is_nullable
               FROM information_schema.columns c
               JOIN information_schema.tables t USING (table_catalog, table_schema, table_name)
               WHERE c.table_schema = %s AND c.table_name = %s AND t.table_type = 'BASE TABLE'
               ORDER BY c.ordinal_position""",
            (schema, table.name),
        ).fetchall()
        expected = [(column.name, column.data_type, column.width, "YES") for column in table.columns]
        if columns != expected:
            raise SeedError(f"PostgreSQL 테이블 정의가 dw.sql과 다릅니다: {schema}.{table.name}")
        for name, column in table.indexes:
            if (table.name, name, column) not in indexes:
                raise SeedError(f"dw.sql의 인덱스가 없습니다: {schema}.{name}")
        count = connection.execute(sql.SQL("SELECT count(*) FROM {}").format(
            sql.Identifier(schema, table.name),
        )).fetchone()[0]
        if count != row_counts[table.name]:
            raise SeedError(f"{schema}.{table.name} 행 수 불일치: 기대 {row_counts[table.name]}, 실제 {count}")


def _recorded_digest(connection, schema: str) -> str | None:
    if not connection.execute(
        "SELECT to_regclass('_text_to_sql_seed.dw_imports') IS NOT NULL"
    ).fetchone()[0]:
        return None
    row = connection.execute(
        "SELECT dump_sha256 FROM _text_to_sql_seed.dw_imports WHERE schema_name = %s", (schema,),
    ).fetchone()
    return row[0] if row else None


def _restore_schema(connection, schema: str, names: list[str]) -> None:
    existing = connection.execute(
        """SELECT c.relname FROM pg_catalog.pg_class c
           JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = %s AND c.relname = ANY(%s)
           ORDER BY c.relname""", (schema, names),
    ).fetchall()
    if existing:
        raise SeedError(f"덤프 적재 기록 없이 대상 객체가 이미 존재합니다: {schema}.{existing[0][0]}")
    connection.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))


def restore_dw(
    connection: psycopg.Connection, tables: tuple[Table, ...], settings: Settings,
    *, path: Path = DW_DUMP, verify_only: bool = False,
) -> dict:
    schema = settings.schema
    if schema == IMPORT_SCHEMA:
        raise SeedError(f"{IMPORT_SCHEMA}는 덤프 적재 기록에 사용되는 스키마입니다.")
    catalog = {table.name.lower(): table for table in tables}
    with connection.transaction():
        if verify_only:
            connection.execute("SET TRANSACTION READ ONLY")
        connection.execute("SET LOCAL lock_timeout = '30s'")
        # Serialize creation of the shared import record and coordinate with the legacy seed CLI.
        for scope in (IMPORT_SCHEMA, schema):
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext('text_to_sql_seed'), hashtext(%s))", (scope,),
            )
        recorded = _recorded_digest(connection, schema)
        if verify_only and recorded is None:
            raise SeedError(f"{schema}에 완료된 dw.sql 적재 기록이 없습니다.")
        restore = recorded is None
        if restore:
            _restore_schema(connection, schema, list(catalog))
        dump_tables, row_counts, digest = _read_dump(connection, schema, catalog, path, restore)
        if not restore and recorded != digest:
            raise SeedError(f"{schema}에 기록된 SHA-256과 dw.sql의 SHA-256이 다릅니다.")
        if restore:
            for table in dump_tables.values():
                for name, column in table.indexes:
                    connection.execute(sql.SQL("CREATE INDEX {} ON {} ({})").format(
                        sql.Identifier(name), sql.Identifier(schema, table.name), sql.Identifier(column),
                    ))
        _verify(connection, schema, dump_tables, row_counts)
        if restore:
            connection.execute("CREATE SCHEMA IF NOT EXISTS _text_to_sql_seed")
            connection.execute("""CREATE TABLE IF NOT EXISTS _text_to_sql_seed.dw_imports (
                schema_name text PRIMARY KEY, dump_sha256 text NOT NULL
            )""")
            connection.execute(
                "INSERT INTO _text_to_sql_seed.dw_imports VALUES (%s, %s)", (schema, digest),
            )
    status = "verified" if verify_only else ("imported" if restore else "skipped")
    return dict(status=status, tables=len(dump_tables), columns=sum(len(t.columns) for t in dump_tables.values()),
                total_rows=sum(row_counts.values()), indexes=sum(len(t.indexes) for t in dump_tables.values()),
                sha256=digest, rows_by_table=row_counts)
