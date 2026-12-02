from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import time as wall_time
from uuid import uuid4

from .errors import RequestError
from .schemas import Cell, Row


PREVIEW_ROWS = 200
PREVIEW_BYTES = 128 * 1024
RESULT_TTL_SECONDS = 3600
_RESULT_ID = re.compile(r"[0-9a-f]{32}")


def serialize_value(value: object) -> Cell:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    raise RequestError("조회 결과에 지원하지 않는 DB 자료형이 포함되어 있습니다.")


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[Row]
    row_count: int
    result_id: str | None


class ResultStore:
    def __init__(self):
        self.directory = TemporaryDirectory(prefix="text-to-sql-base-results-")
        self.path = Path(self.directory.name)

    def close(self):
        self.directory.cleanup()

    async def collect(self, cursor) -> QueryResult:
        columns = [column.name for column in cursor.description or ()]
        preview: list[Row] = []
        preview_lines: list[str] = []
        size = count = 0
        result_id = pending = output = None
        with ExitStack() as cleanup:
            while batch := await cursor.fetchmany(256):
                for raw_row in batch:
                    row = [serialize_value(value) for value in raw_row]
                    line = json.dumps(row, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"
                    count += 1
                    if output is None and len(preview) < PREVIEW_ROWS and size + len(line) <= PREVIEW_BYTES:
                        preview.append(row)
                        preview_lines.append(line)
                        size += len(line)
                        continue
                    if output is None:
                        self.expire()
                        result_id = uuid4().hex
                        pending = self.path / f"{result_id}.partial"
                        output = pending.open("x", encoding="ascii")
                        cleanup.callback(pending.unlink, missing_ok=True)
                        cleanup.enter_context(output)
                        output.writelines(preview_lines)
                    output.write(line)
            if output is not None:
                output.close()
                pending.replace(self.path / f"{result_id}.ndjson")
        return QueryResult(columns, preview, count, result_id)

    def expire(self):
        cutoff = wall_time() - RESULT_TTL_SECONDS
        for path in self.path.glob("*.ndjson"):
            try:
                if path.stat().st_mtime <= cutoff:
                    path.unlink(missing_ok=True)
            except FileNotFoundError:
                continue

    def download_path(self, result_id: str) -> Path | None:
        self.expire()
        if not _RESULT_ID.fullmatch(result_id):
            return None
        path = self.path / f"{result_id}.ndjson"
        return path if path.is_file() else None

    def discard(self, result_id: str | None):
        if result_id is not None:
            (self.path / f"{result_id}.ndjson").unlink(missing_ok=True)
