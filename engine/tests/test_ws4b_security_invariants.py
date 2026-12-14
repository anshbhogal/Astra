"""WS4b failing-first & permanent security tests: TLS verify_ssl/SNI, ASGITransport pinning, Git clone flags."""

import datetime as _dt
import ipaddress
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from engine.analyzer.repo_cloner import GitRepoCloner
from engine.executor.health_checker import HealthChecker
from engine.executor.httpx_runner import HTTPXTestRunner
from engine.models.target_env import EnvironmentType, TargetEnvironmentConfig
from engine.models.test_spec import TestSpecification, TestType


def _create_ephemeral_ca_and_leaf(tmp_path, leaf_san_dns: str):
    """Create a self-signed CA cert and leaf cert with SAN=leaf_san_dns for local TLS verification."""
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ASTRA Test CA")])
    now = _dt.datetime.now(_dt.timezone.utc)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=5))
        .not_valid_after(now + _dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, leaf_san_dns)])
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_name)
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=5))
        .not_valid_after(now + _dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(leaf_san_dns)]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = tmp_path / "ca.pem"
    cert_pem = tmp_path / "leaf.pem"
    key_pem = tmp_path / "leaf.key"
    ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_pem.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_pem.write_bytes(
        leaf_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return ca_pem, cert_pem, key_pem


class _OkHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def log_message(self, format, *args):
        return


def test_verify_ssl_defaults_true_for_external_and_forbids_false():
    ext_cfg = TargetEnvironmentConfig(base_url="https://api.example.com", environment_type=EnvironmentType.EXTERNAL)
    assert ext_cfg.verify_ssl is True

    local_cfg = TargetEnvironmentConfig(base_url="http://localhost:8000", environment_type=EnvironmentType.LOCAL_SANDBOX)
    assert local_cfg.verify_ssl is False

    with pytest.raises(ValueError, match="verify_ssl"):
        TargetEnvironmentConfig(
            base_url="https://api.example.com",
            environment_type=EnvironmentType.EXTERNAL,
            verify_ssl=False,
        )

    with pytest.raises(ValueError, match="verify_ssl"):
        TargetEnvironmentConfig.from_dict({
            "base_url": "https://api.example.com",
            "environment_type": "EXTERNAL",
            "verify_ssl": False,
        })


@pytest.mark.asyncio
async def test_https_sni_hostname_drives_cert_verification_and_rejects_mismatch(tmp_path, monkeypatch):
    """WS4b (2): IP-pinned HTTPS must verify certificate hostname via sni_hostname and reject mismatch."""
    ca_pem, cert_pem, key_pem = _create_ephemeral_ca_and_leaf(tmp_path, "good.example.com")

    server = HTTPServer(("127.0.0.1", 0), _OkHandler)
    ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_ctx.load_cert_chain(certfile=str(cert_pem), keyfile=str(key_pem))
    server.socket = ssl_ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_port
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        # Pretend DNS returns a public IP in SSRF check OR return 127.0.0.1 with test patch;
        # we want pin_url_to_ip -> 127.0.0.1 while SSRF check accepts the resolved IP via patched _is_private_or_reserved
        # Cleanest: mock SSRFProtector.resolve_and_validate to return ("127.0.0.1", host) as a pinned IP,
        # so HTTPXTestRunner & HealthChecker rewrite URL to https://127.0.0.1:<port> AND pass sni_hostname=host.
        monkeypatch.setenv("SSL_CERT_FILE", str(ca_pem))

        async def _check_host(host: str):
            cfg = TargetEnvironmentConfig(
                base_url=f"https://{host}:{port}",
                environment_type=EnvironmentType.EXTERNAL,
            )
            assert cfg.verify_ssl is True
            with patch(
                "engine.security.ssrf_protector.SSRFProtector.resolve_and_validate",
                return_value=(host, ["127.0.0.1"]),
            ):
                healthy, msg = await HealthChecker.check_health(cfg)
                spec = TestSpecification(
                    id="tls-check",
                    name="TLS Hostname Check",
                    endpoint_id="ep-tls",
                    test_type=TestType.HAPPY_PATH,
                    method="GET",
                    path="/health",
                )
                run_res = await HTTPXTestRunner.run_spec(spec, cfg)
                return healthy, msg, run_res

        # Mismatched SAN ("bad.example.com" vs leaf SAN "good.example.com") MUST fail TLS verification
        bad_healthy, bad_msg, bad_res = await _check_host("bad.example.com")
        assert bad_healthy is False, f"Expected hostname-mismatched HTTPS to fail health check, got {bad_msg}"
        assert bad_res["outcome"] == "ERROR", f"Expected hostname-mismatched HTTPS to error, got {bad_res}"

        # Matching SAN ("good.example.com") MUST pass even with URL rewritten to 127.0.0.1:<port>
        good_healthy, good_msg, good_res = await _check_host("good.example.com")
        assert good_healthy is True, f"Expected sni_hostname=good.example.com to verify, got {good_msg}"
        assert good_res["outcome"] == "PASS" and good_res["status_code"] == 200
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_asgi_transport_bypass_requires_injected_transport_not_url_string(monkeypatch):
    """WS4b (3): http://testserver via real transport fails DNS; injected ASGITransport works for any hostname."""
    def fail_dns(host, *args, **kwargs):
        raise socket.gaierror(-2, f"Name or service not known: {host}")

    monkeypatch.setattr(socket, "getaddrinfo", fail_dns)

    spec = TestSpecification(
        id="asgi-test",
        name="Testserver DNS check",
        endpoint_id="ep-1",
        test_type=TestType.HAPPY_PATH,
        method="GET",
        path="/ping",
    )

    # Real transport hitting http://testserver MUST NOT bypass SSRF/DNS check
    cfg_real = TargetEnvironmentConfig(
        base_url="http://testserver",
        environment_type=EnvironmentType.LOCAL_SANDBOX,
    )
    res_real = await HTTPXTestRunner.run_spec(spec, cfg_real)
    assert res_real["outcome"] == "ERROR"
    assert "Could not resolve IP address" in (res_real.get("error_message") or "")

    # Injected ASGITransport bypasses DNS cleanly regardless of URL hostname
    async def simple_asgi_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'{"ok":true}'})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=simple_asgi_app)) as asgi_client:
        cfg_ext = TargetEnvironmentConfig(
            base_url="https://any-arbitrary-host.invalid",
            environment_type=EnvironmentType.EXTERNAL,
        )
        res_asgi = await HTTPXTestRunner.run_spec(spec, cfg_ext, custom_client=asgi_client)
        assert res_asgi["outcome"] == "PASS"
        assert res_asgi["status_code"] == 200


def test_git_cloner_disables_http_redirects_enforces_https_protocol_and_no_env_local_override(tmp_path, monkeypatch):
    """WS4b (4): Clone command adds http.followRedirects=false, sets GIT_ALLOW_PROTOCOL=https, and ignores env local override."""
    monkeypatch.setenv("ALLOW_LOCAL_TEST_REPO", "1")
    monkeypatch.setenv("ASTRA_ALLOW_LOCAL_TEST_REPO", "true")

    cloner = GitRepoCloner()
    assert cloner.allow_local_test_repo is False

    seen = {}

    def fake_popen(cmd, env=None, stdout=None, stderr=None):
        seen["cmd"] = list(cmd)
        seen["env"] = dict(env or {})
        raise RuntimeError("stop-after-capture")

    with (
        patch("engine.security.ssrf_protector.SSRFProtector.validate_url", return_value=(True, "github.com")),
        patch("engine.security.ssrf_protector.SSRFProtector.resolve_and_validate", return_value=("github.com", ["93.184.216.34"])),
        patch("engine.analyzer.repo_cloner.subprocess.Popen", side_effect=fake_popen),
    ):
        with pytest.raises(RuntimeError, match="stop-after-capture"):
            cloner.clone("https://github.com/org/repo.git", tmp_path / "out")

    cmd = seen["cmd"]
    # "-c", "http.followRedirects=false" must appear in clone argv
    redirect_idx = [i for i, tok in enumerate(cmd) if tok == "http.followRedirects=false"]
    assert redirect_idx and cmd[redirect_idx[0] - 1] == "-c", f"Missing http.followRedirects=false in {cmd}"
    assert seen["env"].get("GIT_ALLOW_PROTOCOL") == "https"
