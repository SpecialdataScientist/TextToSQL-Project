#!/bin/bash
set -euo pipefail

# Edit these defaults here. Environment variables can override them for a run.
export DEFAULT_PROVIDER="openrouter"
export DEFAULT_BASE_URL="http://127.0.0.1:2721"
export DEFAULT_DATASET="tests/test_doc/random_test.json"
export DEFAULT_CHECK_RESULTS="0"

exec python3 - "${BASH_SOURCE[0]}" "$@" <<'PY'
import argparse
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import urlsplit


TESTS_DIR = Path(sys.argv[1]).resolve().parents[1]
RESULTS_DIR = TESTS_DIR / "results"
OUTPUT = RESULTS_DIR / "base_gen_sql_test.json"
COMPARE = TESTS_DIR.parents[1] / "text_to_sql_agent/tests/scripts/compare_answers.py"
DOWNLOAD_PATH = re.compile(r"/base/results/[0-9a-f]{32}")


def valid_row(row, width):
    return isinstance(row, list) and len(row) == width and all(
        cell is None or type(cell) in (str, bool, int)
        or (type(cell) is float and math.isfinite(cell))
        for cell in row
    )


def valid_rows(rows):
    if not isinstance(rows, list):
        return False
    if not rows:
        return True
    return isinstance(rows[0], list) and bool(rows[0]) and all(
        valid_row(row, len(rows[0])) for row in rows
    )


def load_cases(dataset_text):
    cases = json.loads(dataset_text)
    if not isinstance(cases, list) or not cases:
        raise ValueError("평가 데이터는 비어 있지 않은 문항 배열이어야 합니다.")
    ids = set()
    for index, case in enumerate(cases, 1):
        if not isinstance(case, dict) or any(
            not isinstance(case.get(key), str) or not case[key].strip()
            for key in ("id", "db", "query")
        ):
            raise ValueError(f"{index}번 문항에는 id, db, query가 필요합니다.")
        if "table_name" in case:
            tables = case["table_name"]
            if not isinstance(tables, list) or not tables or any(
                not isinstance(table, str) or not table.strip() for table in tables
            ):
                raise ValueError(f"{case['id']}: table_name은 비어 있지 않은 테이블명 배열이어야 합니다.")
        if not valid_rows(case.get("answer")):
            raise ValueError(f"{case['id']}: answer는 조회 결과 행 배열이어야 합니다.")
        if case["id"] in ids:
            raise ValueError(f"중복된 문항 ID입니다: {case['id']}")
        ids.add(case["id"])
    return cases


def request(url, output, payload=None):
    args = ["curl", "--disable", "--silent", "--show-error", "--globoff", "--proto", "=http,https",
            "--connect-timeout", "10", "--max-time", "200", "--output", str(output),
            "--write-out", "%{http_code} %{time_total}"]
    if payload is not None:
        args.extend(["--header", "Content-Type: application/json", "--header", "Accept: application/json",
                     "--data-binary", "@-"])
    completed = subprocess.run([*args, "--", url], input=payload, encoding="utf-8",
                               stdout=subprocess.PIPE, check=False)
    try:
        status, elapsed = completed.stdout.split()
        return int(status) or None, float(elapsed), completed.returncode
    except ValueError:
        return None, None, completed.returncode


def parse_response(path, http_status):
    try:
        response = json.loads(path.read_bytes())
    except (ValueError, FileNotFoundError):
        response = None
    message = response.get("msg") if isinstance(response, dict) else None
    message = message if isinstance(message, str) else ""
    if http_status is None:
        raise ValueError("HTTP 상태를 확인할 수 없습니다.")
    if not 200 <= http_status < 300:
        raise ValueError(message or f"HTTP {http_status}")
    if not isinstance(response, dict):
        raise ValueError("Base 응답이 JSON 객체가 아닙니다.")
    if response.get("status") != "success":
        raise ValueError(message or "Base 요청이 실패했습니다.")

    data = response.get("data")
    metadata = response.get("meta_data")
    if not isinstance(data, dict) or not isinstance(data.get("generated_sql"), str) or not (
        isinstance(metadata, list) and metadata and isinstance(metadata[0], dict)
    ):
        raise ValueError("Base 응답에 생성 SQL 또는 결과 메타데이터가 없습니다.")
    rows = data.get("rows")
    columns = metadata[0].get("columns")
    row_count = metadata[0].get("row_count")
    download_url = metadata[0].get("download_url")
    if not isinstance(columns, list) or not columns or not all(isinstance(col, str) for col in columns) or not (
        isinstance(rows, list) and all(valid_row(row, len(columns)) for row in rows)
    ):
        raise ValueError("Base 응답의 결과 행 형식이 올바르지 않습니다.")
    if type(row_count) is not int or row_count < len(rows) or (download_url is None and row_count != len(rows)):
        raise ValueError("Base 응답의 결과 행 개수가 일치하지 않습니다.")
    if download_url is not None and (not isinstance(download_url, str) or not DOWNLOAD_PATH.fullmatch(download_url)):
        raise ValueError("유효하지 않은 결과 다운로드 경로입니다.")
    return data, row_count, len(columns), download_url, message or "success"


def download_rows(url, pending, destination, expected_count, width):
    pending.unlink(missing_ok=True)
    status, _, exit_code = request(url, pending)
    if exit_code or status is None or not 200 <= status < 300:
        raise ValueError("전체 결과를 다운로드할 수 없습니다.")
    count = 0
    try:
        with pending.open(encoding="utf-8") as stream:
            for line in stream:
                if not valid_row(json.loads(line), width):
                    raise ValueError
                count += 1
    except (ValueError, FileNotFoundError):
        raise ValueError("다운로드한 전체 결과의 행 형식이 올바르지 않습니다.") from None
    if count != expected_count:
        raise ValueError("다운로드한 전체 결과의 행 개수가 일치하지 않습니다.")
    destination.parent.mkdir(exist_ok=True)
    pending.replace(destination)


def run_case(case, provider, base_url, work_dir, artifact):
    scope = {"table_name": case["table_name"]} if "table_name" in case else {}
    payload = json.dumps({"query": case["query"], **scope, "provider": provider})
    response_path = work_dir / "response.json"
    response_path.unlink(missing_ok=True)
    status, elapsed, exit_code = request(f"{base_url}/base/chat", response_path, payload)
    record = {key: case[key] for key in ("id", "db", "query")}
    record.update(scope, gold_answer=case["answer"], http_status=status, elapsed_time=elapsed)
    try:
        if exit_code:
            raise ValueError(f"요청 전송 실패 (curl 종료 코드 {exit_code})")
        data, row_count, width, download_url, message = parse_response(response_path, status)
        record["generated_sql"] = data["generated_sql"]
        if download_url is not None:
            download_rows(f"{base_url}{download_url}", work_dir / "answer.ndjson", artifact, row_count, width)
            record["answer_file"] = artifact.relative_to(RESULTS_DIR).as_posix()
        record.update(status="success", msg=message, answer=data["rows"], row_count=row_count)
    except ValueError as error:
        record.update(status="error", msg=str(error), answer=None)
    return record


def write_records(stream, records):
    json.dump(records, stream, ensure_ascii=False, allow_nan=False, indent=2)
    stream.write("\n")


def main():
    default_provider = os.environ["DEFAULT_PROVIDER"]
    default_base_url = os.environ["DEFAULT_BASE_URL"]
    default_dataset = os.environ["DEFAULT_DATASET"]
    default_check_results = os.environ["DEFAULT_CHECK_RESULTS"]

    parser = argparse.ArgumentParser(prog=Path(sys.argv[1]).name,
        description="Send evaluation cases to /base/chat and download complete results.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Environment:
  BASE_URL       Base server URL (default: {default_base_url})
  PROVIDER       local, openai, or openrouter (default: {default_provider})
  DATASET        Input JSON path (default: {default_dataset})
  CHECK_RESULTS  Compare result rows with expected answers when set to 1 (default: {default_check_results})
Omit table_name in a case to use the full table scope.
Output: tests/results/base_gen_sql_test.json""",
    )
    parser.parse_args(sys.argv[2:])
    if not shutil.which("curl"):
        parser.error("필요한 명령어를 찾을 수 없습니다: curl")
    dataset_override = os.environ.get("DATASET")
    dataset = Path(dataset_override) if dataset_override else TESTS_DIR.parent / default_dataset
    provider = os.environ.get("PROVIDER") or default_provider
    if provider not in {"local", "openai", "openrouter"}:
        parser.error(f"지원하지 않는 PROVIDER입니다: {provider}")
    base_url = (os.environ.get("BASE_URL") or default_base_url).rstrip("/")
    check_results = os.environ.get("CHECK_RESULTS") or default_check_results
    try:
        parts = urlsplit(base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.query or parts.fragment:
            raise ValueError
    except ValueError:
        parser.error("BASE_URL은 쿼리나 프래그먼트가 없는 HTTP(S) URL이어야 합니다.")
    try:
        dataset_text = dataset.read_text(encoding="utf-8")
        cases = load_cases(dataset_text)
    except (OSError, ValueError) as error:
        parser.error(f"평가 데이터 검증 실패 ({dataset}): {error}")

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    records = []
    print(f"POST {base_url}/base/chat ({provider}, {len(cases)}문항)", flush=True)
    with TemporaryDirectory(prefix=".gen_sql.", dir=RESULTS_DIR) as directory:
        work_dir = Path(directory)
        artifacts = RESULTS_DIR / work_dir.name.replace(".gen_sql.", "rows.", 1)
        for index, case in enumerate(cases, 1):
            record = run_case(case, provider, base_url, work_dir, artifacts / f"{index}.ndjson")
            records.append(record)
            pending_output = work_dir / "results.json"
            with pending_output.open("w", encoding="utf-8") as stream:
                write_records(stream, records)
            pending_output.replace(OUTPUT)
            print(f"[{index}/{len(cases)}] {case['id']} {record['status']}: {record['msg']}", flush=True)

        failures = sum(record["status"] == "error" for record in records)
        print(f"{len(records)}문항 처리 완료 (오류 {failures}건)\n결과 저장: {OUTPUT}", flush=True)
        if failures or check_results != "1":
            return int(bool(failures))

        dataset_snapshot = work_dir / "dataset.json"
        dataset_snapshot.write_text(dataset_text, encoding="utf-8")
        # Keep comparison tied to this run while preserving paths relative to RESULTS_DIR.
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=RESULTS_DIR, prefix=".compare.") as stream:
            write_records(stream, records)
            stream.flush()
            return subprocess.run([sys.executable, str(COMPARE), str(dataset_snapshot), stream.name],
                                  check=False).returncode


try:
    raise SystemExit(main())
except KeyboardInterrupt:
    raise SystemExit(130) from None
PY
