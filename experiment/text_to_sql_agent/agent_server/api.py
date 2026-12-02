from typing import Annotated
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import FastAPI, Path
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from .config import Settings
from .schemas import AgentResponse, ChatRequest
from .service import AgentService


def create_app(settings: Settings | None = None, *, llm_client_factory=None, mcp_factory=None) -> FastAPI:
    app = FastAPI(title="Text-to-SQL LLM Agent", version="1.0.0")
    app.state.settings = settings if settings is not None else Settings.from_env()
    app.state.agent = AgentService(
        app.state.settings, llm_client_factory=llm_client_factory, mcp_factory=mcp_factory,
    )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, _error):
        response = AgentResponse(status="error", msg="요청 형식이 올바르지 않습니다. /docs의 입력 형식을 확인하세요.")
        return JSONResponse(status_code=422, content=response.model_dump(mode="json"))

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/agent/results/{result_id}")
    async def download_result(result_id: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]):
        settings = app.state.settings
        source = urlsplit(settings.mcp_url)
        prefix = source.path.rstrip("/").rsplit("/", 1)[0]
        url = urlunsplit((source.scheme, source.netloc, f"{prefix}/results/{result_id}", "", ""))
        client = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=settings.mcp_timeout_seconds)
        try:
            response = await client.send(client.build_request("GET", url), stream=True)
        except httpx.HTTPError:
            await client.aclose()
            return JSONResponse({"detail": "조회 결과 서버에 연결할 수 없습니다."}, status_code=502)

        async def close():
            await response.aclose()
            await client.aclose()

        if response.status_code != 200:
            await close()
            return JSONResponse({"detail": "조회 결과 파일이 없거나 가져올 수 없습니다."},
                                status_code=404 if response.status_code == 404 else 502)
        return StreamingResponse(response.aiter_bytes(), media_type="application/x-ndjson",
                                 headers={"Content-Disposition": 'attachment; filename="query-result.ndjson"',
                                          "Cache-Control": "no-store"}, background=BackgroundTask(close))

    @app.post(
        "/agent/chat", response_model=AgentResponse,
        summary="선택한 LLM과 MCP로 질문에 답변",
        responses={code: {"model": AgentResponse} for code in (422, 500, 502, 504)},
    )
    async def chat(request: ChatRequest):
        code, response = await app.state.agent.chat(request)
        return JSONResponse(status_code=code, content=response.model_dump(mode="json"))

    return app
