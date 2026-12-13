"""Tests for ASTRA GitHub Action CI secret handling (F-20)."""

import io
import json
import sys
import warnings
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

ACTION_DIR = Path(__file__).resolve().parent


def test_action_yml_passes_api_key_via_env_not_argv():
    data = yaml.safe_load((ACTION_DIR / "action.yml").read_text(encoding="utf-8"))
    steps = data["runs"]["steps"]
    run_step = next(s for s in steps if "run_astra.py" in s.get("run", ""))
    assert "--api-key" not in run_step["run"]
    assert "ASTRA_API_KEY" in run_step.get("env", {})


def test_run_astra_reads_env_api_key_and_warns_on_cli_flag(monkeypatch):
    if str(ACTION_DIR) not in sys.path:
        sys.path.insert(0, str(ACTION_DIR))
    import run_astra

    fake_resp = MagicMock()
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.read.return_value = json.dumps({"status": "COMPLETED", "summary": {}}).encode("utf-8")

    # 1. Preferred path: ASTRA_API_KEY env var without --api-key CLI flag
    monkeypatch.setenv("ASTRA_API_KEY", "env-secret-token")
    monkeypatch.setattr(sys, "argv", ["run_astra.py", "--server-url", "http://localhost:8000", "--project-id", "proj-1"])
    with patch("urllib.request.urlopen", return_value=fake_resp) as mock_open:
        with pytest.raises(SystemExit) as exc:
            run_astra.main()
        assert exc.value.code == 0
        req = mock_open.call_args[0][0]
        assert req.get_header("Authorization") == "Bearer env-secret-token"

    # 2. Legacy --api-key flag still works for backward compatibility, with deprecation warning
    monkeypatch.delenv("ASTRA_API_KEY", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_astra.py", "--server-url", "http://localhost:8000", "--project-id", "proj-1", "--api-key", "cli-secret"],
    )
    stderr_buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr_buf)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with patch("urllib.request.urlopen", return_value=fake_resp) as mock_open:
            with pytest.raises(SystemExit) as exc:
                run_astra.main()
            assert exc.value.code == 0
            req = mock_open.call_args[0][0]
            assert req.get_header("Authorization") == "Bearer cli-secret"
    assert caught or "deprecated" in stderr_buf.getvalue().lower()
