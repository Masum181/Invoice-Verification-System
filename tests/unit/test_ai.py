import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage

from app.agents.context import ExtractModels
from app.agents.llm_utils import InvalidOutput, ProviderFailure, parse_output
from app.agents.nodes import (
    _identify_vendor,
    extract_invoice_node,
    generate_explanation_node,
    validate_extraction_schema_node,
)
from app.agents.routing_nodes import route_schema
from app.core.config import settings
from app.providers.llm_providers import vlm_model
from app.schemas.agent import InvoiceExtractionSchema


def runtime(vision=None, text=None):
    return SimpleNamespace(
        context=SimpleNamespace(
            settings=SimpleNamespace(bucket_name="test"),
            models=ExtractModels(vlm_model=vision, llm_model=text),
        )
    )


def extract(outputs, attempts=0):
    vision = AsyncMock()
    vision.ainvoke.side_effect = outputs
    rt = runtime(vision)
    state = {
        "processed_pages": [str(i) for i in range(len(outputs))],
        "extraction_attempts": attempts,
    }
    with patch(
        "app.agents.nodes.image_to_data_url", return_value="data:image/jpeg;base64,AA=="
    ):
        state.update(asyncio.run(extract_invoice_node(state, rt)))
    state.update(asyncio.run(validate_extraction_schema_node(state, rt)))
    return state


ITEM = {
    "description": "Paper",
    "quantity": "1",
    "unit_price": "12.00",
    "amount": "12.00",
}
HEADER = {
    "vendor_name": "Sample",
    "invoice_number": "00042",
    "invoice_date": "2026-04-07",
    "currency": "usd",
    "items": [ITEM],
}
TOTALS = {"subtotal": "12.00", "tax": "0.00", "total": "12.00"}


def test_page_merge():
    result = extract([json.dumps(HEADER), json.dumps(TOTALS)])
    assert route_schema(result) == "valid"
    assert result["raw_extraction"]["total"] == "12.00"
    assert result["raw_extraction"]["invoice_number"] == "00042"
    assert result["raw_extraction"]["items"] == [ITEM]


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "{}",
        "null",
        "not json",
        '{"total":1,"total":2}',
        json.dumps(HEADER | TOTALS | {"items": [{"description": "Incomplete"}]}),
        json.dumps(HEADER | TOTALS | {"tax": 0.25}),
        json.dumps(HEADER | TOTALS | {"approved": True}),
        json.dumps(HEADER | TOTALS | {"currency": "TOOLONG"}),
        json.dumps(HEADER | TOTALS | {"invoice_date": 0}),
    ],
)
def test_reject_invalid_output(raw):
    for n, route in [(0, "retry"), (1, "review")]:
        result = extract([raw], n)
        assert route_schema(result) == route and result["schema_error"]
        assert "not json" not in result["schema_error"]


def test_parse_output_logs_safe_failure_details(caplog):
    private_value = "DO_NOT_LOG"
    with caplog.at_level(logging.WARNING, logger="app.agents.llm_utils"):
        with pytest.raises(InvalidOutput):
            parse_output("not json " + private_value, InvoiceExtractionSchema)
        with pytest.raises(InvalidOutput):
            parse_output(
                json.dumps({"invoice_date": 0, "private_field": private_value}),
                InvoiceExtractionSchema,
            )

    assert "JSON" in caplog.text
    assert "line=1 column=1" in caplog.text
    assert "failed schema validation" in caplog.text
    assert "invoice_date" in caplog.text
    assert "<other>" in caplog.text
    assert "DO_NOT_LOG" not in caplog.text


def test_conflicting_pages_do_not_produce_partial_invoices():
    state = extract(
        [json.dumps(HEADER), json.dumps(TOTALS | {"invoice_number": "different"})]
    )
    assert not state["schema_valid"] and state["raw_extraction"] is None


@pytest.mark.parametrize(("retryable", "route"), [(True, "retry"), (False, "review")])
def test_provider_routing(retryable, route):
    assert route_schema(extract([ProviderFailure(retryable=retryable)])) == route


@pytest.mark.parametrize("status", [200, 401, 429, 503, 0])
def test_cloudflare_request(monkeypatch, status):
    monkeypatch.setattr(settings, "CF_ACCOUNT_ID", "synthetic")
    monkeypatch.setattr(settings, "CF_AI_API_TOKEN", "placeholder")

    def handle(request):
        assert (
            request.url.path
            == f"/client/v4/accounts/synthetic/ai/run/{settings.VLM_MODEL}"
        )
        body = json.loads(request.content)
        assert (
            body["image"] == "data:image/jpeg;base64,AA==" and body["prompt"] == "test"
        )
        if status == 0:
            raise httpx.ReadTimeout("synthetic")
        return httpx.Response(
            status, json={"success": True, "result": {"response": "{}"}}
        )

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            model = vlm_model(client)
            result = model.ainvoke(prompt="test", image="data:image/jpeg;base64,AA==")
            if status == 200:
                assert await result == "{}"
            else:
                with pytest.raises(ProviderFailure) as error:
                    await result
                assert error.value.timeout == (status == 0)
                assert error.value.retryable == (status != 401)

    asyncio.run(check())


def test_truncated_response():
    async def check():
        response = {
            "success": True,
            "result": {"response": "{}", "finish_reason": "length"},
        }
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))
        ) as client:
            with pytest.raises(InvalidOutput):
                await vlm_model(client).ainvoke(
                    prompt="test", image="data:image/jpeg;base64,AA=="
                )

    asyncio.run(check())


def test_cloudflare_missing_response_logs_shape(monkeypatch, caplog):
    monkeypatch.setattr(settings, "CF_ACCOUNT_ID", "synthetic")
    monkeypatch.setattr(settings, "CF_AI_API_TOKEN", "placeholder")
    body = {
        "success": True,
        "result": {"usage": {"completion_tokens": 1}},
        "private": "DO_NOT_LOG",
    }

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))
        ) as client:
            with pytest.raises(InvalidOutput, match="Missing vision response"):
                await vlm_model(client).ainvoke(
                    prompt="test", image="data:image/jpeg;base64,AA=="
                )

    with caplog.at_level(logging.INFO, logger="app.providers.llm_providers"):
        asyncio.run(check())

    assert "response is missing text" in caplog.text
    assert "Cloudflare VLM response JSON" in caplog.text
    assert '"private":"<redacted string>"' in caplog.text
    assert "result_keys=['usage']" in caplog.text
    assert "response_type=missing" in caplog.text
    assert "DO_NOT_LOG" not in caplog.text


def test_cloudflare_accepts_chat_completion_response(monkeypatch):
    monkeypatch.setattr(settings, "CF_ACCOUNT_ID", "synthetic")
    monkeypatch.setattr(settings, "CF_AI_API_TOKEN", "placeholder")
    body = {
        "success": True,
        "result": {
            "response": {"object": "chat.completion"},
            "choices": [
                {
                    "message": {"role": "assistant", "content": '{"total":"12.00"}'},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"completion_tokens": 12},
        },
    }

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))
        ) as client:
            return await vlm_model(client).ainvoke(
                prompt="test", image="data:image/jpeg;base64,AA=="
            )

    assert asyncio.run(check()) == '{"total":"12.00"}'


@pytest.mark.parametrize("mode", ["disabled", "outage", "empty", "valid"])
def test_explanation(mode):
    model = None if mode == "disabled" else AsyncMock()
    if mode == "outage":
        model.ainvoke.side_effect = TimeoutError()
    elif model is not None:
        model.ainvoke.return_value = AIMessage(
            content="Check the tax amount." if mode == "valid" else ""
        )
    state = {
        "decision": "needs_review",
        "validation_results": [
            {
                "rule": "tax",
                "status": "failed",
                "message": "Tax mismatch",
                "details": {"private": "DO_NOT_SEND"},
            },
            {"rule": "dates", "status": "passed", "message": "DO_NOT_SEND"},
        ],
    }
    result = asyncio.run(generate_explanation_node(state, runtime(text=model)))
    assert list(result) == ["explanation"]
    assert "tax" in result["explanation"].lower()
    if model:
        assert "DO_NOT_SEND" not in str(model.ainvoke.await_args)
    if mode == "valid":
        assert result["explanation"] == "Check the tax amount."


@pytest.mark.parametrize(
    "mode", ["valid", "invented", "invalid", "disabled", "outage", "null"]
)
def test_vendor_suggestions_never_verify(mode):
    vendor = SimpleNamespace(id=uuid4(), name="Blue River Supplies")
    model = None if mode == "disabled" else AsyncMock()
    if mode == "outage":
        model.ainvoke.side_effect = ConnectionError()
    elif model is not None:
        value = str(vendor.id) if mode != "invented" else str(uuid4())
        model.ainvoke.return_value = AIMessage(
            content=json.dumps(
                {
                    "vendor_id": None if mode == "null" else value,
                    "confidence": 2 if mode == "invalid" else 0.91,
                    "reason": "Similar name",
                }
            )
        )
    context = runtime(text=model).context
    session = AsyncMock()
    session.scalars.return_value = [vendor]
    factory = AsyncMock()
    factory.__aenter__.return_value = session
    context.session_factory = lambda: factory
    result = asyncio.run(
        _identify_vendor(context, {"vendor_name": "Blue River Supply"})
    )
    assert result["verified"] is False and result["vendor_id"] is None
    assert result.get("suggested_vendor_id") == (
        str(vendor.id) if mode == "valid" else None
    )


@pytest.mark.parametrize("provider", [None, "groq", "ollama"])
def test_model_lifespan(monkeypatch, provider):
    from app.main import app

    monkeypatch.setattr(settings, "provider", provider)
    monkeypatch.setattr(settings, "MINIO_ROOT_USER", None)
    monkeypatch.setattr(settings, "groq_api_key", "synthetic")
    monkeypatch.setattr(settings, "groq_model", "synthetic")
    monkeypatch.setattr(settings, "ollama_model", "synthetic")

    async def check():
        async with app.router.lifespan_context(app):
            vision = app.state.vlm_model
            assert vision.model_name == settings.VLM_MODEL
            assert not vision._client.is_closed
            assert (app.state.llm_model is None) == (provider is None)
        assert app.state.llm_model is None and app.state.vlm_model is None
        assert vision._client.is_closed

    asyncio.run(check())
