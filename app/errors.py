from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException


class APIError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        self.status, self.code, self.message, self.details = status, code, message, details


def _body(status, code, message, details=None, headers=None):
    return JSONResponse({"error": {"code": code, "message": message, "details": details}},
                        status_code=status, headers=headers)


def install(app: FastAPI):
    @app.exception_handler(APIError)
    async def api_error(_, e):
        return _body(e.status, e.code, e.message, e.details)

    @app.exception_handler(RequestValidationError)
    async def invalid(_, e):
        details = [{"field": ".".join(map(str, x["loc"])), "issue": x["msg"]} for x in e.errors()]
        return _body(422, "VALIDATION_ERROR", "Request validation failed", details)

    @app.exception_handler(HTTPException)
    async def http(_, e):
        return _body(e.status_code, "HTTP_ERROR", str(e.detail), headers=e.headers)

    @app.exception_handler(Exception)
    async def crash(_, e):
        return _body(500, "INTERNAL_ERROR", "Internal server error")
