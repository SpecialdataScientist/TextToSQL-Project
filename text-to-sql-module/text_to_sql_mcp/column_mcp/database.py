"""Run read-only queries for the registered table and report tools."""

from contextlib import asynccontextmanager
from datetime import date, datetime, time
from decimal import Decimal
import logging
import math

import psycopg

from .config import ConfigurationError, Settings


logger = logging.getLogger(__name__)
FilterValue = str | int | float | bool | None
ResultValue = str | int | float | bool | None


class QueryError(ValueError):
    """A client-facing query failure without raw driver or connection details."""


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
