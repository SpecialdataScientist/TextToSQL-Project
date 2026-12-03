"""Stable sorting for rows supplied by the caller."""

from decimal import Decimal, InvalidOperation
from operator import itemgetter
from typing import Annotated, Literal

from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, TypeAdapter, ValidationError


DecimalText = Annotated[
    StrictStr,
    Field(pattern=r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"),
]
Number = StrictInt | Annotated[StrictFloat, Field(allow_inf_nan=False)] | DecimalText
Cell = StrictStr | StrictInt | Annotated[StrictFloat, Field(allow_inf_nan=False)] | StrictBool | None
Row = Annotated[list[Cell], Field(min_length=1)]
_number_adapter = TypeAdapter(Number)


class SortKey(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    column_index: int = Field(ge=0, description="정렬할 열 번호. 첫 열은 0입니다.")
    direction: Literal["asc", "desc"] = "asc"
    value_type: Literal["auto", "numeric"] = Field(
        default="auto", description="10진수 문자열을 숫자로 비교하려면 numeric을 사용합니다.",
    )


class SortedRows(BaseModel):
    rows: list[Row]


def _numeric_value(value: Cell, column_index: int) -> Decimal:
    try:
        number = _number_adapter.validate_python(value)
        return Decimal(number if isinstance(number, int) else str(number))
    except (ValidationError, InvalidOperation):
        raise ToolError(f"열 {column_index}의 numeric 정렬에는 숫자 또는 유한한 10진수 문자열을 사용하세요.") from None


def _sort_column(rows: list[Row], order: SortKey) -> list[Row]:
    values_and_rows = []
    null_rows = []
    for row in rows:
        value = row[order.column_index]
        if value is None:
            null_rows.append(row)
        else:
            values_and_rows.append((value, row))

    if order.value_type == "numeric":
        values_and_rows = [(_numeric_value(value, order.column_index), row) for value, row in values_and_rows]
    else:
        types = {type(value) for value, _ in values_and_rows}
        if len(types) > 1 and not types <= {int, float}:
            raise ToolError(f"열 {order.column_index}의 정렬 값은 비교 가능한 자료형이어야 합니다.")

    values_and_rows.sort(key=itemgetter(0), reverse=order.direction == "desc")
    return [row for _, row in values_and_rows] + null_rows


def sort_rows(
    rows: Annotated[list[Row], Field(description="같은 수의 열을 가진 결과 행 목록.")],
    order_by: Annotated[list[SortKey], Field(min_length=1, description="우선순위순으로 정렬 기준을 지정합니다.")],
) -> SortedRows:
    if rows:
        width = len(rows[0])
        if any(len(row) != width for row in rows):
            raise ToolError("모든 행의 열 개수가 같아야 합니다.")
        if any(order.column_index >= width for order in order_by):
            raise ToolError("정렬 기준의 column_index가 행의 열 범위를 벗어났습니다.")

    # Stable sorts give earlier keys priority when applied from last to first.
    for order in reversed(order_by):
        rows = _sort_column(rows, order)
    return SortedRows(rows=rows)
