from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from .config import Settings
from .results import ResultStore
from .schemas import BaseResponse, ChatRequest
from .service import BaseService


def create_app(settings: Settings | None = None, *, llm_client_factory=None, database=None) -> FastAPI:
    settings = settings if settings is not None else Settings.from_env()
    store = ResultStore()
    service = BaseService(settings, store, llm_client_factory=llm_client_factory, database=database)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            store.close()

    app = FastAPI(title="Text-to-SQL Base API", version="1.0.0", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, _error):
        response = BaseResponse(status="error", msg="요청 형식이 올바르지 않습니다. /docs에서 입력 형식을 확인하세요.")
        return JSONResponse(status_code=422, content=response.model_dump(mode="json"))

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/base/results/{result_id}")
    async def download_result(result_id: str):
        path = store.download_path(result_id)
        if path is None:
            return JSONResponse({"detail": "조회 결과 파일이 없거나 만료되었습니다."}, status_code=404)
        return FileResponse(path, filename="query-result.ndjson", media_type="application/x-ndjson",
                            headers={"Cache-Control": "no-store"})

    @app.post("/base/chat", response_model=BaseResponse, summary="SQL을 생성하고 조회 결과로 답변",
              responses={code: {"model": BaseResponse} for code in (422, 500, 502, 504)})
    async def chat(request: ChatRequest):
        code, response = await service.chat(request)
        return JSONResponse(status_code=code, content=response.model_dump(mode="json"))

    return app
