import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .config import PROJECT_ROOT
from .errors import RequestError
from .schemas import ChatRequest


class Table(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    table_name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
    ddl: str = Field(alias="schema", min_length=1)
    description: str = Field(min_length=1)


def load_catalog(path: Path = PROJECT_ROOT / "dataset/db_schema.json") -> dict[str, Table]:
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(items, list) or not items:
            raise ValueError
        tables = [Table.model_validate(item) for item in items]
        if len({table.table_name.lower() for table in tables}) != len(tables):
            raise ValueError
    except (OSError, ValueError):
        raise RequestError("테이블 스키마 카탈로그를 읽을 수 없습니다.", 500) from None
    return {table.table_name: table for table in tables}


def select_tables(request: ChatRequest, catalog: dict[str, Table]) -> tuple[Table, ...]:
    if "table_name" not in request.model_fields_set:
        return tuple(catalog.values())
    if not request.table_name:
        raise RequestError("table_name에 조회할 테이블을 한 개 이상 지정하세요.", 422)
    if any(name not in catalog for name in request.table_name):
        raise RequestError("table_name에 등록되지 않은 테이블이 포함되어 있습니다.", 422)
    return tuple(catalog[name] for name in dict.fromkeys(request.table_name))
