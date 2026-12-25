import asyncio
import json
import logging

import httpx
from langchain_core.rate_limiters import InMemoryRateLimiter
from langchain_groq import ChatGroq
from langchain_ollama import ChatOllama

from app.agents.llm_utils import InvalidOutput, ProviderFailure, provider_failure
from app.core.config import settings

logger = logging.getLogger(__name__)


def _redacted_json_shape(value, depth=0):
    if depth >= 8:
        return "<max depth>"
    if isinstance(value, dict):
        entries = list(value.items())[:50]
        shape = {
            str(key): _redacted_json_shape(item, depth + 1)
            for key, item in entries
        }
        if len(value) > len(entries):
            shape["<additional keys>"] = len(value) - len(entries)
        return shape
    if isinstance(value, list):
        items = [_redacted_json_shape(item, depth + 1) for item in value[:10]]
        if len(value) > len(items):
            items.append(f"<{len(value) - len(items)} additional items>")
        return items
    if isinstance(value, str):
        return "<redacted string>" if value else "<redacted empty string>"
    if value is None:
        return None
    return f"<redacted {type(value).__name__}>"


def _completion_text(payload):
    if not isinstance(payload, dict):
        return None

    for key in ("response", "text", "content"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            text_parts = [
                part["text"]
                for part in value
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
            if text_parts:
                return "".join(text_parts)

    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message")
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    text_parts = [
                        part["text"]
                        for part in content
                        if isinstance(part, dict)
                        and isinstance(part.get("text"), str)
                    ]
                    if text_parts:
                        return "".join(text_parts)
            text = choice.get("text")
            if isinstance(text, str):
                return text
    return None


def build_ollama_model() -> ChatOllama:
    if not settings.ollama_model:
        raise ValueError("Ollama requires OLLAMA_MODEL")
    return ChatOllama(
        model=settings.ollama_model,
        base_url=str(settings.ollama_base_url).rstrip("/"),
        temperature=0,
        client_kwargs={"timeout": settings.llm_timeout_seconds},
    )


def _pacing(rpm: int) -> InMemoryRateLimiter | None:
    if not rpm:
        return None
    return InMemoryRateLimiter(requests_per_second=rpm / 60, max_bucket_size=1)


def groq_model(sync_client: httpx.Client, async_client: httpx.AsyncClient) -> ChatGroq:
    if not settings.groq_model or not settings.groq_api_key:
        raise ValueError("Groq requires GROQ_MODEL and GROQ_API_KEY")
    return ChatGroq(
        model=settings.groq_model,
        api_key=settings.groq_api_key,
        temperature=settings.groq_temperature,
        max_tokens=settings.groq_max_tokens,
        timeout=settings.llm_timeout_seconds,
        max_retries=0,
        rate_limiter=_pacing(settings.groq_rpm),
        http_client=sync_client,
        http_async_client=async_client,
    )


class CloudflareVision:
    """Use Workers AI's model-specific prompt/image contract, one JPEG per request."""

    def __init__(self, client: httpx.AsyncClient):
        self.model_name = settings.VLM_MODEL.strip()
        account = settings.CF_ACCOUNT_ID.strip()
        self._token = settings.CF_AI_API_TOKEN.strip()
        if not self.model_name or not account or not self._token:
            raise ValueError("Configure VLM_MODEL, CF_ACCOUNT_ID and CF_AI_API_TOKEN")
        self._client = client
        self._url = f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{self.model_name}"

    async def ainvoke(self, *, prompt: str, image: str) -> str:
        if not image.startswith("data:image/jpeg;base64,"):
            raise InvalidOutput("Expected a processed JPEG")
        max_tokens = 2048
        try:
            async with asyncio.timeout(60):
                response = await self._client.post(
                    self._url,
                    headers={"Authorization": f"Bearer {self._token}"},
                    json={
                        "prompt": prompt,
                        "image": image,
                        "temperature": 0.1,
                        "max_tokens": max_tokens,
                        "stream": False,
                    },
                    timeout=60,
                )
                response.raise_for_status()
        except (httpx.HTTPError, TimeoutError) as exc:
            status_code = (
                exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError)
                else None
            )
            logger.error(
                "Cloudflare VLM request failed: exception_type=%s status_code=%s",
                type(exc).__name__,
                status_code,
            )
            raise provider_failure(exc) from None
        try:
            body = response.json()
        except ValueError:
            logger.error(
                "Cloudflare VLM returned invalid JSON: status_code=%s content_type=%s response_bytes=%s",
                response.status_code,
                response.headers.get("content-type"),
                len(response.content),
            )
            raise InvalidOutput("Invalid vision response") from None
        logger.info(
            "Cloudflare VLM response JSON (scalar values redacted): %s",
            json.dumps(
                _redacted_json_shape(body),
                ensure_ascii=True,
                separators=(",", ":"),
            ),
        )
        if (
            not isinstance(body, dict)
            or body.get("success") is not True
            or body.get("errors")
        ):
            logger.error(
                "Cloudflare VLM returned an unsuccessful response: body_type=%s body_keys=%s success=%s errors_present=%s result_type=%s",
                type(body).__name__,
                sorted(body) if isinstance(body, dict) else None,
                body.get("success") if isinstance(body, dict) else None,
                bool(body.get("errors")) if isinstance(body, dict) else False,
                type(body.get("result")).__name__ if isinstance(body, dict) else None,
            )
            raise ProviderFailure(retryable=False)
        result = body.get("result")
        text = _completion_text(result)
        if text is None and isinstance(result, dict):
            text = _completion_text(result.get("response"))
        if text is None:
            logger.error(
                "Cloudflare VLM response is missing text: result_type=%s result_keys=%s response_type=%s",
                type(result).__name__,
                sorted(result) if isinstance(result, dict) else None,
                (
                    type(result["response"]).__name__
                    if isinstance(result, dict) and "response" in result
                    else "missing"
                ),
            )
            raise InvalidOutput("Missing vision response")
        usage = result.get("usage") or {}
        tokens = usage.get("completion_tokens") if isinstance(usage, dict) else None
        finish_reason = result.get("finish_reason")
        if finish_reason is None:
            choices = result.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                finish_reason = choices[0].get("finish_reason")
        if finish_reason not in (None, "stop", "eos", "end_turn") or (
            isinstance(tokens, int) and tokens >= max_tokens
        ):
            logger.error(
                "Cloudflare VLM response was incomplete: finish_reason=%s completion_tokens=%s",
                finish_reason,
                tokens,
            )
            raise InvalidOutput("Incomplete vision response")
        return text


def vlm_model(async_client: httpx.AsyncClient) -> CloudflareVision:
    return CloudflareVision(async_client)
