"""
LLM Provider Factory.
Google Gemini is the single external LLM provider for ASTRA.
"""

from typing import Optional
from engine.intelligence.providers.base import BaseLLMProvider
from engine.intelligence.providers.gemini import GeminiProvider


class LLMProviderFactory:
    @staticmethod
    def get_provider(
        provider_name: str = "gemini",
        model: Optional[str] = None,
        api_key: Optional[str] = None,
    ) -> BaseLLMProvider:
        """Returns the configured GeminiProvider instance."""
        return GeminiProvider(api_key=api_key, model=model or "gemini-1.5-flash")
