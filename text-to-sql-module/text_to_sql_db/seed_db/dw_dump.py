"""Read the BeaverBench MySQL dump as data for PostgreSQL."""

from dataclasses import dataclass
from hashlib import sha256
import re
from typing import BinaryIO, Iterator

from .schema import IDENTIFIER, SeedError


CREATE_TABLE = re.compile(r"CREATE TABLE `([^`]+)` \(")
COLUMN = re.compile(r"`([^`]+)` (varchar\(([1-9][0-9]*)\)|int|float) DEFAULT NULL")
INDEX = re.compile(r"KEY `([^`]+)` \(`([^`]+)`\)")
TABLE_END = ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;"
INSERT = re.compile(r"INSERT INTO `([^`]+)` VALUES ")
MYSQL_DIRECTIVE = re.compile(
    r"(?:DROP TABLE IF EXISTS `[^`]+`;|LOCK TABLES `[^`]+` WRITE;|UNLOCK TABLES;"
    r"|/\*!\d+ (?:SET|ALTER TABLE) .+ \*/;)"
)
VALUE = re.compile(
    r"(?:(?P<null>NULL)|(?P<number>[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
    r"(?:[eE][+-]?[0-9]+)?)|(?P<text>'(?:[^'\\]|\\.|'')*'))(?P<end>[,)])"
)
INTEGER = re.compile(r"[+-]?[0-9]+")
MYSQL_ESCAPE = re.compile(r"\\(.)|''")
ESCAPES = {
    "0": "\0", "b": "\b", "n": "\n", "r": "\r", "t": "\t", "Z": "\x1a", "%": r"\%", "_": r"\_",
}


def _error(line: int, message: str) -> SeedError:
    return SeedError(f"dw.sql {line}행: {message}")


def _identifier(name: str, line: int) -> str:
    if not IDENTIFIER.fullmatch(name):
        raise _error(line, "지원하지 않는 SQL 식별자입니다.")
    return name.lower()


@dataclass(frozen=True)
class DumpColumn:
    name: str
    data_type: str
    width: int | None = None

    @property
    def definition(self) -> str:
        return f"varchar({self.width})" if self.width is not None else self.data_type


@dataclass(frozen=True)
class DumpTable:
    name: str
    columns: tuple[DumpColumn, ...]
    indexes: tuple[tuple[str, str], ...]


def _read_table(name: str, lines: Iterator[tuple[int, str]]) -> DumpTable:
    columns = {}
    indexes = {}
    separator_needed = False
    trailing_comma = False
    for lineno, line in lines:
        if line == TABLE_END:
            if not columns or trailing_comma:
                raise _error(lineno, f"{name}의 컬럼 정의가 불완전합니다.")
            return DumpTable(name, tuple(columns.values()), tuple(indexes.items()))
        if separator_needed and not trailing_comma:
            raise _error(lineno, f"{name}의 컬럼 정의 사이에 쉼표가 필요합니다.")
        separator_needed = True
        trailing_comma = line.endswith(",")
        definition = line.strip().removesuffix(",")
        if (match := COLUMN.fullmatch(definition)) and not indexes:
            column = _identifier(match[1], lineno)
            if column in columns:
                raise _error(lineno, f"{name}에 중복 컬럼이 있습니다.")
            width = int(match[3]) if match[3] else None
            data_type = {"int": "integer", "float": "real"}.get(match[2], "character varying")
            columns[column] = DumpColumn(column, data_type, width)
        elif match := INDEX.fullmatch(definition):
            index = _identifier(match[1], lineno)
            column = _identifier(match[2], lineno)
            if column not in columns or index in indexes:
                raise _error(lineno, f"{name}의 인덱스 정의가 잘못되었습니다.")
            indexes[index] = column
        else:
            raise _error(lineno, f"{name}에 지원하지 않는 테이블 정의가 있습니다.")
    raise SeedError(f"dw.sql에서 {name}의 테이블 정의가 끝나기 전에 파일이 종료되었습니다.")


def _unescape(match: re.Match[str]) -> str:
    character = match[1]
    return "'" if character is None else ESCAPES.get(character, character)


@dataclass(frozen=True)
class InsertBatch:
    table: DumpTable
    statement: str
    start: int
    line: int

    def rows(self) -> Iterator[list[str | None]]:
        statement = self.statement
        position = self.start
        if position == len(statement):
            raise _error(self.line, f"{self.table.name}의 INSERT에 행이 없습니다.")
        while position < len(statement):
            if statement[position] != "(":
                raise _error(self.line, f"{self.table.name}의 행 시작이 잘못되었습니다.")
            position += 1
            row = []
            for index, column in enumerate(self.table.columns, start=1):
                match = VALUE.match(statement, position)
                end = ")" if index == len(self.table.columns) else ","
                if match is None or match["end"] != end:
                    raise _error(self.line, f"{self.table.name}의 행 값 또는 컬럼 수가 잘못되었습니다.")
                if match["null"]:
                    value = None
                elif column.width is not None and match["text"] is not None:
                    value = MYSQL_ESCAPE.sub(_unescape, match["text"][1:-1])
                    if "\0" in value or len(value) > column.width:
                        raise _error(self.line, f"{self.table.name}.{column.name}의 문자열 값이 잘못되었습니다.")
                elif column.width is None and match["number"] is not None:
                    value = match["number"]
                    if column.data_type == "integer" and not INTEGER.fullmatch(value):
                        raise _error(self.line, f"{self.table.name}.{column.name}에는 정수가 필요합니다.")
                else:
                    raise _error(self.line, f"{self.table.name}.{column.name}의 값과 자료형이 일치하지 않습니다.")
                row.append(value)
                position = match.end()
            end = ";" if position == len(statement) - 1 else ","
            if statement[position:position + 1] != end:
                raise _error(self.line, f"{self.table.name}의 행 구분자가 잘못되었습니다.")
            position += 1
            yield row


class DumpReader:
    def __init__(self, stream: BinaryIO):
        self.stream = stream
        self.digest = sha256()

    def _lines(self) -> Iterator[tuple[int, str]]:
        for lineno, raw in enumerate(self.stream, start=1):
            self.digest.update(raw)
            try:
                yield lineno, raw.decode("utf-8").rstrip("\r\n")
            except UnicodeDecodeError as exc:
                raise _error(lineno, "UTF-8로 읽을 수 없습니다.") from exc

    def __iter__(self) -> Iterator[DumpTable | InsertBatch]:
        lines = self._lines()
        tables = {}
        headers = iter(("CREATE DATABASE dw;", "USE dw;"))
        header = next(headers)
        complete = False
        for lineno, line in lines:
            if line.startswith("-- Dump completed on ") and tables:
                complete = True
            elif not line.strip() or line.startswith("--"):
                continue
            elif complete:
                raise _error(lineno, "덤프 완료 표시 뒤에 SQL 구문이 있습니다.")
            elif header is not None:
                if line != header:
                    raise _error(lineno, "BeaverBench dw 덤프 헤더가 필요합니다.")
                header = next(headers, None)
            elif match := CREATE_TABLE.fullmatch(line):
                name = _identifier(match[1], lineno)
                if name in tables:
                    raise _error(lineno, f"{name}의 테이블 정의가 중복되었습니다.")
                table = _read_table(name, lines)
                tables[name] = table
                yield table
            elif match := INSERT.match(line):
                name = _identifier(match[1], lineno)
                if name not in tables:
                    raise _error(lineno, f"{name}의 테이블 정의가 없습니다.")
                yield InsertBatch(tables[name], line, match.end(), lineno)
            elif not MYSQL_DIRECTIVE.fullmatch(line):
                raise _error(lineno, "지원하지 않는 MySQL 덤프 구문입니다.")
        if not complete:
            raise SeedError("dw.sql에서 덤프 완료 표시를 찾을 수 없습니다.")
