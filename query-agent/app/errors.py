"""오류 응답. BE·cost-agent와 같은 모양 {isSuccess, code, message, meta}.

스트림이 시작되기 전 실패는 HTTP 오류로, 시작된 뒤 실패는 SSE error 이벤트로 보낸다(같은 code·message).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from enum import Enum

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

log = logging.getLogger("query-agent")


class ErrorCode(Enum):
    VALIDATION_ERROR = (422, "질문을 확인해 주세요.")
    LLM_UNAVAILABLE = (502, "답변을 만드는 AI 서버에 연결하지 못했어요. 잠시 후 다시 시도해 주세요.")
    DB_UNAVAILABLE = (502, "가격 데이터베이스에 연결하지 못했어요. 잠시 후 다시 시도해 주세요.")  # MCP 쪽 연결 실패는 그래프가 답변으로 안내
    INTERNAL_ERROR = (500, "일시적인 오류가 발생했어요. 잠시 후 다시 시도해 주세요.")

    @property
    def status(self) -> int:
        return self.value[0]

    @property
    def message(self) -> str:
        return self.value[1]


def body(code: str, message: str, errors: list[dict] | None = None) -> dict:
    out = {"isSuccess": False, "code": code, "message": message,
           "meta": {"requestId": str(uuid.uuid4()), "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds")}}
    if errors:
        out["errors"] = errors
    return out


def classify(exc: BaseException) -> ErrorCode:
    """그래프 실행 중 예외를 사용자 문구 분류로. 내용은 로그에만 남긴다."""
    try:
        import openai
        if isinstance(exc, openai.OpenAIError):
            return ErrorCode.LLM_UNAVAILABLE
    except ImportError:
        pass
    import psycopg
    if isinstance(exc, psycopg.OperationalError):
        return ErrorCode.DB_UNAVAILABLE
    return ErrorCode.INTERNAL_ERROR


def install_handlers(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        errors = [{"field": ".".join(str(p) for p in e.get("loc", ()) if p != "body"), "reason": e.get("msg", "")}
                  for e in exc.errors()]
        return JSONResponse(body("VALIDATION_ERROR", ErrorCode.VALIDATION_ERROR.message, errors), status_code=422)

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception):
        log.exception("처리하지 못한 오류")
        code = classify(exc)
        return JSONResponse(body(code.name, code.message), status_code=code.status)
