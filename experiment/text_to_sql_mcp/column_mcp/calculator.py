"""Decimal arithmetic over values supplied by the caller."""

from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from typing import Annotated, Literal

from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field, StrictFloat, StrictInt, StrictStr


Operation = Literal["add", "subtract", "average", "min", "max"]
DecimalText = Annotated[
    StrictStr,
    Field(pattern=r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"),
]
Number = StrictInt | Annotated[StrictFloat, Field(allow_inf_nan=False)] | DecimalText


class CalculationResult(BaseModel):
    result: str


def calculate_numbers(
    operation: Operation,
    values: Annotated[
        list[Number],
        Field(min_length=1, max_length=1000, description="숫자 또는 10진수 문자열 목록. subtract에는 두 값을 전달합니다."),
    ],
) -> CalculationResult:
    if operation == "subtract" and len(values) != 2:
        raise ToolError("subtract에는 두 값이 필요합니다. 첫 값에서 두 번째 값을 뺍니다.")

    try:
        numbers = [Decimal(value if isinstance(value, int) else str(value)) for value in values]
    except InvalidOperation:
        raise ToolError("유효한 유한 10진수를 전달하세요.") from None
    if not all(number.is_finite() for number in numbers):
        raise ToolError("NaN 또는 무한대를 계산할 수 없습니다.")
    integer_digits = max(1, max(number.adjusted() + 1 for number in numbers))
    fraction_digits = max(0, max(-number.as_tuple().exponent for number in numbers))
    if max(integer_digits, fraction_digits) > 1000:
        raise ToolError("10진수의 정수부와 소수부는 각각 최대 1000자리까지 지원합니다.")

    # Leave room for carries from 1000 operands and terminating division by their count.
    precision = max(34, integer_digits + fraction_digits + 13)
    with localcontext(Context(prec=precision, rounding=ROUND_HALF_EVEN)):
        match operation:
            case "add":
                result = sum(numbers, Decimal(0))
            case "subtract":
                result = numbers[0] - numbers[1]
            case "average":
                result = sum(numbers, Decimal(0)) / len(numbers)
            case "min":
                result = min(numbers)
            case "max":
                result = max(numbers)
    return CalculationResult(result=str(result))
