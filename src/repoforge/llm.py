"""Provider-neutral LLM client for OpenAI-compatible Chat Completions.

Any endpoint that speaks the OpenAI protocol works: set ``OPENAI_BASE_URL``,
``OPENAI_API_KEY`` and ``MODEL_NAME`` in ``.env``. Behaviour:

* configurable timeout and up to ``LLM_MAX_RETRIES`` attempts with exponential
  backoff on retryable failures (429/5xx/timeouts);
* every attempt is appended to ``logs/llm_calls.jsonl`` with model, token
  usage and latency - the cost/telemetry trail used by the Phase 7 report;
* ``chat_json`` extracts JSON even when the model wraps it in prose or fences.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from repoforge.config import LOGS_DIR, Settings, load_settings

RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}

# A quota/billing failure never heals on retry - fail fast and tell the user.
_QUOTA_MARKERS = (
    "credit_balance_exhausted",
    "insufficient_quota",
    "exceeded your current quota",
)


def _is_quota_error(body: str) -> bool:
    lowered = body.lower()
    return any(marker in lowered for marker in _QUOTA_MARKERS)


class LLMError(RuntimeError):
    """The model could not be reached or returned unusable output."""


def _extract_json(text: str) -> Any:
    """Pull the first JSON value out of a model response."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        lines = lines[1:]  # drop opening fence (```json)
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    starts = [i for i in (cleaned.find("{"), cleaned.find("[")) if i >= 0]
    if not starts:
        raise LLMError(f"no JSON found in response: {text[:200]!r}")
    start = min(starts)
    try:
        value, _ = json.JSONDecoder().raw_decode(cleaned[start:])
    except json.JSONDecodeError as e:
        raise LLMError(f"invalid JSON in response: {text[:200]!r}") from e
    return value


class LLMClient:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        log_path: Path | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Any = time.sleep,
    ) -> None:
        self.settings = settings or load_settings()
        self.log_path = log_path or (LOGS_DIR / "llm_calls.jsonl")
        self._sleep = sleep
        self._client = httpx.Client(
            base_url=self.settings.llm_base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {self.settings.llm_api_key}"},
            timeout=self.settings.llm_timeout_sec,
            transport=transport,
        )

    # --- configuration checks ----------------------------------------------

    @property
    def configured(self) -> bool:
        s = self.settings
        return bool(s.llm_api_key and s.llm_base_url and s.llm_model)

    # --- calls ---------------------------------------------------------------

    def chat(
        self,
        purpose: str,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> str:
        """Return the assistant message content for *messages*."""
        if not self.configured:
            raise LLMError(
                "LLM is not configured: set OPENAI_API_KEY, OPENAI_BASE_URL and "
                "MODEL_NAME in .env"
            )

        model = model or self.settings.llm_model
        payload: dict[str, Any] = {"model": model, "messages": messages}
        if self.settings.llm_max_tokens > 0:
            # Cap the requested output: gateways like OpenRouter require the
            # balance to afford the FULL requested max_tokens per call.
            payload["max_tokens"] = self.settings.llm_max_tokens
        if extra:
            payload.update(extra)

        attempts = max(1, self.settings.llm_max_retries)
        last_error = "unknown error"

        for attempt in range(1, attempts + 1):
            started = time.perf_counter()
            try:
                response = self._client.post("/chat/completions", json=payload)
            except httpx.HTTPError as e:
                last_error = f"{type(e).__name__}: {e}"
                self._log(purpose, model, 0, 0, started, attempt, ok=False, error=last_error)
                self._backoff(attempt, attempts)
                continue

            latency = int((time.perf_counter() - started) * 1000)

            if response.status_code != 200:
                last_error = f"HTTP {response.status_code}: {response.text[:400]}"
                self._log(purpose, model, 0, 0, started, attempt, ok=False, error=last_error)
                quota = _is_quota_error(response.text)
                if quota:
                    raise LLMError(
                        "LLM quota exhausted - add credits or change "
                        "OPENAI_BASE_URL/OPENAI_API_KEY/MODEL_NAME in .env "
                        f"({last_error[:200]})"
                    )
                if response.status_code in RETRYABLE_STATUS and attempt < attempts:
                    # Gateways that throttle send retry_after (seconds); honour
                    # it instead of retrying inside the same busy window.
                    wait: Any = None
                    try:
                        body = response.json()
                        wait = body.get("retry_after")
                        if wait is None:
                            wait = (body.get("error") or {}).get("retry_after")
                    except (ValueError, AttributeError):
                        pass
                    if wait is not None:
                        self._sleep(min(max(float(wait), 1.0), 90.0))
                    else:
                        self._backoff(attempt, attempts)
                    continue
                raise LLMError(last_error)

            data = response.json()
            try:
                content = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as e:
                last_error = f"unexpected response shape: {json.dumps(data)[:300]}"
                self._log(purpose, model, 0, 0, started, attempt, ok=False, error=last_error)
                raise LLMError(last_error) from e

            usage = data.get("usage") or {}
            if content is None or content == "":
                # Reasoning models can spend the whole output budget thinking
                # and return finish_reason="length" with empty content.
                reasoning = (
                    (data["choices"][0].get("message") or {}).get("reasoning")
                )
                if reasoning:
                    last_error = (
                        "model returned only reasoning tokens (empty content) - "
                        "raise LLM_MAX_TOKENS or use a non-reasoning model"
                    )
                else:
                    last_error = "model returned empty content"
                self._log(
                    purpose,
                    model,
                    int(usage.get("prompt_tokens") or 0),
                    int(usage.get("completion_tokens") or 0),
                    started,
                    attempt,
                    ok=False,
                    error=last_error,
                )
                if attempt < attempts:
                    # Empty content can be a one-off: the model sometimes
                    # thinks past the output cap. Retry before giving up.
                    self._backoff(attempt, attempts)
                    continue
                raise LLMError(last_error)

            self._log(
                purpose,
                model,
                int(usage.get("prompt_tokens") or 0),
                int(usage.get("completion_tokens") or 0),
                started,
                attempt,
                ok=True,
            )
            return content

        raise LLMError(f"failed after {attempts} attempt(s); last error: {last_error}")

    def chat_json(
        self,
        purpose: str,
        messages: list[dict[str, str]],
        **kwargs: Any,
    ) -> Any:
        """``chat`` + JSON extraction (handles ```json fences and prose)."""
        return _extract_json(self.chat(purpose, messages, **kwargs))

    # --- helpers -------------------------------------------------------------

    def _backoff(self, attempt: int, attempts: int) -> None:
        if attempt < attempts:
            self._sleep(min(2**attempt, 15))

    def _log(
        self,
        purpose: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        started: float,
        attempt: int,
        *,
        ok: bool,
        error: str | None = None,
    ) -> None:
        record = {
            "purpose": purpose,
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "attempt": attempt,
            "ok": ok,
            "error": error,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "LLMClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
