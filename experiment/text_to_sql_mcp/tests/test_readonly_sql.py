import pytest

from column_mcp.readonly_sql import InvalidSQL, validate_readonly_query


def test_qualifies_physical_tables_and_keeps_ctes_and_parameters():
    query = validate_readonly_query(
        "WITH terms AS (SELECT year, units FROM courses WHERE department = $1) "
        "SELECT year, EXP(AVG(LN(units))) FROM terms GROUP BY year ORDER BY 2 DESC",
        'odd"schema', {"courses"}, 1,
    )
    assert query.tables == ("courses",)
    assert 'FROM ONLY "odd""schema".courses' in query.sql
    assert "FROM terms GROUP BY year" in query.sql
    assert "$1" in query.sql


def test_handles_nested_cte_scope_and_quoted_table_name():
    query = validate_readonly_query(
        'WITH a AS (SELECT id FROM "COURSES"), b AS (SELECT id FROM a) '
        'SELECT id, ROW_NUMBER() OVER (ORDER BY id) FROM b WHERE EXISTS (SELECT 1 FROM a)',
        "public", {"COURSES"}, 0,
    )
    assert 'FROM ONLY public."COURSES"' in query.sql
    assert query.tables == ("COURSES",)


@pytest.mark.parametrize("statement,parameter_count", [
    ("DELETE FROM courses", 0),
    ("SELECT * FROM courses; SELECT * FROM courses", 0),
    ("WITH gone AS (DELETE FROM courses RETURNING *) SELECT * FROM gone", 0),
    ("SELECT * INTO duplicate FROM courses", 0),
    ("SELECT * FROM courses FOR UPDATE", 0),
    ("SELECT * FROM other.courses", 0),
    ("SELECT * FROM pg_catalog.pg_class", 0),
    ("SELECT * FROM forbidden", 0),
    ("SELECT * FROM courses WHERE EXISTS (SELECT 1 FROM forbidden)", 0),
    ("WITH x AS (SELECT * FROM forbidden) SELECT * FROM courses", 0),
    ("WITH x AS (WITH hidden AS (SELECT * FROM courses) SELECT * FROM hidden) SELECT * FROM hidden", 0),
    ("SELECT unlisted(id) FROM courses", 0),
    ("SELECT other.avg(units) FROM courses", 0),
    ("SELECT id::other.data FROM courses", 0),
    ("SELECT a.id FROM courses a CROSS JOIN generate_series(1, 10)", 0),
    ("SELECT id FROM courses WHERE id = $2", 2),
    ("SELECT id FROM courses WHERE id = $1", 0),
    ("SELECT id FROM courses WHERE id = '$1'", 1),
    ("SELECT 1", 0),
    ("", 0),
])
def test_rejects_statements_outside_the_readonly_query_contract(statement, parameter_count):
    with pytest.raises(InvalidSQL):
        validate_readonly_query(statement, "public", {"courses"}, parameter_count)
