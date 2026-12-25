"""Use synthetic application settings even when the developer has a live .env."""

import os
from secrets import token_hex
from unittest.mock import patch

from cryptography.fernet import Fernet
from pydantic_settings import DotEnvSettingsSource

os.environ.update(
    LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false", LANGCHAIN_TRACING="false"
)
# Load the application's settings singleton before any module builds a client.
# Integration tests select their own database explicitly via TEST_DATABASE_URL.
with (
    patch.object(DotEnvSettingsSource, "__call__", return_value={}),
    patch.dict(
        os.environ,
        {
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": "1",
            "POSTGRES_DB": "test",
            "POSTGRES_USER": "synthetic",
            "POSTGRES_PASSWORD": token_hex(16),
            "SECRET_KEY": token_hex(32),
            "ALGORITHM": "HS256",
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "VLM_MODEL": "@cf/meta/llama-3.2-11b-vision-instruct",
            "CF_ACCOUNT_ID": "synthetic",
            "CF_AI_API_TOKEN": "synthetic",
        },
        clear=True,
    ),
):
    from app.core.config import settings

    assert not settings.outbox_redis_url and not settings.MINIO_ROOT_USER
