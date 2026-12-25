from dataclasses import dataclass, field
from decimal import Decimal

from langchain_core.language_models.chat_models import BaseChatModel
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from app.core.config import settings
from app.providers.llm_providers import CloudflareVision


@dataclass(frozen=True)
class InvoiceSettings:
    bucket_name: str
    processed_root: str

    blur_threshold: float = 80.0
    min_image_width: int = 1000
    min_image_height: int = 1000

    currency_decimals: dict[str, int] = field(default_factory=dict)
    vendor_tax_rates: dict[str, Decimal] = field(default_factory=dict)
    auto_approval_limits: dict[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class ExtractModels:
    vlm_model: CloudflareVision
    llm_model: BaseChatModel | None


@dataclass(frozen=True, slots=True)
class InvoiceContext:
    session_factory: async_sessionmaker[AsyncSession]

    settings: InvoiceSettings
    models: ExtractModels


def build_invoice_context(session_factory, vlm_model, llm_model) -> InvoiceContext:
    return InvoiceContext(
        session_factory=session_factory,
        settings=InvoiceSettings(
            bucket_name=settings.document_s3_bucket,
            processed_root=settings.processed_root,
            currency_decimals=settings.currency_decimals.copy(),
            vendor_tax_rates=settings.vendor_tax_rates.copy(),
            auto_approval_limits=settings.auto_approval_limits.copy(),
            blur_threshold=settings.blur_threshold,
            min_image_width=settings.min_image_width,
            min_image_height=settings.min_image_height,
        ),
        models=ExtractModels(vlm_model=vlm_model, llm_model=llm_model),
    )
