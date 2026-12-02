"""Read-only queries for registered columns and subject enrollment statistics."""

from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import date, datetime, time
from decimal import Decimal
import logging
import math
from typing import Annotated

import psycopg
from psycopg import sql
from pydantic import BaseModel, ConfigDict, Field

from .catalog import Column, Table
from .config import ConfigurationError, Settings


logger = logging.getLogger(__name__)
FilterValue = str | int | float | bool | None
ResultValue = str | int | float | bool | None


class QueryError(ValueError):
    """A client-facing query failure without raw driver or connection details."""


class QueryOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    filters: dict[str, FilterValue] | None = None
    limit: Annotated[int, Field(ge=1, le=1000)] = 100
    offset: Annotated[int, Field(ge=0)] = 0
    distinct: bool = False


class ColumnResult(BaseModel):
    table: str
    column: str
    values: list[ResultValue]
    returned_count: int
    limit: int
    offset: int
    distinct: bool
    has_more: bool


class EnrollmentRangeResult(BaseModel):
    rows: list[tuple[str, str | None]]


class SubjectEnrollmentResult(BaseModel):
    rows: list[tuple[str, str, ResultValue]]
    returned_count: int
    has_more: bool


class ReadonlyQueryResult(BaseModel):
    columns: list[str]
    rows: list[list[ResultValue]]
    returned_count: int
    has_more: bool



def build_query(
    settings: Settings, table: Table, column: Column, options: QueryOptions,
) -> tuple[sql.Composed, list[FilterValue]]:
    if column not in table.columns:
        raise QueryError("등록되지 않은 조회 컬럼입니다.")
    filters = options.filters or {}
    if any(name not in table.column_names for name in filters):
        raise QueryError("filters에는 해당 테이블의 등록된 컬럼명만 사용할 수 있습니다.")
    if any(isinstance(value, float) and not math.isfinite(value) for value in filters.values()):
        raise QueryError("필터에 NaN 또는 무한대를 사용할 수 없습니다.")
    selected = sql.Identifier(settings.identifier(column.name))
    relation = sql.Identifier(settings.schema, settings.identifier(table.name))
    query = sql.SQL("SELECT {}{} FROM {}").format(
        sql.SQL("DISTINCT ") if options.distinct else sql.SQL(""), selected, relation,
    )
    predicates: list[sql.Composable] = []
    params: list[FilterValue] = []
    for name, value in filters.items():
        identifier = sql.Identifier(settings.identifier(name))
        if value is None:
            predicates.append(sql.SQL("{} IS NULL").format(identifier))
        else:
            predicates.append(sql.SQL("{} = %s").format(identifier))
            params.append(value)
    if predicates:
        query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(predicates)
    query += sql.SQL(" ORDER BY {} ASC NULLS LAST LIMIT %s OFFSET %s").format(selected)
    params.extend((options.limit + 1, options.offset))
    return query, params


def build_subject_enrollment_query(settings: Settings) -> sql.Composed:
    return sql.SQL("""
        SELECT offered.{department} AS department_name,
               offered.{subject} AS subject_id,
               offered.{enrollment} AS enrolled_students
        FROM {offered} AS offered
        WHERE offered.{department} = ANY(%s)
          AND EXISTS (
              SELECT 1 FROM {detail} AS detail
              WHERE detail.{subject} = offered.{subject}
                AND detail.{status} IS NOT NULL AND detail.{status} <> %s
          )
    """).format(
        offered=sql.Identifier(settings.schema, settings.identifier("TIP_SUBJECT_OFFERED")),
        detail=sql.Identifier(settings.schema, settings.identifier("TIP_DETAIL")),
        department=sql.Identifier(settings.identifier("OFFER_DEPT_NAME")),
        subject=sql.Identifier(settings.identifier("SUBJECT_ID")),
        enrollment=sql.Identifier(settings.identifier("NUM_ENROLLED_STUDENTS")),
        status=sql.Identifier(settings.identifier("TIP_MATERIAL_STATUS_KEY")),
    )


def build_enrollment_range_query(settings: Settings) -> sql.Composed:
    return sql.SQL("""
        WITH subject_ranges AS (
            SELECT department_name,
                   MAX(enrolled_students)::numeric - MIN(enrolled_students)::numeric AS enrollment_range
            FROM ({}) AS eligible_enrollments
            GROUP BY department_name, subject_id
        )
        SELECT department_name, AVG(enrollment_range)
        FROM subject_ranges
        GROUP BY department_name
        ORDER BY department_name
    """).format(build_subject_enrollment_query(settings))


def serialize_value(value: object) -> ResultValue:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    raise QueryError("조회 결과에 지원하지 않는 DB 자료형이 포함되어 있습니다.")


class Database:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def query_column(
        self, table: Table, column: Column, options: QueryOptions,
    ) -> ColumnResult:
        query, params = build_query(self.settings, table, column, options)
        rows = await self._fetch_rows(query, params)
        values = [serialize_value(row[0]) for row in rows[:options.limit]]
        return ColumnResult(
            table=table.name, column=column.name, values=values,
            returned_count=len(values), limit=options.limit, offset=options.offset,
            distinct=options.distinct, has_more=len(rows) > options.limit,
        )

    async def average_subject_enrollment_range(self, department_names: list[str]) -> EnrollmentRangeResult:
        query = build_enrollment_range_query(self.settings)
        rows = await self._fetch_rows(query, (department_names, "NM"))
        return EnrollmentRangeResult(rows=[
            (department, str(average) if average is not None else None)
            for department, average in rows
        ])

    async def query_subject_enrollment(
        self, department_names: list[str], *, limit: int, offset: int,
    ) -> SubjectEnrollmentResult:
        query = build_subject_enrollment_query(self.settings) + sql.SQL(
            " ORDER BY department_name, subject_id, enrolled_students NULLS LAST LIMIT %s OFFSET %s"
        )
        rows = await self._fetch_rows(query, (department_names, "NM", limit + 1, offset))
        page = [(department, subject, serialize_value(enrolled)) for department, subject, enrolled in rows[:limit]]
        return SubjectEnrollmentResult(rows=page, returned_count=len(page), has_more=len(rows) > limit)

    async def schema_details(self, table_names: list[str]) -> tuple[list[tuple], list[tuple]]:
        async with self._read_cursor() as (_, cursor):
            await cursor.execute(
                """SELECT c.relname, a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), NOT a.attnotnull
                   FROM pg_catalog.pg_class AS c
                   JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                   JOIN pg_catalog.pg_attribute AS a ON a.attrelid = c.oid
                   WHERE n.nspname = %s AND c.relname = ANY(%s) AND c.relkind = 'r'
                     AND a.attnum > 0 AND NOT a.attisdropped
                     AND pg_catalog.has_column_privilege(c.oid, a.attnum, 'SELECT')
                   ORDER BY c.relname, a.attnum""",
                (self.settings.schema, table_names),
            )
            columns = await cursor.fetchall()
            await cursor.execute(
                """SELECT source.relname, target.relname,
                          array_agg(sc.attname ORDER BY key.ordinal), array_agg(tc.attname ORDER BY key.ordinal)
                   FROM pg_catalog.pg_constraint AS fk
                   JOIN pg_catalog.pg_class AS source ON source.oid = fk.conrelid
                   JOIN pg_catalog.pg_class AS target ON target.oid = fk.confrelid
                   JOIN pg_catalog.pg_namespace AS n ON n.oid = source.relnamespace AND n.oid = target.relnamespace
                   CROSS JOIN LATERAL unnest(fk.conkey, fk.confkey) WITH ORDINALITY AS key(source_num, target_num, ordinal)
                   JOIN pg_catalog.pg_attribute AS sc ON sc.attrelid = source.oid AND sc.attnum = key.source_num
                   JOIN pg_catalog.pg_attribute AS tc ON tc.attrelid = target.oid AND tc.attnum = key.target_num
                   WHERE fk.contype = 'f' AND fk.convalidated AND n.nspname = %s
                     AND source.relname = ANY(%s) AND target.relname = ANY(%s)
                   GROUP BY fk.oid, source.relname, target.relname
                   ORDER BY source.relname, target.relname, fk.oid""",
                (self.settings.schema, table_names, table_names),
            )
            return columns, await cursor.fetchall()

    async def execute_readonly_query(
        self, statement: str, params: list[FilterValue], max_rows: int, tables: tuple[Table, ...],
    ) -> ReadonlyQueryResult:
        from .readonly_sql import InvalidSQL, validate_readonly_query

        schema = self.settings.schema
        if schema.startswith("pg_") or schema == "information_schema":
            raise QueryError("SQL 조회에는 데이터 전용 DB_SCHEMA를 설정하세요.")
        if any(isinstance(value, float) and not math.isfinite(value) for value in params):
            raise QueryError("SQL 매개변수에 NaN 또는 무한대를 사용할 수 없습니다.")
        allowed = {self.settings.identifier(table.name) for table in tables}
        try:
            query = validate_readonly_query(statement, schema, allowed, len(params))
        except InvalidSQL as exc:
            raise QueryError(str(exc)) from None

        async with self._read_cursor() as (connection, cursor):
            await cursor.execute("SET LOCAL search_path = pg_catalog")
            await cursor.execute("SET LOCAL standard_conforming_strings = on")
            await cursor.execute(
                """SELECT NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
                       AND NOT EXISTS (
                         SELECT 1 FROM pg_catalog.pg_roles AS privileged
                         WHERE privileged.rolname IN ('pg_read_all_data', 'pg_write_all_data', 'pg_read_server_files',
                                                      'pg_write_server_files', 'pg_execute_server_program')
                           AND pg_catalog.pg_has_role(privileged.oid, 'MEMBER')
                       )
                   FROM pg_catalog.pg_roles WHERE rolname = current_user""",
            )
            if await cursor.fetchone() != (True,):
                raise QueryError("SQL 조회에는 전용 읽기 전용 DB_USER를 설정하세요.")
            await cursor.execute(
                """SELECT c.relname,
                          pg_catalog.has_table_privilege(c.oid, 'SELECT')
                          AND NOT pg_catalog.has_table_privilege(c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')
                          AND NOT pg_catalog.has_any_column_privilege(c.oid, 'INSERT,UPDATE')
                          AND NOT pg_catalog.pg_has_role(c.relowner, 'MEMBER')
                          AND NOT pg_catalog.has_schema_privilege(n.oid, 'CREATE')
                   FROM pg_catalog.pg_class AS c
                   JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                   WHERE n.nspname = %s AND c.relname = ANY(%s) AND c.relkind = 'r' AND c.relpersistence = 'p'""",
                (schema, list(query.tables)),
            )
            permissions = dict(await cursor.fetchall())
            if not all(permissions.get(table) for table in query.tables):
                raise QueryError("등록된 일반 테이블과 읽기 전용 DB_USER의 SELECT 권한을 확인하세요.")
            async with psycopg.AsyncRawServerCursor(connection, "mcp_query_result") as result:
                await result.execute(query.sql, params)
                rows = await result.fetchmany(max_rows + 1)
                columns = [column.name for column in result.description or ()]

        page = [[serialize_value(value) for value in row] for row in rows[:max_rows]]
        return ReadonlyQueryResult(columns=columns, rows=page, returned_count=len(page), has_more=len(rows) > max_rows)

    async def _fetch_rows(self, query: sql.Composable, params: Sequence[object]) -> list[tuple]:
        async with self._read_cursor() as (_, cursor):
            await cursor.execute(query, params)
            return await cursor.fetchall()

    async def query_result(self, statement, params, store, *, raw=False):
        async with self._read_cursor() as (connection, cursor):
            await cursor.execute("SET LOCAL search_path = pg_catalog")
            cursor_class = psycopg.AsyncRawServerCursor if raw else psycopg.AsyncServerCursor
            async with cursor_class(connection, "mcp_query_rows") as result:
                await result.execute(statement, params)
                return await store.collect(result, serialize_value)

    @asynccontextmanager
    async def _read_cursor(self):
        try:
            connection_kwargs = self.settings.connection_kwargs()
        except ConfigurationError as exc:
            raise QueryError(str(exc)) from None
        try:
            async with await psycopg.AsyncConnection.connect(**connection_kwargs) as connection:
                await connection.set_read_only(True)
                async with connection.cursor() as cursor:
                    await cursor.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (str(self.settings.statement_timeout_ms),),
                    )
                    yield connection, cursor
        except psycopg.Error as exc:
            # Driver messages can contain connection strings, SQL or filter values.
            logger.warning("DB query failed: type=%s sqlstate=%s", type(exc).__name__, exc.sqlstate)
            if isinstance(exc, psycopg.errors.QueryCanceled):
                message = "DB 조회 제한 시간을 초과했습니다. 필터나 조회 범위를 줄여주세요."
            elif isinstance(exc, (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn)):
                message = "DB의 테이블·컬럼과 메타데이터가 다릅니다. DB_SCHEMA와 DB_IDENTIFIER_CASE를 확인하세요."
            elif isinstance(exc, psycopg.errors.InsufficientPrivilege):
                message = "해당 테이블을 조회할 DB 권한이 없습니다."
            elif isinstance(exc, (psycopg.DataError, psycopg.ProgrammingError)):
                message = "필터 값과 DB 컬럼의 자료형 또는 조회 설정을 확인하세요."
            elif isinstance(exc, psycopg.OperationalError):
                message = "DB에 연결할 수 없거나 연결이 끊겼습니다. .env의 접속정보를 확인하세요."
            else:
                message = "DB 조회에 실패했습니다. 서버 로그의 오류 유형을 확인하세요."
            raise QueryError(message) from None
