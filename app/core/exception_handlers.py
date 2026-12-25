import logging
from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from sqlalchemy.orm.exc import StaleDataError
from starlette.exceptions import HTTPException

from app.core.exceptions import AppException

logger = logging.getLogger(__name__)


def _error(code: int, message: str, *, headers=None, **extra):
    return JSONResponse(
        status_code=code,
        headers=headers,
        content={"success": False, "message": message, **extra},
    )


def register_exception_handlers(app: FastAPI):
    @app.exception_handler(AppException)
    async def application_error(request: Request, exc: AppException):
        return _error(
            exc.status_code,
            exc.message if exc.status_code < 500 else "Internal server error.",
        )

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        # Keep authentication challenges, retry information and resource locations.
        message = exc.detail if isinstance(exc.detail, str) else "Request failed."
        if exc.status_code == 500:
            message = HTTPStatus.INTERNAL_SERVER_ERROR.phrase
        return _error(exc.status_code, message, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        errors = [
            {key: error[key] for key in ("loc", "type", "msg")}
            for error in exc.errors()
        ]
        return _error(422, "Validation failed.", errors=errors)

    @app.exception_handler(StaleDataError)
    async def stale_data(request: Request, exc: StaleDataError):
        return _error(409, "Record changed. Refresh and try again.")

    @app.exception_handler(IntegrityError)
    async def integrity_error(request: Request, exc: IntegrityError):
        return _error(409, "Database constraint conflict.")

    @app.exception_handler(DatabaseTimeout)
    @app.exception_handler(OperationalError)
    async def unavailable(request: Request, exc: SQLAlchemyError):
        return _error(503, "Database unavailable.")

    @app.exception_handler(SQLAlchemyError)
    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        # SQL and provider exception strings can include document data or secrets.
        logger.error("Unhandled %s in %s", type(exc).__name__, request.method)
        return _error(500, "Internal server error.")
