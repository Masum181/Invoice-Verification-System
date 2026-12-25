import base64
import math
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from threading import Lock
from uuid import uuid4

import cv2
import numpy as np
import pymupdf
from PIL import Image, ImageOps

from app.core.config import settings
from app.providers.object_storage import cleanup_object, read_document, upload_to_minio

# MuPDF must not process two documents concurrently in this process.
_pdf_lock = Lock()
PDF_DPI = 200
IMAGE_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG"}


class InvalidDocument(ValueError):
    pass


def _check_dimensions(width: int, height: int) -> None:
    if min(width, height) <= 0 or width * height > settings.max_page_pixels:
        raise InvalidDocument(
            "Document page exceeds the pixel limit or has invalid dimensions"
        )


@contextmanager
def _pdf(data: bytes):
    if not data.startswith(b"%PDF-"):
        raise InvalidDocument("Invalid PDF header")
    with _pdf_lock:
        try:
            document = pymupdf.open(stream=data, filetype="pdf")
        except (RuntimeError, ValueError) as exc:
            raise InvalidDocument("Unreadable PDF") from exc
    try:
        with _pdf_lock:
            if document.needs_pass:
                raise InvalidDocument("Password-protected PDFs are unsupported")
            if not 1 <= document.page_count <= settings.max_document_pages:
                raise InvalidDocument("Unsupported PDF page count")
        yield document
    finally:
        with _pdf_lock:
            document.close()


def _page(document, index):
    try:
        page = document[index]
        rect = page.rect
        _check_dimensions(
            math.ceil(rect.width * PDF_DPI / 72), math.ceil(rect.height * PDF_DPI / 72)
        )
        return page
    except (RuntimeError, OverflowError) as exc:
        raise InvalidDocument("Invalid PDF page") from exc


def _image(data: bytes, mime_type: str) -> Image.Image:
    try:
        with Image.open(BytesIO(data), formats=("PNG", "JPEG")) as image:
            if (
                image.format != IMAGE_FORMATS.get(mime_type)
                or getattr(image, "n_frames", 1) != 1
            ):
                raise InvalidDocument(
                    "File format does not match its declared image type"
                )
            _check_dimensions(*image.size)
            image.load()
            oriented = ImageOps.exif_transpose(image)
            if "A" in oriented.getbands() or "transparency" in oriented.info:
                rgba = oriented.convert("RGBA")
                white = Image.new("RGB", rgba.size, "white")
                white.paste(rgba, mask=rgba.getchannel("A"))
                return white
            return oriented.convert("RGB")
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise InvalidDocument("Unreadable or oversized image") from exc


def inspect_document(data: bytes, mime_type: str) -> int:
    if mime_type == "application/pdf":
        with _pdf(data) as document, _pdf_lock:
            for index in range(document.page_count):
                _page(document, index)
            return document.page_count
    with _image(data, mime_type):
        return 1


def _render(document, index) -> np.ndarray:
    page = _page(document, index)
    try:
        pixmap = page.get_pixmap(dpi=PDF_DPI, colorspace=pymupdf.csGRAY, alpha=False)
    except (RuntimeError, ValueError) as exc:
        raise InvalidDocument("Unable to render PDF page") from exc
    return np.frombuffer(pixmap.samples, np.uint8).reshape(pixmap.height, pixmap.width)


def _grayscale_pages(data: bytes) -> Iterator[np.ndarray]:
    if data.startswith(b"%PDF-"):
        with _pdf(data) as document:
            with _pdf_lock:
                count = document.page_count
            for index in range(count):
                with _pdf_lock:
                    gray = _render(document, index)
                yield gray
    else:
        mime = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
        with _image(data, mime) as image:
            yield np.asarray(image.convert("L"))


def preprocessing_document_sync(
    bucket: str, source_key: str, checksum: str, prefix: str
) -> list[str]:
    data = read_document(bucket, source_key, limit=settings.MAX_SIZE)
    if sha256(data).hexdigest() != checksum:
        raise InvalidDocument("Original document checksum mismatch")
    # Each attempt owns its output keys so a failed retry cannot delete earlier pages.
    root = f"{prefix}/{uuid4()}"
    pages = []
    total_bytes = 0
    enhancement = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    try:
        for number, gray in enumerate(_grayscale_pages(data), start=1):
            enhanced = enhancement.apply(gray)
            denoised = cv2.fastNlMeansDenoising(enhanced, None, 10, 7, 21)
            ok, encoded = cv2.imencode(".jpg", denoised, [cv2.IMWRITE_JPEG_QUALITY, 95])
            if not ok:
                raise InvalidDocument("Unable to encode page")
            total_bytes += encoded.nbytes
            if total_bytes > settings.max_processed_bytes:
                raise InvalidDocument("Processed document exceeds the byte limit")
            key = f"{root}/page_{number:04d}.jpg"
            pages.append(key)
            upload_to_minio(
                encoded.tobytes(), key, content_type="image/jpeg", bucket_name=bucket
            )
    except Exception:
        for key in pages:
            cleanup_object(bucket, key)
        raise
    return pages


def assess_page_quality(bucket: str, page_key: str, config) -> dict:
    data = read_document(bucket, page_key, limit=settings.max_processed_bytes)
    try:
        with Image.open(BytesIO(data), formats=("JPEG",)) as header:
            _check_dimensions(*header.size)
        gray = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
    except (OSError, Image.DecompressionBombError, InvalidDocument, cv2.error):
        gray = None
    if gray is None:
        return {"acceptable": False, "reason": "Unable to decode processed page"}
    height, width = gray.shape
    blur_score = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    return {
        "width": width,
        "height": height,
        "blur_score": blur_score,
        "acceptable": width >= config.min_image_width
        and height >= config.min_image_height
        and blur_score >= config.blur_threshold,
    }


def image_to_data_url(bucket: str, page_key: str) -> str:
    data = read_document(bucket, page_key, limit=settings.max_processed_bytes)
    return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
