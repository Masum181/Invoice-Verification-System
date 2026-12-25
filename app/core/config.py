from decimal import Decimal
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, HttpUrl, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    # Ignore legacy payment settings in existing local dotenv files.
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )
    app_name: str = "Invoice Verification System"
    app_env: str = "development"
    app_port: int = Field(8000, ge=1, le=65535)

    postgres_user: str
    postgres_password: str = Field(repr=False)
    postgres_host: str
    postgres_port: int = Field(ge=1, le=65535)
    postgres_db: str

    workflow_timeout_seconds: float = Field(300, gt=0, allow_inf_nan=False)
    outbox_redis_url: SecretStr | None = Field(default=None, repr=False)
    outbox_stream: str = Field(
        "invoice.events", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$"
    )

    @field_validator("outbox_redis_url")
    @classmethod
    def validate_redis_url(cls, value):
        if value is not None:
            url = urlsplit(value.get_secret_value())
            if (
                url.scheme not in {"redis", "rediss"}
                or not url.hostname
                or url.query
                or url.fragment
                or url.port == 0
                or (url.path not in {"", "/"} and not url.path[1:].isdecimal())
            ):
                raise ValueError(
                    "Expected a Redis URL with an optional database number"
                )
        return value

    ALLOWED_TYPE: set[str] = {"application/pdf", "image/jpeg", "image/png"}
    MAX_SIZE: int = Field(10 * 1024 * 1024, gt=0)

    document_s3_bucket: str = Field("invoice", min_length=3, max_length=63)
    document_s3_endpoint_url: HttpUrl = HttpUrl("http://127.0.0.1:9000")
    MINIO_ROOT_USER: str | None = Field(None, repr=False)
    MINIO_ROOT_PASSWORD: str | None = Field(None, repr=False)
    storage_create_bucket: bool = False
    
    storage_connect_timeout: float = Field(5, gt=0, allow_inf_nan=False)
    storage_read_timeout: float = Field(30, gt=0, allow_inf_nan=False)
    max_document_pages: int = Field(12, gt=0)
    max_page_pixels: int = Field(16_000_000, gt=0)
    max_processed_bytes: int = Field(24 * 1024 * 1024, gt=0)
    processed_root: str = Field(
        "processed", max_length=200, pattern=r"^[a-zA-Z0-9_-]+(/[a-zA-Z0-9_-]+)*$"
    )

    @property
    def MAX_REQUEST_SIZE(self) -> int:
        # Allow multipart headers in addition to the file byte limit.
        return self.MAX_SIZE + 64 * 1024

    blur_threshold: float = Field(80, ge=0, allow_inf_nan=False)
    min_image_width: int = Field(1000, gt=0)
    min_image_height: int = Field(1000, gt=0)
    currency_decimals: dict[str, int] = Field(default_factory=dict)
    vendor_tax_rates: dict[str, Decimal] = Field(default_factory=dict)
    auto_approval_limits: dict[str, Decimal] = Field(default_factory=dict)

    VLM_MODEL: str = Field(min_length=1)
    CF_AI_API_TOKEN: str = Field(min_length=1, repr=False)
    CF_ACCOUNT_ID: str = Field(min_length=1)
    provider: Literal["groq", "ollama"] | None = None
    llm_timeout_seconds: float = Field(60, gt=0, allow_inf_nan=False)
    ollama_model: str | None = None
    ollama_base_url: HttpUrl = HttpUrl("http://127.0.0.1:11434")
    groq_model: str | None = None
    groq_api_key: str | None = Field(None, repr=False)
    groq_temperature: float = Field(0, ge=0, le=2)
    groq_max_tokens: int = Field(2048, gt=0)
    groq_rpm: int = Field(0, ge=0)

    SECRET_KEY: str = Field(repr=False)
    ALGORITHM: str
    ENCRYPTION_KEY: str = Field(repr=False)

    @field_validator("document_s3_endpoint_url")
    @classmethod
    def check_endpoint(cls, url: HttpUrl) -> HttpUrl:
        if url.username or url.password or url.path != "/" or url.query or url.fragment:
            raise ValueError(
                "MinIO endpoint requires only a scheme, host and optional port"
            )
        return url

    @model_validator(mode="after")
    def check_settings(self):
        if self.provider == "groq" and not (
            (self.groq_model or "").strip() and (self.groq_api_key or "").strip()
        ):
            raise ValueError("Groq requires GROQ_MODEL and GROQ_API_KEY")
        if self.provider == "ollama" and not (self.ollama_model or "").strip():
            raise ValueError("Ollama requires OLLAMA_MODEL")
        if bool(self.MINIO_ROOT_USER) != bool(self.MINIO_ROOT_PASSWORD):
            raise ValueError("Set both MinIO credentials together")
        if any(not 0 <= value <= 4 for value in self.currency_decimals.values()):
            raise ValueError("Currency decimals must be between 0 and 4")
        if any(not 0 <= rate <= 1 for rate in self.vendor_tax_rates.values()):
            raise ValueError("Vendor tax rates must be fractions between 0 and 1")
        if any(value < 0 for value in self.auto_approval_limits.values()):
            raise ValueError("Approval limits must be nonnegative")
        return self

    @property
    def database_url(self) -> str:
        return URL.create(
            "postgresql+asyncpg",
            username=self.postgres_user,
            password=self.postgres_password,
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        ).render_as_string(hide_password=False)

    CONTENT_SECURITY_POLICY: str = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; "
        "font-src 'self' https: data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self';"
    )
    ALLOWED_HOSTS: list[str] = ["*"]
    CORS_ORIGINS: list[str] = []
    ALLOWED_IPS: set[str] = set()
    BLOCKED_IPS: set[str] = set()
    SUPPORTED_LOCALES: set[str] = {"en", "bn"}
    DEFAULT_LOCALE: str = "en"
    MAINTENANCE_MODE: bool = False
    MAINTENANCE_EXCLUDED_PATHS: set[str] = {
        "/health",
        "/docs",
        "/redoc",
        "/openapi.json",
    }
    MAINTENANCE_ALLOWED_IPS: set[str] = {"127.0.0.1"}


settings = Settings()
