#!/bin/bash
set -euo pipefail

usage() {
  printf 'Usage: %s\n' "$0"
  printf '  POST evaluation cases to /agent/chat and download complete results.\n'
  printf '  BASE_URL  Agent server URL (default: http://localhost:2721)\n'
  printf '  PROVIDER  local, openai, or openrouter (default: openrouter)\n'
  printf '  DATASET   small, full, or an input JSON path (default: small)\n'
  printf '  TABLE_SCOPE_FILE  Explicit case-to-table scope manifest (optional)\n'
  printf '  CHECK_RESULTS     Compare complete rows with the input answers when set to 1\n'
  printf '  Omit table_name in a case to use the full table scope when TABLE_SCOPE_FILE is unset.\n'
  printf '  Saves input answers as gold_answer in tests/results/mcp_based_gen_sql_test.json.\n'
  printf '  Updates the result file after each completed case.\n'
  printf '  Saves the POST round-trip time in seconds as elapsed_time.\n'
}

save_results() {
  python3 - "$dataset_file" "$records_file" "$1" > "$work_dir/result.json" <<'PY'
import json
import sys

completed_count = int(sys.argv[3])
with open(sys.argv[1], encoding="utf-8") as dataset:
    cases = json.load(dataset)
with open(sys.argv[2], encoding="utf-8") as records:
    results = [json.loads(line) for line in records]
if len(results) != completed_count:
    raise SystemExit("완료 문항 수와 저장할 결과 수가 다릅니다.")

for case, result in zip(cases[:completed_count], results, strict=True):
    if case["id"] != result["id"]:
        raise SystemExit("평가 데이터와 결과의 문항 순서가 다릅니다.")
    result["gold_answer"] = case["answer"]

json.dump(results, sys.stdout, ensure_ascii=False, allow_nan=False, indent=2)
print()
PY
  mv -fT -- "$work_dir/result.json" "$output_file"
}

if [[ $# -eq 1 && ( "$1" == '-h' || "$1" == '--help' ) ]]; then
  usage
  exit 0
fi
if [[ $# -ne 0 ]]; then
  usage >&2
  exit 1
fi

for executable in curl jq dirname mkdir mktemp mv rm cp python3; do
  if ! command -v "$executable" >/dev/null 2>&1; then
    printf '필요한 명령어를 찾을 수 없습니다: %s\n' "$executable" >&2
    exit 1
  fi
done

tests_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
case "${DATASET:-small}" in
  small) input_file="$tests_dir/test_doc/random_test.json" ;;
  full) input_file="$tests_dir/test_doc/random_test.json" ;;
  *) input_file="$DATASET" ;;
esac
output_file="$tests_dir/results/mcp_based_gen_sql_test.json"
base_url="${BASE_URL:-http://localhost:2721}"
provider="${PROVIDER:-openai}"
endpoint="${base_url%/}/agent/chat"

case "$provider" in
  local|openai|openrouter) ;;
  *)
    printf '지원하지 않는 PROVIDER입니다: %s\n' "$provider" >&2
    exit 1
    ;;
esac

if [[ ! -f "$input_file" || ! -r "$input_file" ]]; then
  printf '평가 데이터 파일을 읽을 수 없습니다: %s\n' "$input_file" >&2
  exit 1
fi

work_dir=$(mktemp -d -- "$tests_dir/.gen_sql.XXXXXX")
trap 'rm -rf -- "$work_dir"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

dataset_file="$work_dir/dataset.json"
cp -- "$input_file" "$dataset_file"

scope_file="${TABLE_SCOPE_FILE:-$work_dir/no_scope.json}"
if [[ -z "${TABLE_SCOPE_FILE:-}" ]]; then
  printf '{}\n' > "$scope_file"
fi
if ! jq -ces --slurpfile scope "$scope_file" --arg explicit "${TABLE_SCOPE_FILE:-}" '
  def nonblank: type == "string" and test("[^[:space:]]");
  def valid_tables: type == "array" and all(.[]; nonblank);
  def valid_case:
    type == "object" and (.id | nonblank) and (.db | nonblank) and (.query | nonblank)
    and ((has("table_name") | not) or (.table_name | valid_tables));
  if length == 1 and (.[0] | type == "array" and length > 0 and all(.[]; valid_case)) then
    .[0][]
    | if has("answer") then {id, db, query} + (if has("table_name") then {table_name} else {} end)
      else error("입력 문항 \(.id)에 answer 키가 없습니다.") end
    | if $explicit == "" then . else
        ($scope[0][.id] | if type == "object" then .table_name else . end) as $tables
        | if ($tables | valid_tables) then .table_name = $tables
          else error("명시한 범위 파일에 문항 테이블 목록이 없습니다.") end
      end
  else
    error("평가 데이터는 id, db, query를 가진 문항 배열이어야 하며 table_name을 지정하는 경우 테이블명 배열이어야 합니다.")
  end
' "$dataset_file" > "$work_dir/cases.jsonl"; then
  printf '평가 데이터 검증 실패: %s\n' "$input_file" >&2
  exit 1
fi

mapfile -t cases < "$work_dir/cases.jsonl"
response_file="$work_dir/response.json"
records_file="$work_dir/records.jsonl"
index=0
artifact_dir=''
mkdir -p -- "$tests_dir/results"
SECONDS=0

printf 'POST %s (%s, %d문항)\n' "$endpoint" "$provider" "${#cases[@]}"
for item in "${cases[@]}"; do
  index=$((index + 1))
  id=$(jq -r '.id' <<< "$item")
  request=$(jq -c --arg provider "$provider" '
    with_entries(select(.key == "query" or .key == "table_name")) + {provider: $provider}
  ' <<< "$item")
  : > "$response_file"

  transport_error=''
  http_status=null
  metrics=$(curl --disable --silent --show-error --globoff \
    --proto '=http,https' --connect-timeout 10 --max-time 200 \
    --request POST \
    --header 'Content-Type: application/json' \
    --header 'Accept: application/json' \
    --data-binary "$request" \
    --output "$response_file" \
    --write-out '%{http_code} %{time_total}' \
    -- "$endpoint") || transport_error="요청 전송 실패 (curl 종료 코드 $?)"
  read -r http_code request_time <<< "$metrics"
  if [[ -z "$transport_error" ]]; then
    if [[ "$http_code" =~ ^[1-9][0-9]{2}$ ]]; then
      http_status=$http_code
    fi
    printf '[%d/%d] %s HTTP %s (%s초)\n' "$index" "${#cases[@]}" "$id" "$http_code" "$request_time"
  else
    printf '[%d/%d] %s %s\n' "$index" "${#cases[@]}" "$id" "$transport_error" >&2
  fi

  answer_file=''
  download_url=$(jq -r 'try .data.result.download_url | strings' "$response_file" 2>/dev/null || true)
  if [[ -n "$download_url" && "$http_status" == 200 ]]; then
    if [[ ! "$download_url" =~ ^/agent/results/[a-f0-9]{32}$ ]]; then
      transport_error='유효하지 않은 결과 다운로드 경로입니다.'
    else
      if [[ -z "$artifact_dir" ]]; then
        artifact_dir=$(mktemp -d -- "$tests_dir/results/rows.XXXXXX")
      fi
      if curl --disable --fail --silent --show-error --proto '=http,https' \
        --connect-timeout 10 --max-time 200 --output "$work_dir/answer.ndjson" -- "${base_url%/}$download_url"; then
        row_count=$(jq -r '.data.result.row_count' "$response_file")
        if jq -ner --argjson expected "$row_count" '
          reduce inputs as $row ({count: 0, width: null};
            if ($row | type == "array" and length > 0 and all(.[]; type != "array" and type != "object"))
                and (.width == null or .width == ($row | length))
            then .count += 1 | .width = ($row | length) else error("invalid NDJSON row") end)
          | .count == $expected' "$work_dir/answer.ndjson" >/dev/null; then
          mv -- "$work_dir/answer.ndjson" "$artifact_dir/$index.ndjson"
          answer_file="${artifact_dir##*/}/$index.ndjson"
        else
          transport_error='다운로드한 결과의 행 형식이나 개수가 일치하지 않습니다.'
        fi
      else
        transport_error='전체 결과를 다운로드할 수 없습니다.'
      fi
    fi
  fi

  jq -c --argjson http_status "$http_status" --arg transport_error "$transport_error" --arg answer_file "$answer_file" \
    --arg request_time "$request_time" --rawfile body "$response_file" '
    def failure($message): {answer: null, status: "error", msg: $message};
    def response_message($response; $fallback):
      if ($response | type) == "object" then
        ($response.msg | strings | select(length > 0)) // $fallback
      else $fallback end;
    def answer_cell:
      if type == "number" then isfinite and (isnan | not)
      else type != "array" and type != "object" end;
    def answer_rows:
      if type == "array" then
        ((.[0] | arrays | length) // 0) as $width
        | all(.[]; type == "array" and length > 0 and length == $width and all(.[]; answer_cell))
      else false end;

    (try ($body | fromjson) catch null) as $response
    | . + {
      http_status: $http_status,
      elapsed_time: (($request_time | tonumber? | select(isfinite and (isnan | not) and . >= 0)) // null)
    } + (
      if $transport_error != "" then failure($transport_error)
      elif $http_status == null then failure("HTTP 상태를 확인할 수 없습니다.")
      elif $http_status < 200 or $http_status >= 300 then
        failure(response_message($response; "HTTP \($http_status)"))
      elif ($response | type) != "object" then failure("Agent 응답이 JSON 객체가 아닙니다.")
      elif $response.status != "success" then failure(response_message($response; "Agent 요청 실패"))
      elif ($response.msg | type) != "string"
           or ($response.data | type) != "object"
           or ($response.data.answer | answer_rows | not) then
        failure("Agent 응답의 결과 행 배열 형식이 올바르지 않습니다.")
      else {answer: $response.data.answer, status: "success", msg: $response.msg}
           + (if $answer_file == "" then {} else {answer_file: $answer_file, row_count: $response.data.result.row_count} end)
      end
    )
  ' <<< "$item" >> "$records_file"
  save_results "$index"
done

failures=$(jq -s '[.[] | select(.status == "error")] | length' "$records_file")

printf '%d문항 처리 완료 (오류 %d건, %d초)\n' "$index" "$failures" "$SECONDS"
printf '결과 저장: %s\n' "$output_file"
if [[ "$failures" -gt 0 ]]; then
  exit 1
fi
if [[ "${CHECK_RESULTS:-0}" == 1 ]]; then
  python3 "$tests_dir/scripts/compare_answers.py" "$dataset_file" "$output_file"
fi
