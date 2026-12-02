from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, field_validator


Provider = Literal["local", "openai", "openrouter"]


class HistoryMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: StrictStr = Field(min_length=1)

    @field_validator("content")
    @classmethod
    def nonblank_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content must not be blank")
        return value


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: StrictStr = Field(min_length=1)
    history: list[HistoryMessage] = Field(default_factory=list)
    provider: Provider = "local"
    table_name: list[StrictStr] = Field(
        default_factory=list,
        description="조회 허용 테이블명 배열. 생략하면 전체 카탈로그를 사용합니다.",
    )

    @field_validator("query")
    @classmethod
    def nonblank_query(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("query must not be blank")
        return value

    @field_validator("table_name")
    @classmethod
    def nonblank_table_names(cls, names: list[str]) -> list[str]:
        if any(not name.strip() for name in names):
            raise ValueError("table names must not be blank")
        return names


Cell = StrictStr | StrictInt | Annotated[StrictFloat, Field(allow_inf_nan=False)] | StrictBool | None
Row = list[Cell]


class SqlOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sql: Annotated[str, Field(min_length=1, max_length=24000)] | None


class AnswerData(BaseModel):
    rows: list[Row]
    generated_sql: str
    answer: str


class ResponseMetadata(BaseModel):
    request_id: str
    provider: Provider
    model_name: str | None
    llm_calls: int
    question_token: int
    answer_token: int
    columns: list[str] | None = None
    row_count: int | None = None
    download_url: str | None = None


class BaseResponse(BaseModel):
    status: Literal["success", "error"] = "success"
    msg: str = "success"
    meta_data: list[ResponseMetadata] = Field(default_factory=list)
    elapsed_time: float = 0
    data: AnswerData | None = None
