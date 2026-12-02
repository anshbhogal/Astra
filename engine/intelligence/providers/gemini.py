"""
Google Gemini LLM Provider Implementation.
ASTRA single external LLM provider integration.
"""

import os
import json
import time
import httpx
from typing import Dict, Any, Optional
from engine.intelligence.providers.base import BaseLLMProvider, LLMResponse


SUPPORTED_GEMINI_MODELS = {
    "gemini-1.5-flash",
    "gemini-1.5-pro",
    "gemini-2.0-flash-exp",
    "gemini-1.0-pro",
}


class GeminiProvider(BaseLLMProvider):
    """
    Secure Google Gemini LLM Provider.
    Enforces secret isolation, header-based credential transmission,
    and structured JSON schema generation.
    """

    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None):
        # 1. Resolve API key securely (parameter -> env var -> settings fallback)
        resolved_key = api_key or os.environ.get("GEMINI_API_KEY", "")
        if not resolved_key:
            try:
                from app.core.config import settings
                resolved_key = getattr(settings, "GEMINI_API_KEY", "") or ""
            except Exception:
                pass
        self.api_key = resolved_key.strip() if resolved_key else ""

        # 2. Resolve model (parameter -> env var -> default gemini-1.5-flash)
        resolved_model = model or os.environ.get("GEMINI_MODEL", "")
        if not resolved_model:
            try:
                from app.core.config import settings
                resolved_model = getattr(settings, "GEMINI_MODEL", "gemini-1.5-flash")
            except Exception:
                resolved_model = "gemini-1.5-flash"
        self.model = resolved_model.strip() if resolved_model else "gemini-1.5-flash"

        self.base_url = "https://generativelanguage.googleapis.com/v1beta/models"

    @property
    def is_configured(self) -> bool:
        """Returns True if a non-empty API key is present."""
        return bool(self.api_key)

    def __repr__(self) -> str:
        key_status = "present" if self.is_configured else "missing"
        return f"<GeminiProvider(model='{self.model}', api_key={key_status})>"

    async def generate_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        response_schema: Dict[str, Any],
        temperature: float = 0.1,
    ) -> LLMResponse:
        start_time = time.time()

        if not self.is_configured:
            return LLMResponse(
                raw_text="Gemini API Key missing or not configured.",
                structured_data=None,
                latency_ms=0.0,
                model_name=self.model,
                provider_name="gemini",
            )

        # Transmit API key via header to ensure credentials are never leaked in URL paths or proxy logs
        url = f"{self.base_url}/{self.model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }

        full_prompt = (
            f"SYSTEM INSTRUCTIONS:\n{system_prompt}\n\n"
            f"REQUIRED OUTPUT JSON SCHEMA:\n{json.dumps(response_schema)}\n\n"
            f"USER REQUEST:\n{user_prompt}\n\n"
            f"Return ONLY valid raw JSON matching the required schema. Do not include markdown codeblocks or explanation."
        )

        payload = {
            "contents": [{"parts": [{"text": full_prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
            },
        }

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                res = await client.post(url, json=payload, headers=headers)
                elapsed_ms = (time.time() - start_time) * 1000

                if res.status_code == 429:
                    return LLMResponse(
                        raw_text="Gemini API rate limit exceeded (HTTP 429).",
                        structured_data=None,
                        latency_ms=elapsed_ms,
                        model_name=self.model,
                        provider_name="gemini",
                    )
                elif res.status_code in (401, 403):
                    return LLMResponse(
                        raw_text=f"Gemini API authentication failed (HTTP {res.status_code}).",
                        structured_data=None,
                        latency_ms=elapsed_ms,
                        model_name=self.model,
                        provider_name="gemini",
                    )
                elif res.status_code != 200:
                    return LLMResponse(
                        raw_text=f"Gemini API returned error HTTP {res.status_code}",
                        structured_data=None,
                        latency_ms=elapsed_ms,
                        model_name=self.model,
                        provider_name="gemini",
                    )

                data = res.json()
                raw_text = ""
                candidates = data.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts:
                        raw_text = parts[0].get("text", "")

                # Robust JSON extraction and stripping of markdown fences
                clean_text = raw_text.strip()
                if clean_text.startswith("```json"):
                    clean_text = clean_text[7:]
                elif clean_text.startswith("```"):
                    clean_text = clean_text[3:]
                if clean_text.endswith("```"):
                    clean_text = clean_text[:-3]
                clean_text = clean_text.strip()

                try:
                    structured_data = json.loads(clean_text)
                except Exception:
                    structured_data = None

                usage = data.get("usageMetadata", {})
                tokens_in = usage.get("promptTokenCount", 0)
                tokens_out = usage.get("candidatesTokenCount", 0)

                return LLMResponse(
                    raw_text=raw_text,
                    structured_data=structured_data,
                    tokens_input=tokens_in,
                    tokens_output=tokens_out,
                    latency_ms=elapsed_ms,
                    model_name=self.model,
                    provider_name="gemini",
                )

        except httpx.TimeoutException:
            elapsed_ms = (time.time() - start_time) * 1000
            return LLMResponse(
                raw_text="Gemini API request timed out after 60 seconds.",
                structured_data=None,
                latency_ms=elapsed_ms,
                model_name=self.model,
                provider_name="gemini",
            )
        except Exception as exc:
            elapsed_ms = (time.time() - start_time) * 1000
            return LLMResponse(
                raw_text=f"Gemini API connection error: {type(exc).__name__}",
                structured_data=None,
                latency_ms=elapsed_ms,
                model_name=self.model,
                provider_name="gemini",
            )

    async def health_check(self) -> bool:
        """Returns True if the provider is properly configured."""
        return self.is_configured
