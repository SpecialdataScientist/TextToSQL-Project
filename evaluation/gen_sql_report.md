# MCP 기반 Text-to-SQL 평가

BEAVER `dw` 질의 80건을 대상으로 OpenAI와 OpenRouter를 연결한 동일한 Agent·MCP 조회 흐름을 비교했다. 자연어 질문을 받은 LLM이 조회 도구와 인자를 선택하고, MCP가 PostgreSQL에서 SQL을 실행한다. 평가는 실행 결과의 행 배열을 기준 답안과 대조한다. 아래 비교는 2026년 12월 3일에 저장된 두 채점 결과를 사용한다.

## 1. 데이터셋과 평가 범위

- 두 실행은 문항 ID, 질문, 요청 테이블 목록, 기준 답안이 같은 순서로 일치한다. 80건의 입력은 Agent의 `random_test.json`과 일치한다. [80문항 입력](../experiment/text_to_sql_agent/tests/test_doc/random_test.json)
- 80건은 314문항 평가 자료의 부분집합이다. 공통 ID 중 8건은 314문항 파일과 저장된 실행의 기준 답안이 다르므로, 이번 비교에는 두 실행에 공통으로 기록된 `gold_answer`를 사용했다. [314문항 자료](dataset/mcp_based_gen_sql_test.json)
- 요청마다 `table_name`으로 4~50개 테이블을 제공했다. 이 범위에 포함된 테이블만 해당 요청의 조회 도구 검색과 호출에 사용할 수 있다. 두 실행에는 같은 테이블 범위를 적용했다. [테이블 범위 적용 코드](../experiment/text_to_sql_agent/agent_server/mcp_client.py)

## 2. 조회 방식과 실행 조건

| 구성 요소 | 역할 | 인터페이스 |
| --- | --- | --- |
| Agent | 질문을 받아 MCP 도구를 검색하고, LLM이 선택한 도구와 검증된 인자로 조회한다. | `POST /agent/chat`, `GET /agent/results/{result_id}` |
| MCP | 테이블 조회 SQL을 구성하거나 등록된 업무 SQL에 인자를 바인딩한다. | Streamable HTTP `/mcp`, `GET /results/{result_id}` |
| PostgreSQL | BeaverBench DW의 테이블 97개와 컬럼 1,530개를 적재하고 조회를 실행한다. | PostgreSQL 17 |

1. 평가 스크립트가 `query`, `table_name`, `provider`를 Agent에 보낸다. Agent는 요청마다 MCP 세션을 열어 도구 목록을 가져온다. 도구가 사용하는 테이블 전체가 요청 범위에 포함될 때 해당 도구를 검색하고 호출할 수 있다.
2. LLM은 `search_mcp_tools`로 이름과 설명을 검색하고, 도구의 입력 스키마를 확인한 뒤 `call_mcp_tool`로 호출한다. Agent는 인자 형식을 검증하고 테이블 범위를 `allowed_tables`로 전달한다. 수정할 수 있는 인자 오류는 LLM에 반환해 후속 호출에서 정정할 수 있게 한다.
3. `get_<table>_rows`는 단일 테이블의 컬럼, 필터, 정렬, 조회 한도를 받아 `SELECT`를 구성한다. `report_*`는 `criteria`를 받아 등록된 SQL에 값을 바인딩한다. 조인과 집계는 PostgreSQL이 읽기 전용 트랜잭션에서 수행한다.
4. Agent는 성공한 조회의 행을 `data.answer`에 넣는다. 인라인 결과에서는 같은 행의 첫 등장을 남긴다. 큰 결과는 미리보기와 전체 행 수, NDJSON 다운로드 경로를 응답에 포함한다. 기준 답안 준비 스크립트는 PostgreSQL에서 기준 SQL을 실행해 행 배열을 저장한다.

[Agent 실행 코드](../experiment/text_to_sql_agent/agent_server/service.py) · [MCP 조회 도구](../experiment/text_to_sql_mcp/column_mcp/business_tools.py) · [DB 적재 안내](../experiment/text_to_sql_db/README.md) · [기준 답안 준비 코드](../experiment/text_to_sql_db/tests/scripts/get_gold_answer.sh)

| 공급자 | 저장소의 기본 모델 | 기본 호출 옵션 |
| --- | --- | --- |
| OpenAI | `gpt-6-luna` | `reasoning_effort=none` |
| OpenRouter | `deepseek/deepseek-v4-flash-0731` | `temperature=0`, reasoning 비활성화 |

공급자는 저장 결과의 파일명으로 구분했다. 모델명과 호출 옵션은 코드 기본값이며, 평가 당시 적용된 환경 설정은 결과 파일만으로 확인할 수 없다. [Agent 설정](../experiment/text_to_sql_agent/agent_server/config.py) · [공급자별 호출 코드](../experiment/text_to_sql_agent/agent_server/llm.py)

### 조회 예시

**학기 코드 3건 조회.** `table_name`에 `ACADEMIC_TERMS_ALL`을 지정하고 학기 코드의 내림차순 조회를 요청하면, LLM은 다음 인자로 단일 테이블 조회 도구를 호출할 수 있다. MCP는 `term_code`를 선택하고 정렬한 뒤 최대 3행을 반환한다.

```json
{
  "name": "get_academic_terms_all_rows",
  "arguments": {
    "columns": ["TERM_CODE"],
    "order_by": [{"column": "TERM_CODE", "direction": "desc"}],
    "limit": 3
  }
}
```

**2019FA 학기의 학과별 최대 과목 학점 조회.** 314문항 자료의 `dw_480`에 대응하는 등록 도구는 `ACADEMIC_TERMS`와 `SUBJECT_SUMMARY`를 학기 코드로 조인하고, 학과별 `MAX(total_units)`를 계산한다. 기준 답안은 22행이며 각 행은 학과명과 최대 학점 순서다. [업무 SQL 카탈로그](../experiment/text_to_sql_mcp/dataset/reports.json) · [문항별 업무 도구 매핑](../experiment/text_to_sql_mcp/tests/report_cases.json)

```json
{
  "name": "report_academic_year_department_name_24ac624a60",
  "arguments": {"criteria": {"term_code": "2019FA"}}
}
```

## 3. 평가 지표와 결과 JSON

채점기는 `answer`와 `gold_answer`를 비교한다. 행 순서를 무시하고 열 순서와 중복 행의 개수를 보존한다. 기준 답안의 숫자형 열은 10진수로 비교하며, 소수는 유효 숫자 11자리로 정규화한다. 행 수, 열 수, 값 또는 중복 횟수가 다르면 불일치다. 오류 응답이나 비교에 필요한 행이 부족한 경우는 미채점이다. 미리보기만 있어도 보고된 전체 행 수가 기준 답안과 다르면 불일치로 채점한다. [비교 함수](../experiment/text_to_sql_agent/tests/scripts/compare_answers.py) · [평가 스크립트](src/evaluate_text_to_sql_agent.py)

| 지표 | 계산과 의미 |
| --- | --- |
| 채점 가능률 | `evaluated_count / total_count`. 일치 또는 불일치를 판정한 문항의 비율 |
| 채점 문항 Exact Match | `match_count / evaluated_count`. 결과 JSON의 `exact_match_rate` |
| 전체 요청 정답 획득률 | `match_count / total_count`. 미채점까지 포함해 실제로 정답을 얻은 요청의 비율 |
| 성공 응답 평균 시간 | `status=success`인 문항의 유효한 `elapsed_time` 평균. 결과 JSON의 `mean_latency_seconds` |
| 전체 요청 평균 시간 | 오류를 포함한 모든 문항의 유효한 `elapsed_time` 평균. 문항별 기록에서 추가로 계산 |

문항별 `results`에는 HTTP 상태, 응답 시간, 반환 행, 기준 답안이 저장된다. `metrics.exact_match`는 일치일 때 `true`, 불일치일 때 `false`, 미채점일 때 `null`이다. `reason`에는 불일치 또는 미채점 사유가 기록된다. 최상위 `state=complete`는 채점 결과 저장이 완료됐음을 나타낸다.

응답 시간은 Agent에 보낸 HTTP POST의 왕복 시간이다. 전체 결과가 필요한 경우 스크립트는 별도의 요청으로 NDJSON을 내려받는다. [평가 요청 스크립트](../experiment/text_to_sql_agent/tests/scripts/gen_sql_test.sh)

## 4. 결과 비교

| 지표 | OpenAI | OpenRouter |
| --- | ---: | ---: |
| 전체 요청 | 80 | 80 |
| 채점 가능 문항 | 80 (100.00%) | 42 (52.50%) |
| 일치 / 불일치 / 미채점 | 18 / 62 / 0 | 14 / 28 / 38 |
| 채점 문항 Exact Match | 18/80 (22.50%) | 14/42 (33.33%) |
| 전체 요청 정답 획득률 | 18/80 (22.50%) | 14/80 (17.50%) |
| 공통 채점 42문항 Exact Match | 15/42 (35.71%) | 14/42 (33.33%) |
| 성공 응답 평균 시간 | 6.05초 (80건) | 17.15초 (42건) |
| 전체 요청 평균 시간 | 6.05초 (80건) | 55.55초 (80건) |

각 실행에서 채점 가능한 문항을 분모로 삼으면 OpenRouter의 일치율이 높다. OpenAI가 전체 80건에서 정답을 더 많이 얻었고, 두 실행 모두 채점된 42건에서도 한 문항 더 맞혔다. 이 42건에서는 양쪽 모두 일치한 문항이 9건, OpenAI만 일치한 문항이 6건, OpenRouter만 일치한 문항이 5건, 양쪽 모두 불일치한 문항이 22건이었다.

### 4.1. 불일치와 미채점

| 관측 유형 | OpenAI | OpenRouter |
| --- | ---: | ---: |
| 기준 답안이 있는데 0행 반환 | 55 | 5 |
| 그 외 행 수 불일치 | 4 | 19 |
| 열 수 불일치 | 2 | 1 |
| 행 값 또는 중복 횟수 불일치 | 1 | 2 |
| 기준 숫자형과 맞지 않는 값 | 0 | 1 |
| 전체 요청 타임아웃 (HTTP 504) | 0 | 37 |
| 결과 행 배열 형식 오류 (HTTP 502) | 0 | 1 |

OpenAI는 80건 모두 HTTP 200을 반환했다. 기준 답안이 있는데 0행을 반환한 55건 중 31건에는 조회 결과가 0건이라는 메시지가 기록됐고, 24건에는 도구를 찾지 못했다는 등의 메시지가 기록됐다. OpenRouter의 타임아웃 37건은 약 100초에 집중됐다. 이 요청들이 전체 요청 평균 시간에 포함된다.

| 문항 | 기준 답안 | OpenAI | OpenRouter |
| --- | --- | --- | --- |
| `dw_452` | `[["Mathematics", 3148]]` | HTTP 200, 0행 반환으로 불일치 | HTTP 200, 일치 |
| `dw_199` | Biology 결과 1행 | HTTP 200, 일치 | HTTP 504, 약 100.02초 후 타임아웃으로 미채점 |

### 4.2. 테이블 범위와 해석 범위

314문항의 업무 도구 매핑과 실제 요청을 대조한 결과, 대응 도구가 쓰는 테이블이 모두 요청 범위에 포함된 문항은 80건 중 47건이었다. 나머지 33건에서는 그 대응 도구가 Agent의 테이블 범위 규칙에 따라 검색·호출 대상에서 제외된다. 이 비교는 등록된 대응 도구를 기준으로 한다. 개별 요청의 선택 도구나 전달 인자를 확인하려면 당시의 호출 추적 기록이 필요하다. [업무 도구 매핑](../experiment/text_to_sql_mcp/tests/report_cases.json) · [Agent의 범위 필터](../experiment/text_to_sql_agent/agent_server/mcp_client.py)

이번 수치는 같은 80개 질문과 테이블 범위를 사용한 한 차례의 실행 결과다. 전체 요청 기준의 비교에는 테이블 범위, 도구 선택과 인자, SQL 실행 결과, 응답 오류 및 시간 제한의 영향이 함께 반영된다.

## 5. 평가 결과 파일

- OpenAI [저장 응답](dataset/mcp_based_gen_sql_test_open_ai.json) · [채점 결과](result/text_to_sql_agent/mcp_based_gen_sql_test_open_ai.json)
- OpenRouter [저장 응답](dataset/mcp_based_gen_sql_test_open_router.json) · [채점 결과](result/text_to_sql_agent/mcp_based_gen_sql_test_open_router.json)
- 보고서 구성 참고 [테이블 스키마 검색 방법 평가](report.md)
