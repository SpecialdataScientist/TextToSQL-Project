# Text-to-SQL PostgreSQL 서버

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

Compose는 새 named volume `dw_postgres_data`를 사용합니다. 같은 Compose 프로젝트에서 재기동하면 적재된 볼륨을 다시 사용합니다.

적재는 하나의 트랜잭션에서 성공하거나 롤백됩니다. 서버는 적재와 검증을 완료한 뒤 `healthy` 상태가 됩니다. 초기화가 실패하면 `docker compose logs db`에서 원인을 확인합니다. 문제를 해결한 뒤 서버가 떠 있는 상태에서 적재를 재시도합니다.

```bash
docker compose exec -u postgres db seed-db import-dw
docker compose exec -u postgres db seed-db verify-dw
```

`import-dw`를 다시 실행하면 같은 덤프의 SHA-256, 테이블별 컬럼과 행 수, 인덱스를 확인한 뒤 기존 적재를 재사용합니다. 완료 기록과 덤프가 다르거나 적재 기록 없이 대상 테이블이 있으면 오류를 반환합니다.

## API·MCP 연결

호스트에서 실행하는 MCP는 `DB_HOST=127.0.0.1`과 `DB_PORT=2714`를 사용합니다. 컨테이너에서 실행하는 MCP를 `text-to-sql-network`에 연결하고 `DB_HOST=text_to_sql_db`와 `DB_PORT=5432`를 설정합니다. 나머지 접속 정보는 DB 서버의 `.env`에 맞추고 테이블·컬럼 조회에는 `DB_IDENTIFIER_CASE=lower`를 사용합니다.

## Python에서 덤프 적재와 검증

Docker 밖에서 실행하려면 Python 3.10 이상과 테이블·스키마 생성 권한이 있는 PostgreSQL 접속 정보가 필요합니다. 덤프를 `dw_db/dw.sql`에 두고 `.env`에 접속 정보를 입력합니다. `DB_PORT`의 기본값은 Compose의 호스트 공개 포트인 `2714`입니다.

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
python3 -m seed_db import-dw
python3 -m seed_db verify-dw
```
