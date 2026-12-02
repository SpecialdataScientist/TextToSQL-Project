import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from column_mcp import results


class Cursor:
    description = [SimpleNamespace(name="value")]

    def __init__(self, *batches):
        self.batches = iter(batches)

    async def fetchmany(self, count):
        return next(self.batches, [])


@pytest.fixture
def store():
    result_store = results.ResultStore()
    try:
        yield result_store
    finally:
        result_store.directory.cleanup()


@pytest.mark.anyio
async def test_repeated_rows_fit_in_preview_after_deduplication(store, monkeypatch):
    monkeypatch.setattr(results, "PREVIEW_ROWS", 5)
    cursor = Cursor([(1,), ("1",), (1,), (True,)], [(1.0,), (None,), (None,), ("1",)])

    result = await store.collect(cursor, lambda value: value)

    assert result.rows == [[1], ["1"], [True], [1.0], [None]]
    assert [type(row[0]) for row in result.rows] == [int, str, bool, float, type(None)]
    assert result.row_count == 5
    assert result.result_id is None
    assert list(store.path.iterdir()) == []


@pytest.mark.anyio
@pytest.mark.parametrize("preview_rows,preview_bytes", [(2, 128 * 1024), (200, 12)])
async def test_download_contains_all_unique_rows_in_first_seen_order(store, monkeypatch, preview_rows, preview_bytes):
    monkeypatch.setattr(results, "PREVIEW_ROWS", preview_rows)
    monkeypatch.setattr(results, "PREVIEW_BYTES", preview_bytes)
    cursor = Cursor([("A",), ("A",), ("B",), ("C",)], [("C",), ("A",), ("D",), ("B",)])

    result = await store.collect(cursor, lambda value: value)
    response = await store.download(SimpleNamespace(path_params={"result_id": result.result_id}))
    path = Path(response.path)
    downloaded = [json.loads(line) for line in path.read_text(encoding="ascii").splitlines()]

    assert result.rows == [["A"], ["B"]]
    assert result.row_count == len(downloaded) == 4
    assert downloaded == [["A"], ["B"], ["C"], ["D"]]
    assert list(store.path.iterdir()) == [path]


@pytest.mark.anyio
async def test_cancelled_download_cleans_up_index_and_partial_file(store, monkeypatch):
    monkeypatch.setattr(results, "PREVIEW_ROWS", 1)

    class CancelledCursor(Cursor):
        async def fetchmany(self, count):
            batch = await super().fetchmany(count)
            if not batch:
                raise asyncio.CancelledError
            return batch

    with pytest.raises(asyncio.CancelledError):
        await store.collect(CancelledCursor([("A",), ("B",)]), lambda value: value)

    assert list(store.path.iterdir()) == []
