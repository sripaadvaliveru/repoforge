"""LLM client tests: retries, error paths, usage logging, JSON extraction."""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest

from repoforge.config import load_settings
from repoforge.llm import LLMClient, LLMError, _extract_json

MESSAGES = [{"role": "user", "content": "hello"}]


def make_client(tmp_path, handler, *, sleep=None, settings=None) -> LLMClient:
    return LLMClient(
        settings or load_settings(),
        log_path=tmp_path / "llm_calls.jsonl",
        transport=httpx.MockTransport(handler),
        sleep=sleep or (lambda _s: None),
    )


def ok_response(content: str = "hi") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        },
    )


def test_chat_returns_content_and_logs_usage(tmp_path):
    with make_client(tmp_path, lambda _r: ok_response("hello")) as client:
        assert client.chat("unit-test", MESSAGES) == "hello"

    record = json.loads((tmp_path / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert record["purpose"] == "unit-test"
    assert record["prompt_tokens"] == 11
    assert record["completion_tokens"] == 7
    assert record["ok"] is True
    assert record["latency_ms"] >= 0


def test_chat_sends_max_tokens_cap(tmp_path):
    # Gateways (OpenRouter) require the balance to afford the requested
    # max_tokens, so the client must send an explicit, configurable cap.
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return ok_response("hello")

    with make_client(tmp_path, handler) as client:
        client.chat("unit-test", MESSAGES)

    assert seen["max_tokens"] == load_settings().llm_max_tokens
    assert seen["max_tokens"] > 0


def test_retryable_status_is_retried_with_backoff(tmp_path):
    calls = {"n": 0}
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="slow down")
        return ok_response("recovered")

    with make_client(tmp_path, handler, sleep=sleeps.append) as client:
        assert client.chat("retry", MESSAGES) == "recovered"

    assert calls["n"] == 2
    assert sleeps == [2]  # exponential backoff, first step
    lines = (tmp_path / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(l)["ok"] for l in lines] == [False, True]


def test_quota_errors_fail_fast_without_retry(tmp_path):
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={
                "error": {
                    "message": "You have no credits remaining.",
                    "type": "insufficient_quota",
                    "code": "credit_balance_exhausted",
                }
            },
        )

    with make_client(tmp_path, handler, sleep=sleeps.append) as client:
        with pytest.raises(LLMError, match="quota exhausted"):
            client.chat("quota", MESSAGES)

    assert sleeps == []  # billing failures must not be retried


def test_non_retryable_status_fails_immediately(tmp_path):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad request")

    with make_client(tmp_path, handler) as client:
        with pytest.raises(LLMError, match="HTTP 400"):
            client.chat("fail", MESSAGES)


def test_transport_errors_are_retried_then_reported(tmp_path):
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with make_client(tmp_path, handler) as client:
        with pytest.raises(LLMError, match="failed after"):
            client.chat("down", MESSAGES)


def test_missing_configuration_is_reported_before_any_call(tmp_path):
    settings = replace(load_settings(), llm_api_key="")

    with make_client(tmp_path, lambda _r: ok_response(), settings=settings) as client:
        with pytest.raises(LLMError, match="not configured"):
            client.chat("unconfigured", MESSAGES)


def test_unexpected_response_shape_raises(tmp_path):
    with make_client(tmp_path, lambda _r: httpx.Response(200, json={"choices": []})) as client:
        with pytest.raises(LLMError, match="unexpected response shape"):
            client.chat("shape", MESSAGES)


def test_chat_json_extracts_fenced_json():
    assert _extract_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_chat_json_extracts_json_from_prose():
    assert _extract_json('Sure! Here you go: {"a": 2} - let me know.') == {"a": 2}


def test_chat_json_supports_arrays():
    assert _extract_json("[1, 2, 3]") == [1, 2, 3]


def test_chat_json_rejects_responses_without_json():
    with pytest.raises(LLMError, match="no JSON"):
        _extract_json("there is nothing structured here")


def test_chat_json_end_to_end(tmp_path):
    def handler(_request: httpx.Request) -> httpx.Response:
        return ok_response('Result:\n```json\n["feature-a", "feature-b"]\n```')

    with make_client(tmp_path, handler) as client:
        assert client.chat_json("discover", MESSAGES) == ["feature-a", "feature-b"]
