import importlib
import pkgutil

import pytest
from pydantic import ValidationError

import app
from app.core.config import Settings, settings
from app.main import app as api


def test_imports_and_api_contract():
    for module in pkgutil.walk_packages(app.__path__, "app."):
        importlib.import_module(module.name)
    paths = api.openapi()["paths"]
    invoices = paths["/api/v1/invoices"]
    assert "multipart/form-data" in invoices["post"]["requestBody"]["content"]
    for name, methods in paths.items():
        if name.startswith(("/api/v1/invoices", "/api/v1/metrics")):
            assert all(op.get("security") for op in methods.values())


@pytest.mark.parametrize(
    "bad",
    [
        {"provider": "groq", "groq_api_key": None},
        {"provider": "ollama", "ollama_model": None},
        {"MINIO_ROOT_USER": "alone"},
        {"document_s3_endpoint_url": "http://example.test/bucket"},
        {"currency_decimals": {"USD": 5}},
        {"auto_approval_limits": {"BDT": "-1"}},
        {"vendor_tax_rates": {"supplier": "1.01"}},
        {"workflow_timeout_seconds": 0},
        {"max_document_pages": 0},
        {"processed_root": "../private"},
    ],
)
def test_bad_configuration(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **(settings.model_dump() | bad))


def test_optional_clients_stay_disabled():
    assert settings.provider is None and settings.outbox_redis_url is None
    assert settings.MINIO_ROOT_USER is None
    for value in (
        settings.postgres_password,
        settings.SECRET_KEY,
        settings.ENCRYPTION_KEY,
    ):
        assert value not in repr(settings)
