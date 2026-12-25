from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm.exc import StaleDataError

from app.core.exception_handlers import register_exception_handlers
from app.middleware.request_size import RequestSizeMiddleware


@pytest.fixture
def client():
    app = FastAPI()
    app.add_middleware(RequestSizeMiddleware)
    register_exception_handlers(app)

    @app.post("/file")
    async def upload(file: UploadFile):
        return {"size": file.size}

    @app.get("/error/{kind}")
    async def error(kind: str):
        if kind == "conflict":
            raise IntegrityError("PRIVATE", None, Exception("PRIVATE"))
        if kind == "database":
            raise OperationalError("PRIVATE", None, Exception("PRIVATE"))
        if kind == "stale":
            raise StaleDataError("PRIVATE")
        if kind == "internal":
            raise HTTPException(500, "PRIVATE")
        raise RuntimeError("PRIVATE")

    with TestClient(app, raise_server_exceptions=False) as transport:
        yield transport


@pytest.mark.parametrize(
    ("kind", "code"),
    [
        ("conflict", 409),
        ("stale", 409),
        ("database", 503),
        ("internal", 500),
        ("unknown", 500),
    ],
)
def test_safe_errors(client, kind, code, caplog):
    response = client.get("/error/" + kind)
    assert response.status_code == code
    assert response.json()["success"] is False
    assert "PRIVATE" not in response.text and "PRIVATE" not in caplog.text


def test_size_limit_before_multipart_parsing(client):
    with patch("app.middleware.request_size.settings") as settings:
        settings.MAX_REQUEST_SIZE = 128
        assert client.post("/file", content=b"x" * 129).status_code == 413
        assert (
            client.post(
                "/file", content=b"x", headers={"Content-Length": "-1"}
            ).status_code
            == 400
        )
        for headers in ({}, {"Content-Length": "1"}):
            result = client.post(
                "/file",
                content=iter([b"--part\r\n", b"x" * 129]),
                headers={
                    **headers,
                    "Content-Type": "multipart/form-data; boundary=part",
                },
            )
            assert result.status_code == 413
            assert result.json()["success"] is False
