from pathlib import Path
import os
from typing import Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .errors import RequestError


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def http_url(value: str) -> str:
    value = value.strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        parsed.port
        if (parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username
                and not parsed.password and not parsed.query and not parsed.fragment):
            return value
    except ValueError:
        pass
    raise RequestError("LLM_API_BASE에 유효한 HTTP(S) URL을 설정하세요.", 500)


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=31069, ge=1, le=65535)
    llm_api_base: str = ""
    llm_model_name: str = "DeepSeek-V4-Flash-0731"
    openai_api_key: str = Field(default="", repr=False)
    openai_llm_model_name: str = "gpt-6-luna"
    openrouter_api_key: str = Field(default="", repr=False)
    openrouter_llm_model_name: str = "deepseek/deepseek-v4-flash-0731"
    request_timeout_seconds: float = Field(default=180, gt=0, allow_inf_nan=False)
    llm_timeout_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)

    db_host: str = Field(default="localhost", min_length=1)
    db_port: int = Field(default=31066, ge=1, le=65535)
    db_name: str = ""
    db_user: str = ""
    db_password: str = Field(default="", repr=False)
    db_schema: str = "public"
    db_identifier_case: Literal["lower", "preserve"] = "lower"
    db_sslmode: Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"] = "prefer"
    db_connect_timeout: int = Field(default=10, ge=1)
    db_statement_timeout_ms: int = Field(default=30000, ge=1, le=2147483647)

    @field_validator("db_schema")
    @classmethod
    def data_schema(cls, value: str) -> str:
        if not value.strip() or "\x00" in value or len(value.encode("utf-8")) > 63 or (
                value.startswith("pg_") or value == "information_schema"):
            raise ValueError("DB_SCHEMA에 데이터 전용 스키마를 설정하세요.")
        return value

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> "Settings":
        values = {**dotenv_values(env_path or PROJECT_ROOT / ".env", interpolate=False), **os.environ}
        names = {field: field.upper() for field in cls.model_fields}
        names.update(host="BASE_HOST", port="BASE_PORT", request_timeout_seconds="BASE_REQUEST_TIMEOUT_SECONDS")
        return cls(**{field: values[name] for field, name in names.items() if values.get(name) is not None})

    def identifier(self, name: str) -> str:
        return name.lower() if self.db_identifier_case == "lower" else name

    def connection_kwargs(self) -> dict[str, str | int]:
        if not self.db_name or not self.db_user:
            raise RequestError("DB_NAME과 조회 전용 DB_USER를 설정하세요.", 500)
        return {
            "host": self.db_host, "port": self.db_port, "dbname": self.db_name,
            "user": self.db_user, "password": self.db_password, "sslmode": self.db_sslmode,
            "connect_timeout": self.db_connect_timeout, "application_name": "text-to-sql-base",
        }
