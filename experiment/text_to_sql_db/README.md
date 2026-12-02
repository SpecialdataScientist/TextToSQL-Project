# Text-to-SQL 테스트용 PostgreSQL 서버

BeaverBench의 `dw_db/dw.sql`을 PostgreSQL 17에 적재합니다. 덤프에는 테이블 **97개**, 컬럼 **1,530개**, 행 **421,707개**, 인덱스 **192개**가 있습니다. 테이블과 컬럼은 덤프에 나온 순서와 자료형을 따르며, 이름은 소문자로 저장합니다. MySQL `varchar(n)`, `int`, `float`는 PostgreSQL `varchar(n)`, `integer`, `real`로 적재합니다. 덤프에서 문자열로 저장된 날짜의 원본 값도 보존합니다. 날짜 함수를 적용할 때는 쿼리에서 필요한 형 변환을 지정하세요.

## Docker로 실행

Docker Engine과 Docker Compose v2가 필요합니다. 빌드 전에 원본 덤프를 `dw_db/dw.sql`에 둡니다. 이 파일은 Git에서 제외되며 DB 이미지에 초기화 입력으로 포함됩니다. [BeaverBench 공식 덤프](https://huggingface.co/datasets/beaverbench/beaver-table)

서버에 `text-to-sql-network`가 없으면 처음 한 번 생성합니다.

```bash
docker network create text-to-sql-network
```

`.env`가 없으면 `.env.example`을 복사해 DB 접속 정보를 입력합니다. Compose로 서버를 기동하면 빈 데이터 볼륨의 초기화와 적재가 실행됩니다.

```bash
docker compose up -d --build --wait --wait-timeout 300 db
docker compose exec -u postgres db seed-db verify-dw
```

기본 호스트 주소는 `127.0.0.1:2714`입니다. DB 이름, 사용자, 비밀번호는 `.env`의 `DB_NAME`, `DB_USER`, `DB_PASSWORD`를 사용합니다. `DB_SCHEMA`의 기본값은 `public`입니다. 컨테이너 안에서 조회할 수도 있습니다.

```bash
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

## 데이터 보관과 복구

Compose는 새 named volume `dw_postgres_data`를 사용합니다. 이전 `data/postgres`의 가상 데이터는 기존 경로에 보관됩니다. 같은 Compose 프로젝트에서 재기동하면 적재된 볼륨을 다시 사용합니다.

적재는 하나의 트랜잭션에서 성공하거나 롤백됩니다. 서버는 적재와 검증을 완료한 뒤 `healthy` 상태가 됩니다. 초기화가 실패하면 `docker compose logs db`에서 원인을 확인합니다. 문제를 해결한 뒤 서버가 떠 있는 상태에서 적재를 재시도합니다.

```bash
docker compose exec -u postgres db seed-db import-dw
docker compose exec -u postgres db seed-db verify-dw
```

`import-dw`를 다시 실행하면 같은 덤프의 SHA-256, 테이블별 컬럼과 행 수, 인덱스를 확인한 뒤 기존 적재를 재사용합니다. 완료 기록과 덤프가 다르거나 적재 기록 없이 대상 테이블이 있으면 오류를 반환합니다.

## API·MCP 연결

호스트에서 실행하는 MCP는 `DB_HOST=127.0.0.1`과 `DB_PORT=2714`를 사용합니다. 컨테이너에서 실행하는 MCP를 `text-to-sql-network`에 연결하고 `DB_HOST=text_to_sql_db`와 `DB_PORT=5432`를 설정합니다. 나머지 접속 정보는 DB 서버의 `.env`에 맞추고 테이블·컬럼 조회에는 `DB_IDENTIFIER_CASE=lower`를 사용합니다.

## 가상 데이터 CLI

`seed-db seed`와 `seed-db verify`는 별도의 테스트 DB나 스키마에서 기존 가상 데이터의 생성과 검증에 사용할 수 있습니다. `SEED_ROWS`의 기본값은 테이블당 50행이며 `SEED`의 기본값은 42입니다. 가상 데이터를 재생성하는 `seed --reset`은 가상 데이터 스키마의 대상 행을 삭제하고 다시 만듭니다.

원본 JSON을 수정하지 않고 DDL을 메타데이터로 파싱하여 PostgreSQL DDL을 별도로 생성합니다. 알 수 없는 자료형이나 중복·잘못된 식별자는 DB 작업 전에 오류로 처리합니다. SQL 식별자는 psycopg `Identifier`, 데이터는 바인딩 매개변수로 전달합니다.

| 원본 자료형 | PostgreSQL 자료형 |
| --- | --- |
| `VARCHAR2` | `text` |
| `NUMBER` | `numeric` |
| `CHAR` | `char(1)` |
| `DATE` | `timestamp(0) without time zone` |

Oracle `DATE`에 포함될 수 있는 시·분·초를 보존하도록 timestamp를 사용합니다. 시간대와 소수 초는 추가하지 않습니다. 원본에는 기본 키·외래 키 제약이 없으므로 이를 임의로 추가하지 않습니다. 테이블 설명은 PostgreSQL 테이블 주석에 저장합니다.

공통 인물·조직·학기·과목·건물·층·호실·교재 값을 재사용하여 주요 조인이 가능합니다. 과목의 학기·학과, 이름과 이메일, 수업 단위 합계, 학기 시작·종료 순서, 교재 가격 등에 일관된 값을 사용합니다. 범주와 참조 키에는 중복을 포함하여 집계를 시험할 수 있습니다. 중간 이름에는 NULL을 포함합니다. 이메일과 URL에는 `example.com`을 사용합니다.

데이터는 시드와 고정 기준 시점 **2026-01-15 12:00:00**으로 생성하며 실행 날짜나 테이블 순서에 따라 달라지지 않습니다. `IS_CURRENT_TERM`은 이 가상 기준의 현재 학기를 뜻합니다. 모든 컬럼에는 선언된 자료형의 값을 생성하고, 별도 의미 규칙이 없는 컬럼에는 이름에 따른 샘플 값을 채웁니다. 실제 기관 데이터나 운영 데이터 분포를 재현하는 용도는 아닙니다.

원본의 자료형 오류는 그대로 유지합니다. 예를 들어 `CIS_COURSE_CATALOG.DEPARTMENT_NAME DATE`에는 날짜를, `FAC_BUILDING.BUILDING_NAME NUMBER`에는 숫자를 넣습니다. `FAC_ROOMS.WAREHOUSE_LOAD_DATE NUMBER`도 숫자로 유지합니다. 제외된 4개 관계는 서로 자료형이 달라 조인을 보장하지 않습니다. 이름이 비슷한 모든 컬럼을 관계로 추정하지 않으며, 명시된 키 계열 122개만 참조 일관성을 검증합니다.

대표 쿼리는 [examples/queries.sql](examples/queries.sql)에 있습니다. psql에서 실행하려면 다음을 사용합니다.

```bash
docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < examples/queries.sql
```

`DB_SCHEMA`를 바꾼 경우 예제의 `search_path`를 해당 스키마로 변경하세요.

## Python 직접 실행과 테스트

Docker 밖에서 실행하려면 Python 3.10 이상과 테이블·스키마 생성 권한이 있는 PostgreSQL 접속 정보가 필요합니다.

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements-dev.txt
# .env에 직접 접속할 DB 정보를 입력합니다. 위 Compose 서버의 호스트 포트는 2714입니다.
python3 -m seed_db import-dw
python3 -m seed_db verify-dw
python3 -m pytest -q
```

DB 통합 테스트는 `TEST_DATABASE_URL`을 명시하면 실행됩니다. 테스트는 격리된 임시 스키마에서 가상 데이터 검증과 덤프 적재, 재실행, 롤백을 확인합니다.

```bash
TEST_DATABASE_URL='postgresql://test_user:test_password@127.0.0.1:5432/test_db' \
  python3 -m pytest -q
```
