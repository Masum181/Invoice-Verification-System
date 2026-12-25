import asyncio
from io import BytesIO
from unittest.mock import MagicMock, patch

import pymupdf
import pytest
from fastapi import HTTPException, UploadFile
from PIL import Image
from starlette.datastructures import Headers

from app.agents import agent_service as images
from app.core.config import settings
from app.providers import object_storage as storage
from app.services.verification_service import validate_upload


def picture(fmt="PNG"):
    data = BytesIO()
    Image.new("RGB", (80, 60), "white").save(data, format=fmt)
    return data.getvalue()


def pdf(*, count=2, encrypted=False):
    with pymupdf.open() as doc:
        for i in range(count):
            page = doc.new_page(width=72, height=108)
            page.insert_text((8, 36), f"Page {i}")
        if encrypted:
            return doc.tobytes(
                encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="test", owner_pw="owner"
            )
        return doc.tobytes()


def validate(data, mime, name):
    file = UploadFile(
        BytesIO(data), filename=name, headers=Headers({"content-type": mime})
    )
    return asyncio.run(validate_upload(file))


@pytest.mark.parametrize(
    ("fmt", "mime", "ext"), [("JPEG", "image/jpeg", "jpg"), ("PNG", "image/png", "png")]
)
def test_image_upload(fmt, mime, ext):
    original = picture(fmt)
    assert validate(original, mime, f"../test.{ext}") == (original, f"test.{ext}", 1)


def test_pdf_limits(monkeypatch):
    original = pdf()
    assert validate(original, "application/pdf", "original.pdf")[2] == 2
    monkeypatch.setattr(settings, "max_document_pages", 1)
    for data in (original, pdf(count=1, encrypted=True), b"%PDF-1.4 invalid"):
        with pytest.raises(HTTPException) as error:
            validate(data, "application/pdf", "test.pdf")
        assert error.value.status_code == 422


def test_reject_invalid_uploads(monkeypatch):
    for data, mime, filename in [
        (b"", "image/jpeg", "empty.jpg"),
        (picture(), "image/jpeg", "a.jpg"),
        (picture(), "image/png", "a.pdf"),
        (b"abc", "text/plain", "x.txt"),
        (picture()[:40], "image/png", "x.png"),
    ]:
        with pytest.raises(HTTPException):
            validate(data, mime, filename)
    monkeypatch.setattr(settings, "max_page_pixels", 100)
    with pytest.raises(HTTPException):
        validate(picture(), "image/png", "large.png")
    monkeypatch.setattr(settings, "MAX_SIZE", 50)
    with pytest.raises(HTTPException) as error:
        validate(picture(), "image/png", "large.png")
    assert error.value.status_code == 413


def test_missing_bucket_is_opt_in(monkeypatch):
    client = MagicMock()
    client.bucket_exists.return_value = False
    monkeypatch.setattr(storage, "get_client", lambda: client)
    monkeypatch.setattr(settings, "storage_create_bucket", False)
    with pytest.raises(storage.StorageError):
        storage.ensure_bucket()
    client.make_bucket.assert_not_called()
    monkeypatch.setattr(settings, "storage_create_bucket", True)
    storage.ensure_bucket()
    client.make_bucket.assert_called_once_with(settings.document_s3_bucket)


def test_read_limit_and_release(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(storage, "get_client", lambda: client)
    response = client.get_object.return_value
    response.read.return_value = b"abcd"
    with pytest.raises(storage.StorageError):
        storage.read_document("bucket", "key", limit=3)
    response.close.assert_called_once()
    response.release_conn.assert_called_once()


def test_page_cleanup_and_integrity():
    from hashlib import sha256

    data = pdf()
    with (
        patch.object(images, "read_document", return_value=data),
        patch.object(
            images,
            "upload_to_minio",
            side_effect=["page", storage.StorageError("test")],
        ) as put,
        patch.object(images, "cleanup_object") as cleanup,
    ):
        with pytest.raises(images.InvalidDocument):
            images.preprocessing_document_sync("bucket", "source", "bad", "pages")
        put.assert_not_called()
        with pytest.raises(storage.StorageError):
            images.preprocessing_document_sync(
                "bucket", "source", sha256(data).hexdigest(), "pages"
            )
        assert [call.args[1] for call in cleanup.call_args_list] == [
            call.args[1] for call in put.call_args_list
        ]
        assert len(cleanup.call_args_list) == 2
