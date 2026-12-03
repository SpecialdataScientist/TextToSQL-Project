#!/usr/bin/env bash
set -euo pipefail

project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
input_file="$project_dir/tests/test_doc/get_gold_answer.json"

runner=$(cat <<'PY'
from datetime import date, time
from decimal import Decimal
import json
import math
import os
import sys

import psycopg
from psycopg import sql


PREVIEW_ROWS = 20


def encode_value(value):
    if isinstance(value, Decimal):
        if value.is_finite():
            return str(value)
        value = str(value)
    elif isinstance(value, (date, time)):
        value = value.isoformat()
    elif isinstance(value, float) and not math.isfinite(value):
        value = str(value)
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def encode_row(row):
    return "[" + ",".join(encode_value(value) for value in row) + "]"


def write_answers(connection, queries):
    output = sys.stdout
    output.write("[\n")
    with connection.cursor() as cursor:
        for index, item in enumerate(queries, start=1):
            query_id = item["id"]
            if index > 1:
                output.write(",\n")
            output.write('  {"id": ' + json.dumps(query_id, ensure_ascii=False) + ', "answer": [')
            try:
                for row_index, row in enumerate(cursor.stream(item["sql"], (), size=128)):
                    if row_index:
                        output.write(",")
                    output.write(encode_row(row))
            except psycopg.Error as exc:
                raise SystemExit(f"{query_id} 실행 실패 (SQLSTATE={exc.sqlstate or 'query'})") from None
            except (TypeError, ValueError) as exc:
                raise SystemExit(f"{query_id} 결과를 JSON으로 변환할 수 없습니다 ({type(exc).__name__}).") from None
            output.write("]}")
            if index % 250 == 0 or index == len(queries):
                print(f"조회 완료 {index}/{len(queries)}", file=sys.stderr, flush=True)
    output.write("\n]\n")


def preview_answer(connection, item):
    query_id = item["id"]
    statement = item["sql"]

    try:
        with connection.transaction(), psycopg.RawServerCursor(connection, "gold_preview") as cursor:
            cursor.execute(statement, ())
            rows = cursor.fetchmany(PREVIEW_ROWS + 1)
            columns = [column.name for column in cursor.description]
        answer = ",\n".join(f"    {encode_row(row)}" for row in rows[:PREVIEW_ROWS])
        fields = {
            "id": encode_value(query_id),
            "sql": encode_value(statement),
            "columns": encode_value(columns),
            "answer": f"[\n{answer}\n  ]" if answer else "[]",
            "has_more": encode_value(len(rows) > PREVIEW_ROWS),
        }
    except psycopg.Error as exc:
        raise SystemExit(f"{query_id} 실행 실패 (SQLSTATE={exc.sqlstate or 'query'})") from None
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"{query_id} 결과를 JSON으로 변환할 수 없습니다 ({type(exc).__name__}).") from None

    print("{\n" + ",\n".join(f'  "{name}": {value}' for name, value in fields.items()) + "\n}")


def read_queries():
    try:
        queries = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"입력 JSON {exc.lineno}행을 읽을 수 없습니다.") from None
    if not isinstance(queries, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get("id"), str)
        or not isinstance(item.get("sql"), str)
        or not item["sql"].strip()
        for item in queries
    ):
        raise SystemExit("입력은 id와 sql 문자열을 포함하는 객체 배열이어야 합니다.")
    return queries


preview = sys.argv[1] == "preview"
if preview:
    statement = sys.stdin.read().removesuffix("\n")
    if not statement.strip():
        raise SystemExit("실행할 SQL이 없습니다.")
    item = {"id": sys.argv[2], "sql": statement}
else:
    queries = read_queries()

try:
    with psycopg.connect(
        host="127.0.0.1",
        port=os.environ.get("PGPORT", "5432"),
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        autocommit=True,
        connect_timeout=10,
        options="-c default_transaction_read_only=on -c statement_timeout=30000",
        cursor_factory=psycopg.RawCursor,
    ) as connection:
        schema = os.environ.get("DB_SCHEMA") or "public"
        connection.execute(sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(schema)))
        if preview:
            preview_answer(connection, item)
        else:
            write_answers(connection, queries)
except psycopg.Error as exc:
    raise SystemExit(f"PostgreSQL 연결 또는 세션 설정 실패 (SQLSTATE={exc.sqlstate or 'connection'})") from None
PY
)

query_runner=(
  docker compose --project-directory "$project_dir" --env-file "$project_dir/.env"
  -f "$project_dir/compose.yaml" exec -T -u postgres -e PYTHONUNBUFFERED= db python -c "$runner"
)

if [[ ${1:-} == --preview ]]; then
  exec "${query_runner[@]}" preview "${2:?조회할 SQL ID가 필요합니다.}"
fi

output_dir="$project_dir/tests/results"
output_file="$output_dir/gold_answer.json"
mkdir -p -- "$output_dir"
temporary_output=$(mktemp "$output_dir/.gold_answer.XXXXXX")
trap 'rm -f -- "$temporary_output"' EXIT

"${query_runner[@]}" batch < "$input_file" > "$temporary_output"

mv -fT -- "$temporary_output" "$output_file"
printf '%s\n' "$output_file"
