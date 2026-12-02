import asyncio
from dataclasses import dataclass, field
import logging
from time import perf_counter
from uuid import uuid4

from openai import APITimeoutError
from pydantic import ValidationError

from .catalog import load_catalog, select_tables
from .config import Settings
from .database import Database
from .errors import RequestError
from .llm import create_llm_client, resolve_profile
from .prompts import answer_messages, sql_messages
from .readonly_sql import InvalidSQL, validate_readonly_query
from .results import QueryResult, ResultStore
from .schemas import AnswerData, BaseResponse, ChatRequest, ResponseMetadata, SqlOutput


logger = logging.getLogger(__name__)


@dataclass
class RunState:
    request_id: str = field(default_factory=lambda: uuid4().hex)
    model: str | None = None
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    result: QueryResult | None = None


class BaseService:
    def __init__(self, settings: Settings, store: ResultStore, *, llm_client_factory=None, database=None):
        self.settings = settings
        self.store = store
        self.catalog = load_catalog()
        self.llm_client_factory = llm_client_factory or create_llm_client
        self.database = database or Database(settings)

    async def chat(self, request: ChatRequest) -> tuple[int, BaseResponse]:
        started = perf_counter()
        state = RunState()
        code, data, message = 200, None, "success"
        try:
            data, message = await asyncio.wait_for(
                self._execute(request, state), timeout=self.settings.request_timeout_seconds,
            )
        except (asyncio.TimeoutError, APITimeoutError):
            code, message = 504, "요청 처리 제한 시간을 초과했습니다."
        except RequestError as error:
            code, message = error.status_code, str(error)
        except Exception as error:
            code, message = 500, "요청 처리 중 오류가 발생했습니다."
            logger.warning("request_id=%s error_type=%s", state.request_id, type(error).__name__)
        finally:
            if data is None and state.result is not None:
                self.store.discard(state.result.result_id)

        result = state.result if data is not None else None
        download = f"/base/results/{result.result_id}" if result and result.result_id else None
        elapsed = perf_counter() - started
        metadata = ResponseMetadata(
            request_id=state.request_id, provider=request.provider, model_name=state.model, llm_calls=state.llm_calls,
            question_token=state.prompt_tokens, answer_token=state.completion_tokens,
            columns=result.columns if result else None, row_count=result.row_count if result else None,
            download_url=download,
        )
        logger.info("request_id=%s provider=%s http_status=%s elapsed=%.3f llm_calls=%s",
                    state.request_id, request.provider, code, elapsed, state.llm_calls)
        return code, BaseResponse(status="success" if data is not None else "error", msg=message,
                                  data=data, meta_data=[metadata], elapsed_time=elapsed)

    async def _execute(self, request: ChatRequest, state: RunState) -> tuple[AnswerData, str]:
        tables = select_tables(request, self.catalog)
        profile = resolve_profile(self.settings, request.provider)
        state.model = profile.options["model"]
        self.settings.connection_kwargs()
        async with self.llm_client_factory(self.settings, profile) as client:
            content = await self._complete(client, profile.options, sql_messages(request, tables, self.settings), state)
            try:
                generated = SqlOutput.model_validate_json(content).sql
            except ValidationError:
                raise RequestError("LLM이 올바른 SQL 생성 응답을 반환하지 않았습니다.") from None
            if generated is None:
                raise RequestError("지정된 테이블 범위에서 질의에 답할 SQL을 만들 수 없습니다.", 422)
            generated = generated.strip()
            allowed_tables = {self.settings.identifier(table.table_name) for table in tables}
            try:
                query = validate_readonly_query(generated, self.settings.db_schema, allowed_tables)
            except InvalidSQL as error:
                raise RequestError(str(error)) from None

            result = state.result = await self.database.execute(query, self.store)
            message = "success"
            if result.row_count == 0:
                answer = message = "조회 결과가 0건입니다."
            else:
                answer = await self._complete(client, profile.options, answer_messages(request, result), state)
                if result.result_id:
                    message = f"전체 {result.row_count}행 중 {len(result.rows)}행을 표시했습니다. 전체 결과는 다운로드할 수 있습니다."
                    answer = f"{answer}\n\n{message}"
            return AnswerData(rows=result.rows, generated_sql=generated, answer=answer), message

    @staticmethod
    async def _complete(client, options: dict, messages: list[dict[str, str]], state: RunState) -> str:
        state.llm_calls += 1
        try:
            completion = await client.chat.completions.create(messages=messages, **options)
        except (asyncio.TimeoutError, APITimeoutError):
            raise
        except Exception as error:
            logger.warning("request_id=%s llm_call=%s error_type=%s",
                           state.request_id, state.llm_calls, type(error).__name__)
            raise RequestError("LLM API 호출에 실패했습니다. 공급자 설정을 확인하세요.") from None
        usage = completion.usage
        state.prompt_tokens += getattr(usage, "prompt_tokens", 0) or 0
        state.completion_tokens += getattr(usage, "completion_tokens", 0) or 0
        if completion.choices:
            choice = completion.choices[0]
            content = choice.message.content
            if choice.finish_reason == "stop" and not choice.message.refusal and isinstance(content, str) and content.strip():
                return content.strip()
        raise RequestError("LLM이 완전한 응답을 반환하지 않았습니다.")
