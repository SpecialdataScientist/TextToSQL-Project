import logging

import psycopg

from .config import Settings
from .errors import RequestError
from .readonly_sql import ReadonlyQuery
from .results import QueryResult, ResultStore


logger = logging.getLogger(__name__)


class Database:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def execute(self, query: ReadonlyQuery, store: ResultStore) -> QueryResult:
        result = None
        try:
            connection_kwargs = self.settings.connection_kwargs()
            async with await psycopg.AsyncConnection.connect(**connection_kwargs) as connection:
                await connection.set_read_only(True)
                async with connection.cursor() as cursor:
                    await cursor.execute("SET LOCAL search_path = pg_catalog")
                    await cursor.execute("SET LOCAL standard_conforming_strings = on")
                    await cursor.execute("SELECT set_config('statement_timeout', %s, true)",
                                         (str(self.settings.db_statement_timeout_ms),))
                    await self._require_reader(cursor, query.tables)
                async with psycopg.AsyncRawServerCursor(connection, "base_query_result") as cursor:
                    await cursor.execute(query.sql)
                    result = await store.collect(cursor)
            return result
        except BaseException as error:
            if result is not None:
                store.discard(result.result_id)
            if isinstance(error, psycopg.Error):
                logger.warning("DB query failed: type=%s sqlstate=%s", type(error).__name__, error.sqlstate)
                if isinstance(error, psycopg.errors.QueryCanceled):
                    raise RequestError("DB 조회 제한 시간을 초과했습니다.", 504) from None
                if isinstance(error, psycopg.errors.InsufficientPrivilege):
                    raise RequestError("DB_USER의 조회 권한을 확인하세요.", 500) from None
                if isinstance(error, psycopg.OperationalError):
                    raise RequestError("PostgreSQL 연결 설정을 확인하세요.") from None
                raise RequestError("생성된 SQL을 PostgreSQL에서 실행할 수 없습니다.") from None
            if isinstance(error, OSError):
                raise RequestError("조회 결과 파일을 저장할 수 없습니다.", 500) from None
            raise

    async def _require_reader(self, cursor, tables: tuple[str, ...]):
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
            raise RequestError("전용 읽기 전용 DB_USER를 설정하세요.", 500)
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
            (self.settings.db_schema, list(tables)),
        )
        permissions = dict(await cursor.fetchall())
        if not all(permissions.get(table) for table in tables):
            raise RequestError("등록된 일반 테이블과 읽기 전용 DB_USER의 SELECT 권한을 확인하세요.", 500)
