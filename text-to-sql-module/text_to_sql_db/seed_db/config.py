from dataclasses import dataclass, field
import os

from dotenv import load_dotenv

from .schema import IDENTIFIER, PROJECT_ROOT, SeedError


def _database_port() -> int:
    try:
        port = int(os.environ.get("DB_PORT", "2714"))
    except ValueError:
        raise SeedError("DB_PORT에는 정수를 설정해야 합니다.") from None
    if not 1 <= port <= 65535:
        raise SeedError("DB_PORT 값이 허용 범위를 벗어났습니다.")
    return port


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 2714
    dbname: str = "text_to_sql"
    user: str = "text_to_sql"
    password: str = field(default="", repr=False)
    schema: str = "public"

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(PROJECT_ROOT / ".env", override=False)
        schema = os.environ.get("DB_SCHEMA", "public")
        if not IDENTIFIER.fullmatch(schema) or schema.startswith("pg_") or schema == "information_schema":
            raise SeedError("DB_SCHEMA에는 일반 PostgreSQL 스키마 식별자를 설정해야 합니다.")
        host = os.environ.get("DB_HOST", "127.0.0.1")
        dbname = os.environ.get("DB_NAME", "text_to_sql")
        user = os.environ.get("DB_USER", "text_to_sql")
        if not all(value.strip() and "\x00" not in value for value in (host, dbname, user)):
            raise SeedError("DB_HOST, DB_NAME, DB_USER는 비어 있을 수 없습니다.")
        return cls(
            host=host, port=_database_port(),
            dbname=dbname, user=user, password=os.environ.get("DB_PASSWORD", ""),
            schema=schema,
        )

    def connection_kwargs(self) -> dict:
        return dict(host=self.host, port=self.port, dbname=self.dbname, user=self.user,
                    password=self.password, connect_timeout=10, application_name="text_to_sql_seed")
