"""Exercise the real MinIO client with an isolated, in-memory HTTP test double."""

import asyncio
import base64
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pymupdf
import pytest
from PIL import Image

from app.agents.agent_service import image_to_data_url
from app.agents.context import InvoiceSettings
from app.agents.nodes import assess_document_quality_node, preprocess_document_node
from app.providers import object_storage as storage


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "PDF"])
def test_object_pipeline(objects, fmt):
    if fmt == "PDF":
        with pymupdf.open() as pdf:
            for i in range(2):
                page = pdf.new_page(width=72, height=108)
                page.insert_text((10, 40), f"TEST {i}")
            data = pdf.tobytes()
        mime = "application/pdf"
    else:
        output = BytesIO()
        image = Image.new("RGB", (100, 150), "white")
        exif = Image.Exif()
        exif[274] = 6
        image.save(output, format=fmt, exif=exif)
        data = output.getvalue()
        mime = f"image/{fmt.lower()}"
    storage.ensure_bucket()
    bucket = "test-bucket"
    key = "invoices/synthetic/original"
    digest = sha256(data).hexdigest()
    storage.upload_to_minio(data, key, content_type=mime, bucket_name=bucket)
    assert objects[f"/{bucket}/{key}"] == (data, mime, digest)
    runtime = SimpleNamespace(
        context=SimpleNamespace(
            settings=InvoiceSettings(
                bucket_name="fallback",
                processed_root="processed",
                min_image_width=50,
                min_image_height=50,
                blur_threshold=5,
            )
        )
    )
    state = {
        "invoice_id": str(uuid4()),
        "version": 2,
        "bucket_name": bucket,
        "file_path": key,
        "file_hash": digest,
    }
    state.update(asyncio.run(preprocess_document_node(state, runtime)))
    pages = state["processed_pages"]
    assert len(pages) == (2 if fmt == "PDF" else 1)
    quality = asyncio.run(assess_document_quality_node(state, runtime))[
        "document_quality"
    ]
    assert quality["acceptable"] == (fmt == "PDF")
    for number, page_key in enumerate(pages, 1):
        assert page_key.endswith(f"/page_{number:04d}.jpg")
        page, mime, digest = objects[f"/{bucket}/{page_key}"]
        assert mime == "image/jpeg" and sha256(page).hexdigest() == digest
        with Image.open(BytesIO(page)) as decoded:
            assert decoded.format == "JPEG"
            assert decoded.size == ((200, 300) if fmt == "PDF" else (150, 100))
        url = image_to_data_url(bucket, page_key)
        assert url.startswith("data:image/jpeg;base64,")
        assert base64.b64decode(url.split(",")[1], validate=True) == page
        storage.delete_object(bucket, page_key)
    storage.delete_object(bucket, key)
    assert not objects
    with pytest.raises(storage.ObjectMissing):
        storage.read_document(bucket, key, limit=1000)
