import re
import time
from urllib.parse import quote, urlparse
import httpx
from typing import Dict, Any, Optional
from engine.models.test_spec import TestSpecification, TestOutcome
from engine.models.target_env import TargetEnvironmentConfig
from engine.security.ssrf_protector import SSRFProtector, SSRFValidationError
from engine.security.redactor import TelemetryRedactor
from engine.assertions.evaluator import AssertionEvaluator


class HTTPXTestRunner:
    """Async HTTP test runner executing TestSpecification instances against target environments."""

    @classmethod
    async def run_spec(cls, spec: TestSpecification, config: TargetEnvironmentConfig, custom_client: Optional[httpx.AsyncClient] = None) -> Dict[str, Any]:
        # Substitute path parameters across FastAPI/OpenAPI ({x}, {x:type}), Flask (<type:x>, <x>), and Express (:x) syntaxes
        target_path = spec.path
        for k, v in spec.path_params.items():
            # Preserve slashes only if converter explicitly includes ':path' (e.g. {file_path:path} or <path:file_path>)
            has_path_converter = bool(
                re.search(rf"\{{{re.escape(k)}:path\}}|<path:{re.escape(k)}>", target_path)
            )
            encoded_val = quote(str(v), safe="/" if has_path_converter else "")
            target_path = re.sub(rf"\{{{re.escape(k)}(?::[a-zA-Z0-9_]+)?\}}", encoded_val, target_path)
            target_path = re.sub(rf"<(?:[a-zA-Z0-9_]+:)?{re.escape(k)}>", encoded_val, target_path)
            target_path = re.sub(rf"(?<=/)[:]{re.escape(k)}(?=/|$)", encoded_val, target_path)

        unresolved = re.findall(r"\{[^{}]+\}|<[^<>]+>|(?<=/)[:][A-Za-z_][A-Za-z0-9_]*", target_path)
        if unresolved:
            return {
                "outcome": TestOutcome.ERROR.value,
                "status_code": None,
                "request_data": cls._build_redacted_request_telemetry(
                    f"{config.base_url.rstrip('/')}{target_path}", spec
                ),
                "response_data": None,
                "response_body_truncated": False,
                "execution_time_ms": 0.0,
                "assertion_failures": [],
                "error_message": f"Unresolved path template placeholders: {', '.join(unresolved)}",
            }

        url = f"{config.base_url.rstrip('/')}{target_path}"

        # 1. SSRF Security Check & Single-Lookup IP Pinning (anti-DNS-rebinding)
        # In-memory ASGI bypass is keyed strictly on an injected ASGITransport object, never on URL text.
        is_in_memory_asgi = (
            custom_client is not None
            and isinstance(getattr(custom_client, "_transport", None), httpx.ASGITransport)
        )
        if is_in_memory_asgi:
            orig_host = (urlparse(url).hostname or "asgi-inmemory")
            candidate_targets = [(url, urlparse(url).netloc or orig_host)]
        else:
            try:
                orig_host, resolved_ips = SSRFProtector.resolve_and_validate(url, config)
            except SSRFValidationError as err:
                return {
                    "outcome": TestOutcome.ERROR.value,
                    "status_code": None,
                    "request_data": cls._build_redacted_request_telemetry(url, spec),
                    "response_data": None,
                    "response_body_truncated": False,
                    "execution_time_ms": 0.0,
                    "assertion_failures": [],
                    "error_message": f"SSRF Security Violation: {err}"
                }

            candidate_targets = [SSRFProtector.pin_url_to_ip(url, ip_addr) for ip_addr in resolved_ips]

        # Combine Headers
        base_headers = dict(config.custom_headers)
        base_headers.update(spec.headers)

        if spec.auth_ref and isinstance(spec.auth_ref, dict):
            auth_type = spec.auth_ref.get("type", "").lower()
            if auth_type == "bearer":
                base_headers["Authorization"] = "Bearer default-test-token"

        start_time = time.perf_counter()

        client_ctx = (
            custom_client
            if custom_client
            else httpx.AsyncClient(verify=config.verify_ssl, follow_redirects=False)
        )
        should_close = custom_client is None

        try:
            try:
                res = None
                last_connect_exc: Optional[Exception] = None
                for pinned_url, host_header in candidate_targets:
                    req_headers = dict(base_headers)
                    if not any(k.lower() == "host" for k in req_headers):
                        req_headers["Host"] = host_header
                    extensions = (
                        {"sni_hostname": orig_host}
                        if (not is_in_memory_asgi and pinned_url.lower().startswith("https://"))
                        else None
                    )
                    try:
                        res = await client_ctx.request(
                            method=spec.method,
                            url=pinned_url,
                            headers=req_headers,
                            params=spec.query_params,
                            json=spec.body if spec.body and spec.method in ["POST", "PUT", "PATCH"] else None,
                            timeout=float(spec.timeout_ms) / 1000.0,
                            extensions=extensions,
                            follow_redirects=False,
                        )
                        break
                    except (httpx.ConnectError, httpx.ConnectTimeout) as conn_exc:
                        last_connect_exc = conn_exc
                        continue
                if res is None:
                    assert last_connect_exc is not None
                    raise last_connect_exc
                duration_ms = (time.perf_counter() - start_time) * 1000.0

                try:
                    res_body = res.json()
                except Exception:
                    res_body = {"raw_text": res.text}

                # Evaluate Assertions
                res_headers = dict(res.headers)
                failures = AssertionEvaluator.evaluate(
                    spec=spec,
                    status_code=res.status_code,
                    response_body=res_body,
                    response_headers=res_headers,
                    duration_ms=duration_ms
                )

                outcome = TestOutcome.PASS.value if len(failures) == 0 else TestOutcome.FAIL.value

                # Sanitize Telemetry
                redacted_req = cls._build_redacted_request_telemetry(url, spec, req_headers)
                redacted_res, is_truncated = TelemetryRedactor.redact_and_truncate_response(res_body)

                return {
                    "outcome": outcome,
                    "status_code": res.status_code,
                    "request_data": redacted_req,
                    "response_data": redacted_res,
                    "response_body_truncated": is_truncated,
                    "execution_time_ms": round(duration_ms, 2),
                    "assertion_failures": failures,
                    "error_message": None
                }

            except httpx.TimeoutException:
                duration_ms = (time.perf_counter() - start_time) * 1000.0
                return {
                    "outcome": TestOutcome.TIMEOUT.value,
                    "status_code": None,
                    "request_data": cls._build_redacted_request_telemetry(url, spec, req_headers),
                    "response_data": None,
                    "response_body_truncated": False,
                    "execution_time_ms": round(duration_ms, 2),
                    "assertion_failures": [],
                    "error_message": f"Execution timed out after {spec.timeout_ms}ms."
                }

            except httpx.RequestError as exc:
                duration_ms = (time.perf_counter() - start_time) * 1000.0
                return {
                    "outcome": TestOutcome.ERROR.value,
                    "status_code": None,
                    "request_data": cls._build_redacted_request_telemetry(url, spec, req_headers),
                    "response_data": None,
                    "response_body_truncated": False,
                    "execution_time_ms": round(duration_ms, 2),
                    "assertion_failures": [],
                    "error_message": f"Network/HTTP Execution Error: {str(exc)}"
                }
        finally:
            if should_close:
                await client_ctx.aclose()

    @classmethod
    def _build_redacted_request_telemetry(cls, url: str, spec: TestSpecification, raw_headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        headers = raw_headers or spec.headers
        return {
            "url": url,
            "method": spec.method,
            "headers": TelemetryRedactor.redact_headers(headers),
            "query_params": spec.query_params,
            "body": TelemetryRedactor.redact_json_payload(spec.body) if spec.body else None
        }
