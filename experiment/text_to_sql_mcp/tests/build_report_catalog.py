"""Prepare parameterized report definitions and test-only coverage inputs for review.

Run from the experiment directory. The MCP server loads the reviewed report
definitions and has no dependency on the benchmark files or this script.
"""

from collections import Counter
from collections.abc import Iterable
from hashlib import sha256
import json
from pathlib import Path
import re

from pglast import ast, parse_sql
from pglast.stream import RawStream


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "text_to_sql_db/dataset/db_schema.json"
QUESTIONS = ROOT / "text_to_sql_agent/tests/test_doc/mcp_based_gen_sql_test.json"
REFERENCE = ROOT / "text_to_sql_db/tests/test_doc/get_gold_answer.json"


def nodes(value) -> Iterable[ast.Node]:
    if isinstance(value, ast.Node):
        yield value
        for field in value:
            yield from nodes(getattr(value, field))
    elif isinstance(value, tuple):
        for item in value:
            yield from nodes(item)


def literal(node):
    value = node.val if isinstance(node, ast.A_Const) and not node.isnull else None
    if isinstance(value, ast.String):
        return "text", value.sval
    if isinstance(value, ast.Integer):
        return "integer", value.ival
    if isinstance(value, ast.Float):
        return "numeric", value.fval
    if isinstance(value, ast.Boolean):
        return "boolean", value.boolval
    return None


def label(node) -> str:
    if isinstance(node, ast.ColumnRef):
        last = node.fields[-1]
        if isinstance(last, ast.String):
            return last.sval
    if isinstance(node, ast.FuncCall) and node.args:
        return label(node.args[0])
    return "value"


_DOMAIN = {
    "fclt": "facility", "space": "space", "student": "student", "mit": "student",
    "library": "library", "tip": "material", "academic": "academic_year", "iap": "iap",
    "sis": "department", "cis": "course", "subject": "subject", "course": "course",
}
_TOPICS = {"avg": "평균", "count": "개수", "exp": "기하평균", "stddev": "표준편차", "stddev_samp": "표본 표준편차",
           "variance": "분산", "sum": "합계", "rank": "순위", "row_number": "순위", "dense_rank": "순위",
           "max": "최댓값", "min": "최솟값"}


def prepare(statement: str, tables: set[str]):
    root = parse_sql(statement)[0].stmt
    parts = list(nodes(root))
    local_names = {part.ctename for part in parts if isinstance(part, ast.CommonTableExpr)}
    relations = sorted({part.relname for part in parts if isinstance(part, ast.RangeVar)} - local_names)
    assert set(relations) <= tables and relations
    for part in parts:
        if isinstance(part, ast.RangeVar) and part.relname in relations:
            part.schemaname = "__dw_schema__"
    parameters = {}
    values = {}
    bindings = []
    by_value = {}
    conditions = []

    def replace(value, field):
        if isinstance(value, tuple):
            return tuple(replace(item, field) for item in value)
        info = literal(value)
        if info is None:
            return value
        kind, item = info
        key = field, kind, item
        if key not in by_value:
            name, suffix = field, 2
            while name in parameters:
                name = f"{field}_{suffix}"
                suffix += 1
            by_value[key] = name
            parameters[name] = kind
            values[name] = item
        bindings.append(by_value[key])
        reference = ast.ParamRef(number=len(bindings))
        if kind == "text":
            return reference
        cast = {"integer": "int4", "numeric": "numeric", "boolean": "bool"}[kind]
        return ast.TypeCast(arg=reference, typeName=ast.TypeName(names=(ast.String(sval=cast),), typemod=-1))

    for part in parts:
        if isinstance(part, ast.A_Expr):
            operators = tuple(n.sval for n in part.name or ())
            if operators and operators[-1] in {"=", "<>", "!=", ">", "<", ">=", "<=", "~~", "~~*", "!~~", "!~~*"}:
                if part.lexpr is not None:
                    before = len(bindings)
                    operator = operators[-1]
                    prefix = {"<>": "excluded_", "!=": "excluded_", ">": "min_", ">=": "min_",
                              "<": "max_", "<=": "max_", "~~": "pattern_", "~~*": "pattern_"}.get(operator, "")
                    part.rexpr = replace(part.rexpr, prefix + label(part.lexpr))
                    part.lexpr = replace(part.lexpr, label(part.rexpr))
                    if len(bindings) > before:
                        conditions.append(f"{label(part.lexpr)} {operator} {', '.join(bindings[before:])}")
        if isinstance(part, ast.SelectStmt) and literal(part.limitCount):
            part.limitCount = replace(part.limitCount, "top_n")

    selected = [target.name or label(target.val) for target in root.targetList or ()]
    focus = next((name for name in selected if name != "value"), "rows")
    category = next((_DOMAIN[name.split("_")[0]] for name in relations if name.split("_")[0] in _DOMAIN), "dw")
    signals = []
    topics = set()
    for part in parts:
        if isinstance(part, ast.FuncCall):
            detailed = RawStream()(part)
            if len(detailed) <= 90 and detailed not in signals:
                signals.append(detailed)
            if (name := part.funcname[-1].sval) in _TOPICS:
                topics.add(_TOPICS[name])
    description = f"Returns {', '.join(selected)}. Uses {', '.join(relations)}."
    if signals:
        description += f" Measures: {', '.join(signals[:8])}."
    if conditions:
        description += f" Filters: {', '.join(dict.fromkeys(conditions))}."
    if topics:
        description += f" {', '.join(sorted(topics))}."
    template = RawStream()(root)
    fingerprint = json.dumps([template, parameters, bindings], sort_keys=True)
    short = sha256(fingerprint.encode()).hexdigest()[:10]
    name = f"report_{category}_{re.sub(r'[^a-z0-9_]', '_', focus.lower())[:24]}_{short}"
    return {
        "name": name, "description": description, "tables": [name.upper() for name in relations],
        "sql": template, "parameters": parameters, "bindings": bindings,
    }, values


def share_sql_fragments(reports):
    counts = Counter()
    for report in reports:
        fragments = set()
        for part in nodes(parse_sql(report["sql"])):
            if isinstance(part, (ast.JoinExpr, ast.FuncCall)):
                fragment = RawStream()(part)
                if len(fragment) >= 24 and fragment in report["sql"]:
                    fragments.add(("join" if isinstance(part, ast.JoinExpr) else "measure", fragment))
        counts.update(fragments)
    shared = sorted((item for item, count in counts.items() if count >= 2), key=lambda item: (-len(item[1]), item))
    definitions = {}
    for report in reports:
        original = statement = report["sql"]
        for category, fragment in shared:
            if fragment in statement:
                name = f"{category}_{sha256(fragment.encode()).hexdigest()[:12]}"
                definitions[name] = fragment
                statement = statement.replace(fragment, "{{" + name + "}}")
        assert re.sub(r"\{\{([a-z_0-9]+)\}\}", lambda match: definitions[match[1]], statement) == original
        report["sql"] = statement
    return {"fragments": definitions, "reports": reports}


def main():
    catalog = {table["table_name"].lower() for table in json.loads(SOURCE.read_text())}
    sql_by_id = {case["id"]: case["sql"] for case in json.loads(REFERENCE.read_text())}
    reports = {}
    test_cases = {}
    for case in json.loads(QUESTIONS.read_text()):
        definition, values = prepare(sql_by_id[case["id"]], catalog)
        reports[definition["name"]] = definition
        test_cases[case["id"]] = {"tool": definition["name"], "criteria": values, "table_name": definition["tables"]}
    destinations = (
        (ROOT / "text_to_sql_mcp/dataset/reports.json", share_sql_fragments(sorted(reports.values(), key=lambda report: report["name"]))),
        (ROOT / "text_to_sql_mcp/tests/report_cases.json", test_cases),
    )
    for path, value in destinations:
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(reports)} parameterized reports for {len(test_cases)} coverage cases")


if __name__ == "__main__":
    main()
