"""Startup configuration hardening tests for sandbox_runner."""

import pytest
from sandbox_runner.main import get_sandbox_startup_warnings, validate_service_token_for_env


def test_sandbox_runner_rejects_default_token_in_production():
    with pytest.raises(RuntimeError):
        validate_service_token_for_env("production", "astra_sandbox_runner_internal_token_2026")
    with pytest.raises(RuntimeError):
        validate_service_token_for_env("staging", "token_change_in_production_value")
    with pytest.raises(RuntimeError):
        validate_service_token_for_env("production", "")

    # Strong token in production and default token in development both pass
    validate_service_token_for_env("production", "strong_random_prod_sandbox_token_998877")
    validate_service_token_for_env("development", "astra_sandbox_runner_internal_token_2026")


def test_sandbox_runner_startup_warnings():
    warns = get_sandbox_startup_warnings({}, "astra_sandbox_runner_internal_token_2026")
    joined = "\n".join(warns)
    assert "ENVIRONMENT" in joined
    assert "SANDBOX_SERVICE_TOKEN" in joined
    assert get_sandbox_startup_warnings({"ENVIRONMENT": "production"}, "strong_random_prod_sandbox_token_998877") == []
