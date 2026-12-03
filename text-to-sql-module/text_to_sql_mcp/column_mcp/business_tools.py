"""Register table-row queries and named, server-owned DW reports."""

from decimal import Decimal
import json
import math
import re
from typing import Annotated, Literal

from mcp.server.fastmcp.exceptions import ToolError
from psycopg import sql
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, create_model

from .config import PROJECT_ROOT
from .database import FilterValue, QueryError
from .results import QueryRows


_SCOPE = list[StrictStr] | None
_COMPARISONS = {"eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">=", "like": "LIKE", "ilike": "ILIKE"}
_PARAM_TYPES = {"text": StrictStr, "integer": StrictInt, "numeric": Decimal, "boolean": StrictBool}
_NUMERIC_LENGTH = 64


class RowFilter(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    column: str
    operator: Literal["eq", "ne", "lt", "le", "gt", "ge", "like", "ilike", "in", "is_null", "not_null"] = "eq"
    value: FilterValue | list[FilterValue] = None


class RowOrder(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    column: str
    direction: Literal["asc", "desc"] = "asc"


def _require_scope(tables, allowed_tables):
    if allowed_tables is not None and not set(tables) <= set(allowed_tables):
        raise ToolError("도구가 조회하는 모든 테이블을 요청 범위에 포함해야 합니다.")


def _description(tables, text):
    return f"Tables: {', '.join(tables)}\n{text}"


def _table_handler(db, table, store):
    def identifier(column):
        if column not in table.column_names:
            raise ToolError("등록된 원본 대문자 컬럼명을 사용하세요.")
        return sql.Identifier(db.settings.identifier(column))

    async def query(
        columns: Annotated[list[StrictStr] | None, Field(min_length=1)] = None,
        filters: list[RowFilter] | None = None,
        order_by: list[RowOrder] | None = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=1000)] = 100,
        offset: Annotated[int, Field(strict=True, ge=0)] = 0,
        allowed_tables: _SCOPE = None,
    ) -> QueryRows:
        _require_scope((table.name,), allowed_tables)
        selected = sql.SQL(", ").join(identifier(name) for name in (columns or table.column_names))
        relation = sql.Identifier(db.settings.schema, db.settings.identifier(table.name))
        statement = sql.SQL("SELECT {} FROM ONLY {}").format(selected, relation)
        predicates, params = [], []
        for condition in filters or ():
            column = identifier(condition.column)
            operator, value = condition.operator, condition.value
            if operator in {"is_null", "not_null"}:
                if value is not None:
                    raise ToolError("NULL 조건에는 값을 지정할 수 없습니다.")
                predicates.append(sql.SQL("{} IS NULL" if operator == "is_null" else "{} IS NOT NULL").format(column))
            elif operator == "in":
                if not isinstance(value, list) or not value or None in value:
                    raise ToolError("in 조건에는 NULL을 제외한 값 목록을 전달하세요.")
                placeholders = sql.SQL(", ").join(sql.Placeholder() for _ in value)
                predicates.append(sql.SQL("{} IN ({})").format(column, placeholders))
                params.extend(value)
            else:
                if value is None or isinstance(value, list):
                    raise ToolError("비교 조건에는 단일 값을 전달하세요. NULL은 is_null을 사용하세요.")
                predicates.append(sql.SQL("{} {} %s").format(column, sql.SQL(_COMPARISONS[operator])))
                params.append(value)
        if any(isinstance(value, float) and not math.isfinite(value) for value in params):
            raise ToolError("필터에는 유한한 수를 전달하세요.")
        if predicates:
            statement += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(predicates)
        order = [sql.SQL("{} {} NULLS LAST").format(identifier(key.column), sql.SQL(key.direction.upper()))
                 for key in order_by or ()]
        statement += sql.SQL(" ORDER BY {} LIMIT %s OFFSET %s").format(sql.SQL(", ").join([*order, sql.SQL("ctid")]))
        try:
            return await db.query_result(statement, [*params, limit, offset], store)
        except (QueryError, OSError) as exc:
            raise ToolError(str(exc) if isinstance(exc, QueryError) else "조회 결과 파일을 저장할 수 없습니다.") from None

    return query


def _report_handler(db, report, store):
    model = create_model("ReportCriteria", __config__=ConfigDict(extra="forbid"), **{
        name: (_PARAM_TYPES[kind], ...) for name, kind in report["parameters"].items()
    })
    schema = sql.Identifier(db.settings.schema).as_string()
    statement = report["sql"].replace("__dw_schema__.", f"{schema}.")

    async def query(criteria, allowed_tables: _SCOPE = None) -> QueryRows:
        _require_scope(report["tables"], allowed_tables)
        values = criteria.model_dump()
        if any(isinstance(value, Decimal) and (not value.is_finite() or len(str(value)) > _NUMERIC_LENGTH)
               for value in values.values()):
            raise ToolError("수치 조건의 크기 또는 자료형을 확인하세요.")
        params = [values[name] for name in report["bindings"]]
        try:
            return await db.query_result(statement, params, store, raw=True)
        except (QueryError, OSError) as exc:
            raise ToolError(str(exc) if isinstance(exc, QueryError) else "조회 결과 파일을 저장할 수 없습니다.") from None

    query.__annotations__["criteria"] = model
    return query


def register_business_tools(server, db, catalog, store, annotations):
    table_names = {table.name for table in catalog}
    for table in catalog:
        server.add_tool(
            _table_handler(db, table, store), name=f"get_{table.name.lower()}_rows",
            description=_description((table.name,), f"{table.description} 컬럼 {', '.join(table.column_names)}."),
            annotations=annotations, structured_output=True,
        )
    definitions = json.loads((PROJECT_ROOT / "dataset/reports.json").read_text(encoding="utf-8"))
    fragments = definitions["fragments"]
    for report in definitions["reports"]:
        if not set(report["tables"]) <= table_names:
            continue
        if not re.fullmatch(r"report_[a-z0-9_]{1,57}", report["name"]):
            raise ValueError("유효하지 않은 업무 도구 이름입니다.")
        report["sql"] = re.sub(r"\{\{([a-z_0-9]+)\}\}", lambda match: fragments[match[1]], report["sql"])
        server.add_tool(
            _report_handler(db, report, store), name=report["name"],
            description=_description(report["tables"], report["description"]),
            annotations=annotations, structured_output=True,
        )
