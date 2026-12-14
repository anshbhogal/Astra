from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Any, Optional, List


class EnvironmentType(str, Enum):
    LOCAL_SANDBOX = "LOCAL_SANDBOX"
    EXTERNAL = "EXTERNAL"


@dataclass
class TargetEnvironmentConfig:
    base_url: str
    environment_type: EnvironmentType = EnvironmentType.LOCAL_SANDBOX
    health_check_path: str = "/health"
    timeout_seconds: float = 10.0
    allowed_networks: List[str] = field(default_factory=lambda: ["127.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "localhost", "backend", "astra_backend", "postgres", "redis", "host.docker.internal"])
    verify_ssl: Optional[bool] = None
    custom_headers: Dict[str, str] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.environment_type, str):
            self.environment_type = EnvironmentType(self.environment_type)
        if self.verify_ssl is None:
            self.verify_ssl = self.environment_type == EnvironmentType.EXTERNAL
        elif self.environment_type == EnvironmentType.EXTERNAL and self.verify_ssl is False:
            raise ValueError("verify_ssl=False is only allowed for LOCAL_SANDBOX.")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "base_url": self.base_url,
            "environment_type": self.environment_type.value if isinstance(self.environment_type, Enum) else self.environment_type,
            "health_check_path": self.health_check_path,
            "timeout_seconds": self.timeout_seconds,
            "allowed_networks": self.allowed_networks,
            "verify_ssl": self.verify_ssl,
            "custom_headers": self.custom_headers,
            "metadata": self.metadata
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TargetEnvironmentConfig":
        env_type = data.get("environment_type", EnvironmentType.LOCAL_SANDBOX)
        if isinstance(env_type, str):
            env_type = EnvironmentType(env_type)
        raw_verify_ssl = data.get("verify_ssl")
        verify_ssl = bool(raw_verify_ssl) if raw_verify_ssl is not None else None
        return cls(
            base_url=data.get("base_url", "http://localhost:8000"),
            environment_type=env_type,
            health_check_path=data.get("health_check_path", "/health"),
            timeout_seconds=float(data.get("timeout_seconds", 10.0)),
            allowed_networks=data.get("allowed_networks", ["127.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "localhost", "backend", "astra_backend", "postgres", "redis", "host.docker.internal"]),
            verify_ssl=verify_ssl,
            custom_headers=data.get("custom_headers", {}),
            metadata=data.get("metadata", {})
        )
