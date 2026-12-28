"""The HTTP API (docs/03-contracts-mcp.md, Section 6). There is no login: keep it on localhost.

    uv run --env-file .env uvicorn api.main:app

Then open http://localhost:8000/docs.
"""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Annotated

from fastapi import Body, Depends, FastAPI, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from agent.approvals import (
    Answer,
    ApprovalRequest,
    Info,
    OpenRequest,
    Question,
    RefusalCode,
    Refused,
    list_requests,
    load_request,
    record_info,
    record_question,
)
from api.service import MAX_FILE_SIZE, Run, RunCrashed, Service, open_service

_HTTP_STATUS: dict[RefusalCode, int] = {
    "NOT_FOUND": 404,
    "WRONG_ROLE": 403,
    "ALREADY_DECIDED": 409,
    "WAITING_FOR_INFO": 409,
    "NO_OPEN_QUESTION": 409,
    "ALREADY_RUNNING": 409,
    "INVALID": 422,
}


def _get_service(request: Request) -> Service:
    service: Service = request.app.state.service
    return service


Connected = Annotated[Service, Depends(_get_service)]


def create_app(connect: Callable[[], AbstractAsyncContextManager[Service]]) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with connect() as service:
            app.state.service = service
            yield

    app = FastAPI(title="p2p-agent", lifespan=lifespan)
    # A web page in the user's browser must not reach the API through a host name of its own.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.exception_handler(Refused)
    async def refused(request: Request, error: Refused) -> JSONResponse:
        return JSONResponse({"code": error.code, "message": str(error)}, _HTTP_STATUS[error.code])

    @app.exception_handler(RunCrashed)
    async def crashed(request: Request, error: RunCrashed) -> JSONResponse:
        logging.getLogger("uvicorn.error").error("%s", error, exc_info=error)
        content = {"code": "CRASHED", "message": str(error), "thread_id": error.thread_id}
        return JSONResponse(content, 500)

    @app.post("/invoices")
    async def submit_invoice(file: UploadFile, service: Connected) -> Run:
        return await service.submit(await file.read(MAX_FILE_SIZE + 1))

    @app.get("/invoices/{thread_id}")
    async def get_run(thread_id: str, service: Connected) -> Run:
        return await service.get(thread_id)

    @app.post("/invoices/{thread_id}/continue")
    async def continue_run(thread_id: str, service: Connected) -> Run:
        return await service.resume(thread_id)

    @app.get("/approvals")
    def get_open_requests(service: Connected) -> list[OpenRequest]:
        return list_requests(service.agent_db_url)

    @app.get("/approvals/{thread_id}")
    def get_request(thread_id: str, service: Connected) -> ApprovalRequest:
        return load_request(service.agent_db_url, thread_id)

    @app.post("/approvals/{thread_id}")
    async def decide(
        thread_id: str,
        answer: Annotated[Answer | Question, Body(discriminator="decision")],
        service: Connected,
    ) -> Run:
        if isinstance(answer, Answer):
            return await service.decide(thread_id, answer)
        await run_in_threadpool(record_question, service.agent_db_url, thread_id, answer)
        return await service.get(thread_id)

    @app.post("/approvals/{thread_id}/info")
    def give_info(thread_id: str, info: Info, service: Connected) -> ApprovalRequest:
        record_info(service.agent_db_url, thread_id, info)
        return load_request(service.agent_db_url, thread_id)

    return app


app = create_app(open_service)
