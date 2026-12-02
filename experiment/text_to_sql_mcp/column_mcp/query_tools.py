"""Catalog discovery and bounded SQL execution as MCP tools."""

import re
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from psycopg import sql
from pydantic import BaseModel, Field, StrictStr

from .catalog import Table
from .database import Database, FilterValue, QueryError, ReadonlyQueryResult


_JOIN_HINTS = (
    ("LIBRARY_RESERVE_MATRL_DETAIL", "TERM_CODE", "ACADEMIC_TERMS", "TERM_CODE"),
    ("ACADEMIC_TERMS", "TERM_CODE", "COURSE_CATALOG_SUBJECT_OFFERED", "EFFECTIVE_TERM_CODE"),
    ("ACADEMIC_TERMS_ALL", "TERM_CODE", "ACADEMIC_TERMS", "TERM_CODE"),
    ("SIS_DEPARTMENT", "DEPARTMENT_CODE", "CIS_COURSE_CATALOG", "DEPARTMENT_CODE"),
    ("CIS_COURSE_CATALOG", "DEPARTMENT_CODE", "SIS_SUBJECT_CODE", "DEPARTMENT_CODE"),
    ("SIS_DEPARTMENT", "DEPARTMENT_CODE", "SUBJECT_OFFERED_SUMMARY", "OFFER_DEPT_CODE"),
    ("SIS_DEPARTMENT", "DEPARTMENT_CODE", "SIS_ADMIN_DEPARTMENT", "SIS_ADMIN_DEPARTMENT_CODE"),
    ("TIP_SUBJECT_OFFERED", "SUBJECT_ID", "TIP_DETAIL", "SUBJECT_ID"),
)
_ALLOWED_TABLES = Annotated[list[StrictStr] | None, Field(description="호출자가 적용할 카탈로그 테이블 범위.")]


class TableMatch(BaseModel):
    name: str
    description: str


class TableSearchResult(BaseModel):
    tables: list[TableMatch]
    total_matches: int


class ColumnDetails(BaseModel):
    name: str
    data_type: str
    nullable: bool
    description: str


class TableDetails(TableMatch):
    qualified_name: str
    columns: list[ColumnDetails]


class TableLink(BaseModel):
    from_table: str
    from_columns: list[str]
    to_table: str
    to_columns: list[str]


class SchemaDetails(BaseModel):
    tables: list[TableDetails]
    foreign_keys: list[TableLink]
    join_candidates: list[TableLink]


def register_query_tools(server: FastMCP, db: Database, catalog: tuple[Table, ...], annotations: ToolAnnotations) -> None:
    def tables_in_scope(allowed_tables: list[str] | None) -> tuple[Table, ...]:
        if allowed_tables is None:
            return catalog
        names = set(allowed_tables)
        return tuple(table for table in catalog if table.name in names)

    @server.tool(annotations=annotations, structured_output=True)
    def search_tables(
        query: Annotated[StrictStr, Field(description="테이블명·컬럼명·설명에 포함된 검색어.")] = "",
        limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 10,
        allowed_tables: _ALLOWED_TABLES = None,
    ) -> TableSearchResult:
        """관련 PostgreSQL 테이블을 찾습니다. 빈 검색어로 요청 범위의 테이블을 탐색합니다."""
        keywords = set(re.findall(r"\w+", query.casefold()))
        matches = []
        for table in tables_in_scope(allowed_tables):
            name = table.name.casefold()
            details = " ".join([table.description, *(f"{column.name} {column.description}" for column in table.columns)])
            details = details.casefold()
            score = sum(3 if word in name else int(word in details) for word in keywords)
            if score or not keywords:
                matches.append((score, table))
        matches.sort(key=lambda match: (-match[0], match[1].name))
        return TableSearchResult(
            tables=[TableMatch(name=table.name, description=table.description) for _, table in matches[:limit]],
            total_matches=len(matches),
        )

    @server.tool(annotations=annotations, structured_output=True)
    async def describe_tables(
        table_names: Annotated[list[StrictStr], Field(min_length=1, max_length=100)],
        allowed_tables: _ALLOWED_TABLES = None,
    ) -> SchemaDetails:
        """조회할 테이블의 실제 PostgreSQL 이름, 컬럼, 자료형, 외래 키, 조인 후보를 확인합니다."""
        available = {table.name: table for table in tables_in_scope(allowed_tables)}
        if not set(table_names) <= available.keys():
            raise ToolError("요청 범위 내의 카탈로그 테이블명만 전달하세요.")
        selected = [available[name] for name in dict.fromkeys(table_names)]
        physical = {db.settings.identifier(table.name): table for table in selected}
        try:
            db_columns, db_keys = await db.schema_details(list(physical))
        except QueryError as exc:
            raise ToolError(str(exc)) from None

        columns_by_table: dict[str, list[ColumnDetails]] = {name: [] for name in physical}
        descriptions = {
            name: {db.settings.identifier(column.name): column.description for column in table.columns}
            for name, table in physical.items()
        }
        for name, column, data_type, nullable in db_columns:
            if column in descriptions[name]:
                columns_by_table[name].append(ColumnDetails(
                    name=column, data_type=data_type, nullable=nullable, description=descriptions[name][column],
                ))
        if any(not columns for columns in columns_by_table.values()):
            raise ToolError("테이블을 조회할 수 없습니다. DB_SCHEMA, DB_IDENTIFIER_CASE, SELECT 권한을 확인하세요.")

        visible_columns = {name: {column.name for column in columns} for name, columns in columns_by_table.items()}
        foreign_keys = [
            TableLink(from_table=physical[source].name, from_columns=source_columns,
                      to_table=physical[target].name, to_columns=target_columns)
            for source, target, source_columns, target_columns in db_keys
            if set(source_columns) <= visible_columns[source] and set(target_columns) <= visible_columns[target]
        ]
        join_candidates = []
        for source, source_column, target, target_column in _JOIN_HINTS:
            left, right = (db.settings.identifier(name) for name in (source, target))
            left_column, right_column = (db.settings.identifier(name) for name in (source_column, target_column))
            if left_column in visible_columns.get(left, ()) and right_column in visible_columns.get(right, ()):
                join_candidates.append(TableLink(
                    from_table=source, from_columns=[left_column], to_table=target, to_columns=[right_column],
                ))
        return SchemaDetails(
            tables=[TableDetails(
                name=table.name, description=table.description,
                qualified_name=sql.Identifier(db.settings.schema, name).as_string(), columns=columns_by_table[name],
            ) for name, table in physical.items()],
            foreign_keys=foreign_keys, join_candidates=join_candidates,
        )

    @server.tool(annotations=annotations, structured_output=True)
    async def execute_readonly_query(
        sql: Annotated[StrictStr, Field(min_length=1, max_length=20_000, description="PostgreSQL SELECT 문 한 개.")],
        params: Annotated[list[FilterValue] | None, Field(max_length=1000, description="$1, $2 순서의 바인딩 값.")] = None,
        max_rows: Annotated[int, Field(strict=True, ge=1, le=1000, description="반환할 최대 결과 행 수.")] = 1000,
        allowed_tables: _ALLOWED_TABLES = None,
    ) -> ReadonlyQueryResult:
        """검증된 PostgreSQL SELECT의 최종 결과 행을 조회합니다. 조인, CTE, 집계, 정렬을 지원합니다."""
        try:
            return await db.execute_readonly_query(sql, params or [], max_rows, tables_in_scope(allowed_tables))
        except QueryError as exc:
            raise ToolError(str(exc)) from None
