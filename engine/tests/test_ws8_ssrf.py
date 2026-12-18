"""WS8(3) SSRF tests: LOCAL_SANDBOX allowed hosts resolving to IPv4-mapped metadata or IPv6 link-local must be blocked."""

import socket

import pytest

from engine.models.target_env import EnvironmentType, TargetEnvironmentConfig
from engine.security.ssrf_protector import SSRFProtector, SSRFValidationError


@pytest.mark.parametrize("allowed_host", ["localhost", "host.docker.internal"])
@pytest.mark.parametrize(
    "resolved_ips",
    [
        ["::ffff:169.254.169.254"],
        ["::ffff:a9fe:a9fe"],
        ["fe80::1"],
        ["fe80::1%eth0"],
        ["127.0.0.1", "::ffff:169.254.169.254"],
        ["127.0.0.1", "fe80::1"],
        ["64:ff9b::169.254.169.254"],
    ],
)
def test_local_sandbox_blocks_allowed_host_resolving_to_mapped_metadata_or_link_local(
    monkeypatch, allowed_host: str, resolved_ips: list[str]
):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        assert host == allowed_host
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, int(port or 8000), 0, 0))
            if ":" in ip
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, int(port or 8000)))
            for ip in resolved_ips
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    cfg = TargetEnvironmentConfig(
        base_url=f"http://{allowed_host}:8000",
        environment_type=EnvironmentType.LOCAL_SANDBOX,
    )
    with pytest.raises(SSRFValidationError):
        SSRFProtector.validate_url(f"http://{allowed_host}:8000/health", cfg)


@pytest.mark.parametrize("bad_ip", ["::ffff:169.254.169.254", "fe80::1"])
def test_local_sandbox_strict_allowlist_blocks_mapped_metadata_and_link_local(monkeypatch, bad_ip: str):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (bad_ip, int(port or 8500), 0, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    cfg = TargetEnvironmentConfig(
        base_url="http://sandbox-target.local:8500",
        environment_type=EnvironmentType.LOCAL_SANDBOX,
        allowed_networks=["sandbox-target.local:8500"],
        metadata={"strict_allowlist_only": True},
    )
    with pytest.raises(SSRFValidationError):
        SSRFProtector.validate_url("http://sandbox-target.local:8500/health", cfg)


def test_local_sandbox_allowed_host_resolving_to_loopback_still_passes(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port or 8500)))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    cfg = TargetEnvironmentConfig(
        base_url="http://sandbox-target.local:8500",
        environment_type=EnvironmentType.LOCAL_SANDBOX,
        allowed_networks=["sandbox-target.local:8500"],
        metadata={"strict_allowlist_only": True},
    )
    ok, host = SSRFProtector.validate_url("http://sandbox-target.local:8500/health", cfg)
    assert ok is True
    assert host == "sandbox-target.local"
