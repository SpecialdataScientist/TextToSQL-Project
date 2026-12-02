# PostgreSQL 조회 MCP 서버

DB 스키마에 등록된 97개 테이블의 행 조회와 DW 업무 조회를 Streamable HTTP로 제공합니다. LLM은 도구와 업무 인자를 선택합니다. 조인, 집계, 정렬은 서버에 등록된 쿼리가 처리합니다.

## 설치와 실행

Python 3.10 이상이 필요합니다.

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
cp .env.example .env
```

`.env`에 실제 DB 접속정보를 입력합니다.

```dotenv
DB_HOST=localhost
DB_PORT=31066
DB_NAME=your_database
DB_USER=your_readonly_user
DB_PASSWORD=your_password
DB_SCHEMA=public
DB_IDENTIFIER_CASE=lower
DB_SSLMODE=prefer
DB_CONNECT_TIMEOUT=10
DB_STATEMENT_TIMEOUT_MS=30000
MCP_HOST=127.0.0.1
MCP_PORT=31068
```

```bash
python3 server.py
```

기본 MCP 엔드포인트는 **`http://127.0.0.1:31068/mcp`**입니다. 서버는 별도 프로세스로 실행하고 LLM 서버에서 URL로 접속합니다. DB 연결은 도구 호출 시 수행하므로 접속정보 없이도 MCP 초기화와 도구 목록 조회가 가능합니다. 조회에는 `DB_NAME`, `DB_USER`가 필요하며, 암호 없는 인증을 쓰는 DB에서는 `DB_PASSWORD`를 비워둘 수 있습니다.

프로젝트 루트의 `.env`를 읽으며, **이미 설정된 프로세스 환경변수가 우선**합니다. 작업 디렉터리가 달라도 메타데이터와 `.env`는 프로젝트 루트를 기준으로 읽습니다. `.env`는 Git 제외 대상으로 설정했습니다.

## MCP 클라이언트 등록 예시

서버를 먼저 실행한 뒤, Streamable HTTP를 지원하는 클라이언트에 URL을 등록합니다. 클라이언트에 따라 설정 형식은 다를 수 있습니다.

```json
{
  "mcpServers": {
    "postgres-columns": {
      "type": "http",
      "url": "http://127.0.0.1:31068/mcp"
    }
  }
}
```

Python에서는 `mcp.client.streamable_http.streamable_http_client()`와 `ClientSession`을 사용합니다. 초기화·도구 목록·호출의 전체 예제는 [run_guide.md](../run_guide.md)의 6절에 있습니다. SDK가 MCP 세션과 프로토콜 헤더를 관리합니다.

HTTP 설정은 `MCP_HOST`, `MCP_PORT`, `MCP_ALLOWED_HOSTS`, `MCP_ALLOWED_ORIGINS`로 관리합니다. 기본 허용 Host는 localhost·loopback과 Docker 이름 `mcp-server`이며, Origin은 HTTP localhost·loopback입니다. 각 포트 변형을 허용하고, Origin이 없는 서버 간 요청도 받습니다. 다른 내부 주소로 접속하면 `.env.example`의 허용 목록에 해당 Host를 추가합니다. 바인딩 주소를 변경해도 허용 목록은 자동 변경되지 않습니다.

이 서버는 사설 네트워크 사용을 전제로 하며 별도 토큰 인증은 추가하지 않았습니다.

## Docker 실행

`text_to_sql_mcp` 디렉터리에서 아래 명령을 실행합니다. 빌드 컨텍스트는 `text_to_sql_mcp`이며, 이미지는 스키마를 `/app/text_to_sql_mcp/dataset/db_schema.json`에 저장합니다.
컨테이너를 실행하면 Bash 셸이 열립니다. `.env.example`을 `.env`로 복사하면 DB 접속 주소로 `text_to_sql_db:5432`를 사용합니다.

```bash
docker build -t text-to-sql-mcp .
docker run --rm -it --name text_to_sql_mcp --network text-to-sql-network \
  --env-file .env text-to-sql-mcp
```

`experiment` 디렉터리에서는 `docker build -t text-to-sql-mcp text_to_sql_mcp`로 빌드합니다.

컨테이너 셸에서 MCP 서버를 시작합니다.

```bash
python3 server.py
```

같은 Docker 네트워크의 클라이언트는 `http://text_to_sql_mcp/mcp`로 접속합니다.
호스트에서 직접 접속하려면 `-p 127.0.0.1:31067:80`을 추가하고
`http://127.0.0.1:31067/mcp`를 사용합니다. 자세한 실행·DB 연결 방법은 [run_guide.md](../run_guide.md)의 10절을 참고하세요.

## 도구 호출

- `get_<테이블명>_rows`는 `columns`, `filters`, `order_by`, `limit`(기본 100), `offset`을 받습니다. 컬럼은 카탈로그의 원본 대문자명을 사용합니다.
- `report_*`는 각 도구 스키마에 정의된 `criteria`를 받습니다. 학과·기간·상태·임계값은 값으로 전달하고, 관계와 계산 방식은 서버의 업무 도구에 정의합니다.
- 에이전트가 `table_name`을 `allowed_tables`에 적용합니다. 업무 도구의 모든 조인 테이블이 범위에 있어야 합니다.

```json
{
  "name": "get_fclt_org_dlc_key_rows",
  "arguments": {
    "columns": ["FCLT_ORGANIZATION_KEY", "DLC_KEY"],
    "filters": [{"column": "FCLT_ORGANIZATION_KEY", "value": "ORG001"}],
    "order_by": [{"column": "DLC_KEY", "direction": "asc"}],
    "limit": 10
  }
}
```

필터는 AND로 결합합니다. `eq`, `ne`, `lt`, `le`, `gt`, `ge`, `like`, `ilike`는 단일 값을, `in`은 배열을 받습니다. `is_null`과 `not_null`은 컬럼명으로 검사합니다. 정렬 서비스에서 NULL은 마지막에 둡니다.

도구 결과의 `structuredContent`는 `columns`, `rows`, `row_count`, `result_id`를 반환합니다. `rows`는 최대 200행과 128 KiB의 미리보기입니다. 초과 시 `result_id`를 사용해 HTTP `GET /results/<result_id>`에서 전체 NDJSON을 스트리밍합니다. 파일은 완료된 읽기 전용 조회로부터 생성되고 1시간 동안 사용할 수 있습니다. 0행은 `rows: []`, `row_count: 0`입니다. PostgreSQL `numeric`은 10진수 문자열, 날짜와 시간은 ISO 8601 문자열로 반환합니다.

## 메타데이터와 실행 설정

- 로컬과 컨테이너에서 모두 MCP 프로젝트 내부의 `dataset/db_schema.json`을 읽습니다. `dataset/column_descriptions.json`은 컬럼 설명을 제공합니다.
- `dataset/reports.json`에는 312개 인자화된 업무 조회 패턴과 공유 조인·계산 조각이 있습니다. 평가 문항 ID와 도구 인자 매핑은 `tests/report_cases.json`에 있습니다.
- `DB_USER`에는 대상 스키마의 USAGE와 조회 대상 테이블의 SELECT 권한을 가진 계정을 사용합니다. 서버는 읽기 전용 트랜잭션과 `DB_STATEMENT_TIMEOUT_MS`를 사용합니다. 원시 DB 오류는 로그나 응답에 포함하지 않습니다.
- 행 조회는 `DB_IDENTIFIER_CASE` 설정을 따릅니다. 업무 도구는 DW 덤프를 적재한 소문자 PostgreSQL 스키마의 컬럼명을 사용합니다.

## 테스트

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

기본 테스트는 카탈로그, 테이블 범위, 인자 바인딩, 조회 결과·파일과 MCP HTTP를 확인합니다. 실제 PostgreSQL 통합 테스트는 `TEST_DATABASE_URL`에 별도의 테스트 DB를 지정해 실행합니다.

원본 DW에 연결하도록 MCP의 DB 환경 변수를 설정한 뒤 실험 루트에서 다음 검증을 실행합니다.

```bash
PYTHONPATH=text_to_sql_mcp python3 text_to_sql_mcp/tests/verify_dw_reports.py
```

이 검증은 314문항에 대응하는 업무 도구를 직접 호출해 같은 PostgreSQL에서 실행한 기준 SQL의 전체 결과와 비교합니다. 저장된 정답과의 차이도 별도로 보고합니다. 쿼리 패턴을 업데이트할 때는 `tests/build_report_catalog.py`로 인자화된 정의와 테스트 매핑을 준비하고, 변경된 SQL과 결과를 검토합니다.
