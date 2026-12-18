"""WS8 (2) tests: no 0o777 / world-writable directories under /app/scratch, runner uid 10001 + 0o2770 junit_out, and defusedxml JUnit parsing."""

import os
import stat
import uuid
from pathlib import Path

import pytest


def test_no_0o777_in_executor_sources():
    """Verify os.chmod(..., 0o777) is completely removed from executors."""
    for rel in ("engine/execution/unit_test_executor.py", "engine/repair/sandbox_executor.py"):
        src = (Path("/app") / rel).read_text(encoding="utf-8")
        assert "0o777" not in src, f"Forbidden 0o777 found in {rel}"


def test_defusedxml_rejects_entity_expansion_in_regression_gate(tmp_path):
    """JUnit XML parsing must use defusedxml and reject DTD/entity expansion payloads."""
    import defusedxml  # noqa: F401
    from engine.repair.regression_gate import ZeroObservedRegressionGate

    evil_xml = tmp_path / "xxe.xml"
    evil_xml.write_text(
        '<?xml version="1.0"?>'
        '<!DOCTYPE lolz [<!ENTITY lol "lollollol">]>'
        '<testsuite tests="&lol;" failures="0" errors="0" skipped="0"/>',
        encoding="utf-8",
    )
    assert ZeroObservedRegressionGate._parse_junit_xml(evil_xml) is None


def test_defusedxml_rejects_entity_expansion_in_unit_test_executor(tmp_path):
    """UnitTestExecutor JUnit parsing must also use defusedxml (never stdlib ElementTree)."""
    import inspect
    from engine.execution import unit_test_executor

    src = inspect.getsource(unit_test_executor)
    assert "defusedxml" in src
    assert "xml.etree.ElementTree" not in src


def test_no_world_writable_dir_under_scratch_after_runner_exec():
    """Running a sandbox job with output_path creates uid 10001 / mode 2770 junit_out and 0 world-writable dirs under /app/scratch."""
    from engine.execution.sandbox_client import SandboxClient

    scratch = Path(os.environ.get("ASTRA_SCRATCH_DIR", "/app/scratch"))
    if not scratch.is_dir():
        pytest.skip("Not running inside container with /app/scratch")

    job_dir = scratch / "apr" / f"ws8_perm_{uuid.uuid4().hex[:8]}"
    ws_dir = job_dir / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "ok.txt").write_text("hi", encoding="utf-8")
    out_dir = job_dir / "junit_out"

    client = SandboxClient()
    try:
        res = client.execute(
            command=["python", "-c", "open('/junit_out/probe.txt','w').write('ok')"],
            workspace_path=str(ws_dir),
            output_path=str(out_dir),
            timeout_seconds=15,
            image=os.environ.get("UNIT_SANDBOX_IMAGE", "astra-sandbox_runner:latest"),
        )
        assert res.exit_code == 0, res.stderr
        assert (out_dir / "probe.txt").read_text(encoding="utf-8") == "ok"

        st_out = os.stat(out_dir)
        assert st_out.st_uid == 10001
        assert stat.S_IMODE(st_out.st_mode) == 0o2770

        world_writable = []
        for root, dirs, _ in os.walk(scratch):
            for dn in dirs:
                d = Path(root) / dn
                try:
                    mode = os.stat(d).st_mode
                except OSError:
                    continue
                if mode & stat.S_IWOTH:
                    world_writable.append((str(d), oct(stat.S_IMODE(mode))))
        assert not world_writable, f"Found world-writable directories under {scratch}: {world_writable}"
    finally:
        client.cleanup_apr_scratch(job_dir.name)
