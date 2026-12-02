"""Bounded MCP previews and server-owned downloads for complete query results."""

from contextlib import ExitStack, closing
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from pydantic import BaseModel
from starlette.responses import FileResponse, JSONResponse


PREVIEW_ROWS = 200
PREVIEW_BYTES = 128 * 1024
RESULT_TTL_SECONDS = 3600
_RESULT_ID = re.compile(r"[0-9a-f]{32}\Z")
_INSERT_SEEN_ROW = "INSERT OR IGNORE INTO seen_rows (line) VALUES (?)"


class QueryRows(BaseModel):
    columns: list[str]
    rows: list[list[str | int | float | bool | None]]
    row_count: int
    result_id: str | None = None


class ResultStore:
    def __init__(self):
        self.directory = TemporaryDirectory(prefix="text-to-sql-results-")
        self.path = Path(self.directory.name)

    async def collect(self, cursor, serialize) -> QueryRows:
        columns = [column.name for column in cursor.description or ()]
        preview = []
        preview_lines = []
        preview_keys = set()
        size = 0
        count = 0
        pending = None
        file = None
        seen_rows = None
        result_id = None
        try:
            with ExitStack() as cleanup:
                while batch := await cursor.fetchmany(1000):
                    for raw_row in batch:
                        row = [serialize(value) for value in raw_row]
                        line = json.dumps(row, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"
                        if seen_rows is None:
                            if line in preview_keys:
                                continue
                        elif not seen_rows.execute(_INSERT_SEEN_ROW, (line,)).rowcount:
                            continue
                        count += 1
                        if file is None and len(preview) < PREVIEW_ROWS and size + len(line) <= PREVIEW_BYTES:
                            preview.append(row)
                            preview_lines.append(line)
                            preview_keys.add(line)
                            size += len(line)
                            continue
                        if file is None:
                            # Bound the in-memory index by the preview size.
                            index_dir = cleanup.enter_context(TemporaryDirectory(prefix=".seen-", dir=self.path))
                            index_path = Path(index_dir) / "seen.sqlite3"
                            seen_rows = cleanup.enter_context(closing(sqlite3.connect(index_path)))
                            seen_rows.execute("CREATE TABLE seen_rows (line TEXT PRIMARY KEY) WITHOUT ROWID")
                            seen_rows.executemany(_INSERT_SEEN_ROW, ((item,) for item in preview_lines))
                            seen_rows.execute(_INSERT_SEEN_ROW, (line,))

                            self.expire()
                            result_id = uuid4().hex
                            pending = self.path / f"{result_id}.partial"
                            file = pending.open("x", encoding="ascii")
                            cleanup.callback(pending.unlink, missing_ok=True)
                            cleanup.enter_context(file)
                            file.writelines(preview_lines)
                        file.write(line)
                if file is not None:
                    file.close()
                    pending.replace(self.path / f"{result_id}.ndjson")
        except sqlite3.Error:
            raise OSError("조회 결과의 중복 여부를 확인할 수 없습니다.") from None
        return QueryRows(columns=columns, rows=preview, row_count=count, result_id=result_id)

    def expire(self):
        cutoff = time.time() - RESULT_TTL_SECONDS
        for result in self.path.glob("*.ndjson"):
            try:
                if result.stat().st_mtime < cutoff:
                    result.unlink(missing_ok=True)
            except FileNotFoundError:
                continue

    async def download(self, request):
        self.expire()
        result_id = request.path_params["result_id"]
        path = self.path / f"{result_id}.ndjson"
        if not _RESULT_ID.fullmatch(result_id) or not path.is_file():
            return JSONResponse({"detail": "조회 결과 파일이 없거나 만료되었습니다."}, status_code=404)
        return FileResponse(path, filename="query-result.ndjson", media_type="application/x-ndjson",
                            headers={"Cache-Control": "no-store"})
