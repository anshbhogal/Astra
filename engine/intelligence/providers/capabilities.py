"""
Provider Capabilities Registry.
"""

from dataclasses import dataclass
from typing import Dict


@dataclass
class ProviderCapabilities:
    provider_name: str
    configurable_model: str
    supports_json_schema: bool = True
    supports_system_prompt: bool = True
    supports_temperature: bool = True
    max_context_tokens: int = 128000


CAPABILITIES_REGISTRY: Dict[str, ProviderCapabilities] = {
    "gemini": ProviderCapabilities(
        provider_name="gemini",
        configurable_model="gemini-1.5-flash",
        supports_json_schema=True,
        max_context_tokens=1000000,
    ),
}
