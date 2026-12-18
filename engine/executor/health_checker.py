import httpx
from typing import Optional, Tuple
from engine.models.target_env import TargetEnvironmentConfig
from engine.security.ssrf_protector import SSRFProtector, SSRFValidationError


class HealthChecker:
    """Pre-flight liveness probe checking target application availability before executing test suite."""

    @classmethod
    async def check_health(cls, config: TargetEnvironmentConfig) -> Tuple[bool, str]:
        health_url = f"{config.base_url.rstrip('/')}{config.health_check_path}"

        # SSRF Security Validation & IP Pinning (retry across pre-validated IPs without extra DNS lookup)
        try:
            orig_host, resolved_ips = SSRFProtector.resolve_and_validate(health_url, config)
        except SSRFValidationError as err:
            return False, f"SSRF Security Violation: {err}"

        last_exc: Optional[Exception] = None
        async with httpx.AsyncClient(verify=config.verify_ssl, follow_redirects=False) as client:
            for ip_addr in resolved_ips:
                pinned_url, host_header = SSRFProtector.pin_url_to_ip(health_url, ip_addr)
                headers = dict(config.custom_headers)
                if not any(k.lower() == "host" for k in headers):
                    headers["Host"] = host_header
                extensions = {"sni_hostname": orig_host} if pinned_url.lower().startswith("https://") else None
                try:
                    res = await client.get(
                        pinned_url,
                        headers=headers,
                        timeout=config.timeout_seconds,
                        extensions=extensions,
                        follow_redirects=False,
                    )
                    if res.status_code in [200, 201, 204, 301, 302, 404]:
                        return True, f"Target environment healthy (HTTP {res.status_code})."
                    return False, f"Target health probe returned HTTP {res.status_code}."
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    last_exc = exc
                    continue
                except httpx.RequestError as exc:
                    return False, f"Target environment unreachable at {health_url}: {str(exc)}"
        return False, f"Target environment unreachable at {health_url}: {str(last_exc)}"
