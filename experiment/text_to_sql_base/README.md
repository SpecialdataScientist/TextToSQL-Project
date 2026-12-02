# Text-to-SQL Base API

Agent와 같은 요청으로 PostgreSQL SQL을 생성합니다. 읽기 전용 조회 결과를 행 배열로 제공하고, 같은 결과를 근거로 자연어 답변도 생성합니다.

## 실행

아래 명령은 `text_to_sql_base` 디렉터리에서 실행합니다.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python main.py
```

`.env`에 사용할 LLM 공급자와 PostgreSQL 접속 정보를 설정합니다. 프로세스 환경 변수가 `.env`보다 우선합니다.

- `local`에는 `LLM_API_BASE`, `LLM_MODEL_NAME`을 설정합니다. `openai`와 `openrouter`는 각 공급자의 API 키와 모델명 설정을 사용합니다.
- `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_SCHEMA`는 조회할 DB에 맞춥니다. `DB_IDENTIFIER_CASE`는 소문자 객체의 경우 `lower`, 원본 대문자 인용 식별자의 경우 `preserve`입니다.
- `DB_USER`에는 전용 조회 계정을 사용합니다. 대상 스키마의 `USAGE`와 일반 테이블의 `SELECT` 권한이 필요합니다. 계정에는 대상 테이블의 소유·쓰기 권한이나 대상 스키마의 `CREATE` 권한이 없어야 합니다.
- 로컬 API 기본 주소는 `http://127.0.0.1:31069`입니다. `/health`는 프로세스 응답을 확인합니다.

## 요청과 응답

```bash
curl -sS http://127.0.0.1:31069/base/chat \
  -H 'Content-Type: application/json' \
  -d '{"query":"조직과 DLC 키를 최대 5개 조회해줘","history":[],"provider":"local","table_name":["FCLT_ORG_DLC_KEY"]}'
```

`table_name`은 배포에 포함된 `dataset/db_schema.json`의 대문자 명칭을 받습니다. 생략하면 전체 카탈로그를 사용합니다. 빈 목록이나 등록되지 않은 이름은 `422`입니다. `history`는 최근 세 메시지를 사용합니다.

응답은 `status`, `msg`, `meta_data`, `elapsed_time`, `data`를 반환합니다. `elapsed_time`은 초 단위입니다. 성공 응답의 `data`에는 조회 결과 `rows`, 모델이 출력한 `generated_sql`, 자연어 `answer`가 있습니다. 행 배열은 PostgreSQL이 반환한 순서와 중복을 보존합니다. `numeric`은 정밀도를 유지하기 위해 10진수 문자열로, 날짜와 시간은 ISO 8601 문자열로 반환합니다. 오류의 `data`는 `null`입니다.

`meta_data[0]`에는 모델·토큰 사용량, 결과 `columns`와 `row_count`, 필요한 경우 `download_url`이 들어갑니다. 결과가 200행 또는 128 KiB를 넘으면 `data.rows`와 자연어 답변에는 미리보기를 사용합니다. 전체 행은 `GET /base/results/{result_id}`에서 NDJSON으로 다운로드할 수 있습니다. 파일은 생성한 서버 프로세스에 1시간 동안 저장됩니다.

SQL 생성에는 선택된 테이블의 DDL과 설명을 사용합니다. 파서 검증을 통과한 SQL은 지정 스키마의 테이블만 읽도록 한정해 실행합니다. 조회 후 해당 결과의 행과 컬럼명을 요청에서 선택한 LLM 공급자에 보내 자연어 답변을 생성합니다. 0행은 별도 답변 호출 없이 처리합니다.

## Docker

```bash
docker build -t text-to-sql-base .
docker run --rm --network text-to-sql-network --env-file .env \
  -e BASE_HOST=0.0.0.0 -e BASE_PORT=80 \
  -e DB_HOST=text_to_sql_db -e DB_PORT=5432 \
  -p 127.0.0.1:31069:80 text-to-sql-base
```

빌드 컨텍스트는 `text_to_sql_base` 디렉터리입니다. 호스트의 `experiment` 디렉터리에서는 `docker build -t text-to-sql-base text_to_sql_base`로 빌드합니다.

## 테스트

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

PostgreSQL 통합 테스트는 별도의 테스트 관리 계정을 가리키는 `TEST_DATABASE_URL`을 설정하면 실행됩니다. 테스트는 이름이 고유한 스키마와 조회 계정을 생성하고 종료 시 제거합니다. LLM 호출은 테스트 응답으로 대체합니다.
