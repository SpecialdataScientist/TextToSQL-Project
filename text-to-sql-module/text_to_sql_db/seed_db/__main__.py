import argparse
import json
import sys

import psycopg

from .config import Settings
from .dw_database import restore_dw
from .schema import SeedError, load_catalog


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PostgreSQL 데이터 초기화·검증")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("import-dw", help="dw.sql을 적재하거나 기존 적재 결과를 검증")
    commands.add_parser("verify-dw", help="dw.sql 적재 기록, 컬럼, 행 수와 인덱스 검증")
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env()
        tables = load_catalog()
        with psycopg.connect(**settings.connection_kwargs(), autocommit=True) as connection:
            result = restore_dw(connection, tables, settings, verify_only=args.command == "verify-dw")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except SeedError as exc:
        print(f"오류: {exc}", file=sys.stderr)
    except psycopg.Error as exc:
        print(f"DB 작업에 실패했습니다 (SQLSTATE={exc.sqlstate or 'connection'}). "
              "DB 접속 설정, 권한, 서버 로그를 확인하세요. 실행 중이던 트랜잭션은 롤백됩니다.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
