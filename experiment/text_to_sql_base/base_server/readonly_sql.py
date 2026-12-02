"""Validate and qualify generated PostgreSQL SELECTs using the MCP query guard."""

from dataclasses import dataclass

from pglast import ast, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream


class InvalidSQL(ValueError):
    """A client-facing SQL validation failure."""


@dataclass(frozen=True)
class ReadonlyQuery:
    sql: str
    tables: tuple[str, ...]


_FUNCTIONS = frozenset({
    "abs", "ascii", "avg", "btrim", "ceil", "ceiling", "concat", "concat_ws", "count", "date_part", "date_trunc",
    "dense_rank", "exp", "extract", "floor", "lag", "lead", "length", "ln", "log", "lower", "ltrim", "max",
    "min", "mod", "nullif", "percentile_cont", "percentile_disc", "power", "rank", "regexp_replace", "replace",
    "round", "row_number", "rtrim", "sqrt", "stddev", "stddev_pop", "stddev_samp", "strpos", "substr",
    "substring", "sum", "to_char", "to_date", "to_number", "trim", "upper", "var_pop",
    "var_samp", "variance",
})
_TYPES = frozenset({
    "bool", "bpchar", "date", "float4", "float8", "int2", "int4", "int8", "interval",
    "numeric", "text", "time", "timestamp", "timestamptz", "timetz", "varchar",
})
_OPERATORS = frozenset({
    "+", "-", "*", "/", "%", "^", "=", "<>", "!=", "<", ">", "<=", ">=", "||", "~~", "!~~", "~~*", "!~~*",
    "BETWEEN", "NOT BETWEEN", "BETWEEN SYMMETRIC", "NOT BETWEEN SYMMETRIC",
})
_EXPRESSIONS = (
    ast.Alias, ast.A_ArrayExpr, ast.A_Const, ast.A_Expr, ast.A_Star, ast.Boolean, ast.BooleanTest, ast.BoolExpr,
    ast.CaseExpr, ast.CaseWhen, ast.CoalesceExpr, ast.ColumnRef, ast.Float, ast.FuncCall, ast.GroupingFunc,
    ast.GroupingSet, ast.Integer, ast.JoinExpr, ast.MinMaxExpr, ast.NullTest, ast.ParamRef, ast.RangeSubselect,
    ast.ResTarget, ast.RowExpr, ast.SortBy, ast.String, ast.SubLink, ast.TypeCast, ast.TypeName, ast.WindowDef,
)


def _builtin_name(parts: tuple[ast.String, ...]) -> str:
    names = tuple(part.sval for part in parts)
    return names[-1] if len(names) == 1 or (len(names) == 2 and names[0] == "pg_catalog") else ""


def validate_readonly_query(statement: str, schema: str, allowed_tables: set[str]) -> ReadonlyQuery:
    referenced_tables: set[str] = set()

    def visit(node, ctes: frozenset[str]) -> None:
        if isinstance(node, tuple):
            for item in node:
                visit(item, ctes)
            return
        if not isinstance(node, ast.Node):
            return

        if isinstance(node, ast.SelectStmt):
            if node.intoClause or node.lockingClause:
                raise InvalidSQL("테이블 생성이나 행 잠금을 포함한 SELECT는 허용되지 않습니다.")
            if node.withClause:
                if node.withClause.recursive:
                    raise InvalidSQL("재귀 CTE는 지원하지 않습니다.")
                for cte in node.withClause.ctes:
                    if not isinstance(cte.ctequery, ast.SelectStmt):
                        raise InvalidSQL("CTE에는 읽기 전용 SELECT만 사용할 수 있습니다.")
                    visit(cte.ctequery, ctes)
                    ctes = ctes | {cte.ctename}
        elif isinstance(node, ast.RangeVar):
            if node.catalogname or node.schemaname not in (None, schema):
                raise InvalidSQL("허용된 스키마의 테이블만 조회할 수 있습니다.")
            if node.schemaname is None and node.relname in ctes:
                return
            if node.relname not in allowed_tables:
                raise InvalidSQL("요청 범위의 카탈로그 테이블만 조회할 수 있습니다.")
            referenced_tables.add(node.relname)
            # Fix name resolution and exclude inherited tables outside the validated relation.
            node.schemaname = schema
            node.inh = False
        elif not isinstance(node, _EXPRESSIONS):
            raise InvalidSQL("지원하지 않는 SQL 구문입니다. 읽기 전용 SELECT의 조인·필터·집계를 사용하세요.")

        if isinstance(node, ast.FuncCall) and _builtin_name(node.funcname) not in _FUNCTIONS:
            raise InvalidSQL("허용된 PostgreSQL 내장 함수만 사용할 수 있습니다.")
        if isinstance(node, ast.TypeName) and (node.setof or node.pct_type or _builtin_name(node.names) not in _TYPES):
            raise InvalidSQL("허용된 PostgreSQL 기본 자료형으로만 변환할 수 있습니다.")
        operator = node.name if isinstance(node, ast.A_Expr) else node.useOp if isinstance(node, ast.SortBy) else None
        if operator and _builtin_name(operator) not in _OPERATORS:
            raise InvalidSQL("허용된 PostgreSQL 내장 연산자만 사용할 수 있습니다.")
        if isinstance(node, ast.ParamRef):
            raise InvalidSQL("생성 SQL에 값이 지정되지 않은 자리표시자를 사용할 수 없습니다.")

        for attribute in node:
            if attribute != "withClause":
                visit(getattr(node, attribute), ctes)

    try:
        parsed = parse_sql(statement)
        if len(parsed) != 1 or not isinstance(parsed[0].stmt, ast.SelectStmt):
            raise InvalidSQL("읽기 전용 SELECT 문을 한 개 전달하세요.")
        root = parsed[0].stmt
        visit(root, frozenset())
        if not referenced_tables:
            raise InvalidSQL("조회 범위 내의 카탈로그 테이블을 하나 이상 사용하세요.")
        return ReadonlyQuery(sql=RawStream()(root), tables=tuple(sorted(referenced_tables)))
    except ParseError:
        raise InvalidSQL("SQL이 올바른 PostgreSQL SELECT 문법인지 확인하세요.") from None
    except RecursionError:
        raise InvalidSQL("SQL 중첩이 너무 깊습니다. 쿼리를 단순화하세요.") from None
