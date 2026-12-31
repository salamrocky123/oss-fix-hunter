"""OpenRouter free-model discovery and chat completion client with fallback."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"


@dataclass(frozen=True)
class FreeModel:
    model_id: str
    name: str
    context_length: int


class OpenRouterError(RuntimeError):
    """Raised when all free OpenRouter models fail for a request."""


def _is_zero_cost(pricing: dict[str, Any] | None) -> bool:
    if not pricing:
        return False
    try:
        prompt = float(pricing.get("prompt", "1"))
        completion = float(pricing.get("completion", "1"))
        return prompt == 0.0 and completion == 0.0
    except (TypeError, ValueError):
        return False


def rank_free_models(
    models: list[FreeModel],
    preferred_keywords: tuple[str, ...] = (
        "coder",
        "deepseek",
        "qwen",
        "glm",
        "intellect",
        "nemotron",
        "gemma",
        "llama",
        "mistral",
    ),
) -> list[FreeModel]:
    """Rank free models preferring strong coding/reasoning models and larger context."""

    def score(m: FreeModel) -> tuple[int, int, int]:
        low = m.model_id.lower()
        # Avoid tiny 1b-3b models when larger ones exist.
        tiny_penalty = 0 if any(tok in low for tok in ("1.7b", "1b", "2b", "3b", "nano")) else 1
        kw_rank = 0
        for idx, kw in enumerate(preferred_keywords):
            if kw in low:
                kw_rank = len(preferred_keywords) - idx
                break
        return (tiny_penalty, kw_rank, m.context_length)

    return sorted(models, key=score, reverse=True)


def fetch_free_models(
    timeout: int = 30,
    preferred_keywords: tuple[str, ...] | None = None,
) -> list[FreeModel]:
    """Fetch currently available zero-cost (:free) models from OpenRouter."""
    req = urllib.request.Request(
        OPENROUTER_MODELS_URL,
        headers={"Accept": "application/json", "User-Agent": "oss-fix-hunter/0.1"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    excluded_tokens = ("lyria", "whisper", "tts", "flux", "dall-e", "image", "audio", "embed")
    models: list[FreeModel] = []
    for item in payload.get("data", []):
        model_id = str(item.get("id", "")).strip()
        low = model_id.lower()
        if not model_id or model_id.startswith("~"):
            continue
        if any(tok in low for tok in excluded_tokens):
            continue
        if model_id.endswith(":free"):
            ctx = int(item.get("context_length") or 0)
            models.append(
                FreeModel(
                    model_id=model_id,
                    name=str(item.get("name") or model_id),
                    context_length=ctx,
                )
            )

    if preferred_keywords is not None:
        return rank_free_models(models, preferred_keywords)
    return rank_free_models(models)


class OpenRouterClient:
    """Chat completion client that rotates across OpenRouter free models on failures."""

    def __init__(
        self,
        api_key: str,
        models: list[str] | None = None,
        timeout: int = 90,
        app_title: str = "oss-fix-hunter",
    ) -> None:
        self.api_key = api_key
        self.timeout = timeout
        self.app_title = app_title
        self._models: list[str] | None = models

    def get_models(self) -> list[str]:
        if self._models is None:
            discovered = fetch_free_models(timeout=min(self.timeout, 30))
            self._models = [m.model_id for m in discovered]
            if "openrouter/free" not in self._models:
                self._models.append("openrouter/free")
        return list(self._models)

    def chat(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.1,
        max_tokens: int = 4096,
        max_models_to_try: int = 6,
    ) -> tuple[str, str]:
        """Return (assistant_content, model_id_used). Retries across free models on error."""
        if not self.api_key:
            raise OpenRouterError("OPENROUTER_API_KEY is not set.")

        models = self.get_models()[:max_models_to_try]
        if not models:
            raise OpenRouterError("No free models available on OpenRouter.")

        errors: list[str] = []
        for model_id in models:
            body = json.dumps(
                {
                    "model": model_id,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                OPENROUTER_CHAT_URL,
                data=body,
                method="POST",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "X-Title": self.app_title,
                    "User-Agent": "oss-fix-hunter/0.1",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                choices = data.get("choices") or []
                if not choices:
                    errors.append(f"{model_id}: empty choices")
                    continue
                content = (choices[0].get("message") or {}).get("content") or ""
                content = content.strip()
                if not content:
                    errors.append(f"{model_id}: empty content")
                    continue
                return content, model_id
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:200]
                except Exception:
                    pass
                errors.append(f"{model_id}: HTTP {exc.code} {detail}")
                if exc.code == 401:
                    raise OpenRouterError(f"OpenRouter authentication failed: {detail}") from exc
                if exc.code == 429:
                    time.sleep(1.5)
                continue
            except Exception as exc:
                errors.append(f"{model_id}: {exc}")
                continue

        raise OpenRouterError("All free models failed: " + " | ".join(errors))
