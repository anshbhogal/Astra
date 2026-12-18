"""WS5 Core Precision failing-first and verification test suite (Parts A, B, C, D)."""

import ast
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import networkx as nx
import pytest

from engine.analysis.localization import FaultLocalizer
from engine.analyzer.endpoint_extractor import EndpointExtractor
from engine.analyzer.file_scanner import FileScanner
from engine.analyzer.function_extractor import FunctionContract, FunctionExtractor, ParameterSchema
from engine.analyzer.knowledge_graph import ProjectKnowledgeGraph
from engine.analyzer.parsers.javascript import JavaScriptParser
from engine.analyzer.parsers.python_ast import PythonASTParser
from engine.analyzer.parsers.typescript import TypeScriptParser
from engine.execution.unit_test_executor import UnitTestExecutionResult, UnitTestExecutor
from engine.executor.httpx_runner import HTTPXTestRunner
from engine.generator.unit_test_synthesizer import UnitTestSynthesizer
from engine.models.target_env import EnvironmentType, TargetEnvironmentConfig
from engine.models.test_spec import AssertionRule, AssertionType, TestOutcome, TestSpecification, TestType


# ---------------------------------------------------------------------------
# PART A: UnitTestSynthesizer 16-case Type Matrix + Safety + Skips
# ---------------------------------------------------------------------------

TYPE_MATRIX_SOURCE = textwrap.dedent(
    """\
    from datetime import date, datetime
    from decimal import Decimal
    from pathlib import Path
    from typing import Literal, Optional, Union
    from uuid import UUID


    class CustomSession:
        pass


    class InstantiableService:
        def __init__(self, prefix: str):
            self.prefix = prefix

        def tag(self, item: str) -> str:
            return f"{self.prefix}:{item}"

        @staticmethod
        def static_add(x: int, y: int) -> int:
            return x + y

        @classmethod
        def class_label(cls, code: int) -> str:
            return f"{cls.__name__}:{code}"


    class UninstantiableService:
        def __init__(self, session: CustomSession):
            self.session = session

        def run(self, x: int) -> int:
            return x


    def t01_list_int(xs: list[int]) -> int:
        return sum(xs)


    def t02_dict_str_int(d: dict[str, int]) -> int:
        return sum(d.values())


    def t03_optional_int(x: Optional[int]) -> int:
        return 0 if x is None else x + 1


    def t04_pipe_none(x: str | None) -> str:
        return "none" if x is None else x.upper()


    def t05_union(u: Union[int, str]) -> str:
        return str(u)


    def t06_literal(mode: Literal["fast", "safe"]) -> str:
        return mode.upper()


    def t07_tuple(pair: tuple[int, str]) -> str:
        return f"{pair[0]}-{pair[1]}"


    def t08_bool_before_int(flag: bool) -> bool:
        return not flag


    def t09_datetime(ts: datetime) -> str:
        return ts.isoformat()


    def t10_date(d: date) -> str:
        return d.isoformat()


    def t11_uuid(uid: UUID) -> str:
        return str(uid)


    def t12_path(p: Path) -> str:
        return p.name


    def t13_decimal(amount: Decimal) -> Decimal:
        return amount * Decimal("2")


    def t14_unknown_param(sess: CustomSession) -> int:
        return 1


    def t15_untyped_return(x: int):
        return x * 2


    async def t16_async(x: int) -> int:
        return x + 10
    """
)


def test_ws5_a_16_case_type_matrix_and_skip_reporting(tmp_path):
    """16-case type matrix must compile, pass all generated pytest cases with 0 failures, and report skips."""
    mod_file = tmp_path / "type_matrix_mod.py"
    mod_file.write_text(TYPE_MATRIX_SOURCE, encoding="utf-8")

    contracts = FunctionExtractor.extract_from_file(str(mod_file), str(tmp_path))
    assert len(contracts) >= 18

    report = UnitTestSynthesizer.synthesize_suite_with_report(
        contracts=contracts,
        module_name="type_matrix_mod",
        repo_root=str(tmp_path),
    )
    code = report.code
    ast.parse(code)

    # Zero tautological assertions anywhere
    assert "res is not None" not in code
    assert "or True" not in code
    assert "assert True" not in code
    # No pytest-asyncio dependency required; async functions must run with asyncio.run
    assert "asyncio.run(" in code
    assert "@pytest.mark.asyncio" not in code
    # Required stdlib imports for special types
    assert "from datetime import" in code
    assert "from uuid import UUID" in code
    assert "from pathlib import Path" in code
    assert "from decimal import Decimal" in code

    # Skipped contracts reported accurately: t14 (unknown param), t15 (untyped return), UninstantiableService.run
    assert report.skipped_count >= 3
    skipped_fns = {item["function"] for item in report.skipped_reasons}
    assert any("t14_unknown_param" in fn for fn in skipped_fns)
    assert any("t15_untyped_return" in fn for fn in skipped_fns)
    assert any("UninstantiableService.run" in fn for fn in skipped_fns)

    # Execute generated pytest suite in an isolated subprocess
    test_file = tmp_path / "test_generated_matrix.py"
    test_file.write_text(code, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(test_file), "-v", "--tb=short"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Generated suite failed:\n{proc.stdout}\n{proc.stderr}"
    assert "passed" in proc.stdout
    assert "failed" not in proc.stdout.lower()


def test_ws5_a_safe_identifiers_and_repr_paths(tmp_path):
    """Function identifiers must be sanitized, keywords escaped, and paths emitted via repr()."""
    c_kw = FunctionContract(
        function_id="fn_kw",
        qualified_name="mod.class",
        file_path="mod.py",
        source_hash="h1",
        line_number=1,
        parameters=[ParameterSchema(name="x", type_annotation="int")],
        return_schema="int",
    )
    c_evil = FunctionContract(
        function_id="fn_evil",
        qualified_name="mod.1bad-name!",
        file_path="mod.py",
        source_hash="h2",
        line_number=5,
        parameters=[ParameterSchema(name="x", type_annotation="int")],
        return_schema="int",
    )
    evil_root = str(tmp_path) + "'); import os; #"
    code = UnitTestSynthesizer.synthesize_suite_for_contracts([c_kw, c_evil], "my_mod-1.sub", evil_root)
    tree = ast.parse(code)
    fn_names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
    assert all(name.isidentifier() for name in fn_names)
    assert "import os; #" not in code.split("REPO_ROOT = ")[1].splitlines()[0] or repr(evil_root) in code


def test_ws5_a_method_static_classmethod_execution(tmp_path):
    """Instance methods instantiate class, staticmethod/classmethod call via class."""
    mod_file = tmp_path / "svc_mod.py"
    mod_file.write_text(
        textwrap.dedent(
            """\
            class Greeter:
                def __init__(self, greeting: str):
                    self.greeting = greeting

                def greet(self, name: str) -> str:
                    return f"{self.greeting} {name}"

                @staticmethod
                def add_ints(a: int, b: int) -> int:
                    return a + b

                @classmethod
                def cls_name(cls, suffix: str) -> str:
                    return f"{cls.__name__}:{suffix}"
            """
        ),
        encoding="utf-8",
    )
    contracts = FunctionExtractor.extract_from_file(str(mod_file), str(tmp_path))
    report = UnitTestSynthesizer.synthesize_suite_with_report(contracts, "svc_mod", str(tmp_path))
    assert "Greeter.add_ints(" in report.code
    assert "Greeter.cls_name(" in report.code
    assert "Greeter('sample_input').greet(" in report.code or "Greeter(" in report.code

    test_file = tmp_path / "test_svc_mod.py"
    test_file.write_text(report.code, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(test_file), "-q", "--tb=short"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


# ---------------------------------------------------------------------------
# PART B: Endpoint Prefixes, Express Params, TS Balanced Returns, Path Templates, Benchmark Recall
# ---------------------------------------------------------------------------

def test_ws5_b_router_prefix_resolution_and_unresolved_mount(tmp_path):
    """FastAPI APIRouter/include_router, Flask Blueprint/register_blueprint, Express app.use resolve across import graph."""
    (tmp_path / "users.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/users')\n"
        "@router.get('/{user_id:int}')\n"
        "def get_user(user_id: int): return {'id': user_id}\n",
        encoding="utf-8",
    )
    (tmp_path / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "from users import router as users_router\n"
        "app = FastAPI()\n"
        "app.include_router(users_router, prefix='/api/v1')\n",
        encoding="utf-8",
    )
    (tmp_path / "flask_bp.py").write_text(
        "from flask import Blueprint\n"
        "bp = Blueprint('orders', __name__, url_prefix='/orders')\n"
        "@bp.route('/list', methods=['GET'])\n"
        "def list_orders(): return []\n",
        encoding="utf-8",
    )
    (tmp_path / "flask_app.py").write_text(
        "from flask import Flask\n"
        "from flask_bp import bp\n"
        "app = Flask(__name__)\n"
        "app.register_blueprint(bp, url_prefix='/v2')\n",
        encoding="utf-8",
    )
    (tmp_path / "exp_users.js").write_text(
        "const express = require('express');\n"
        "const r = express.Router();\n"
        "r.get('/:userId', (req, res, next) => res.json({}));\n"
        "module.exports = r;\n",
        encoding="utf-8",
    )
    (tmp_path / "exp_app.js").write_text(
        "const express = require('express');\n"
        "const expUsers = require('./exp_users');\n"
        "const app = express();\n"
        "app.use('/api/v1/members', expUsers);\n"
        "app.use(dynamicPrefix(), missingRouter);\n",
        encoding="utf-8",
    )
    (tmp_path / "orphan.py").write_text(
        "from fastapi import APIRouter\n"
        "orphan_router = APIRouter(prefix=DYNAMIC_PREFIX)\n"
        "@orphan_router.get('/ping')\n"
        "def ping(): return True\n",
        encoding="utf-8",
    )

    scanned = FileScanner().scan(tmp_path)
    py_parser = PythonASTParser()
    js_parser = JavaScriptParser()
    funcs = []
    for sf in scanned:
        if sf.language == "Python":
            funcs.extend(py_parser.parse(sf))
        elif sf.language == "JavaScript":
            funcs.extend(js_parser.parse(sf))

    eps = EndpointExtractor().extract(funcs, framework="PYTHON_FASTAPI", source_files=scanned)
    paths = {e.path for e in eps}

    assert "/api/v1/users/{user_id:int}" in paths
    assert "/v2/orders/list" in paths
    assert "/api/v1/members/:userId" in paths

    # Express req/res/next stripped, only path param remains
    exp_ep = next(e for e in eps if e.path == "/api/v1/members/:userId")
    exp_param_names = {p.name for p in exp_ep.parameters}
    assert exp_param_names == {"userId"}

    # Unresolved prefix must keep route with confidence=0.6 and prefix_unresolved=True
    orphan_ep = next(e for e in eps if e.function_name == "ping")
    assert orphan_ep.path == "/ping"
    assert orphan_ep.confidence == pytest.approx(0.6)
    assert getattr(orphan_ep, "metadata", {}).get("prefix_unresolved") is True


def test_ws5_b_typescript_balanced_return_types():
    """TypeScript return type parser must not truncate Promise<{ id: string; meta: { ok: boolean } }>."""
    ts_code = textwrap.dedent(
        """\
        export class OrderCtrl {
          async fetchOrder(id: string): Promise<{ id: string; meta: { ok: boolean } }> {
            return { id, meta: { ok: true } };
          }
          async fetchMap(id: string): Promise<Record<string, Array<{ a: number }>>> {
            return {};
          }
        }
        """
    )
    fns = TypeScriptParser().parse_file("order.ctrl.ts", ts_code)
    fetch_order = next(f for f in fns if f.name == "fetchOrder")
    fetch_map = next(f for f in fns if f.name == "fetchMap")
    assert fetch_order.return_type == "Promise<{ id: string; meta: { ok: boolean } }>"
    assert fetch_map.return_type == "Promise<Record<string, Array<{ a: number }>>>"


@pytest.mark.asyncio
async def test_ws5_b_httpx_runner_substitutes_all_path_template_forms():
    """HTTPXTestRunner substitutes {x}, {x:type}, <type:x>, :x and rejects unresolved templates cleanly."""
    import httpx

    seen_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    async_transport_client = httpx.AsyncClient(transport=transport)
    # Attach ASGITransport check bypass via MockTransport? Wait: check uses ASGITransport or EXTERNAL mock.
    # For local test without DNS, verify via ASGITransport on a tiny ASGI app!
    from fastapi import FastAPI
    mini = FastAPI()

    @mini.get("/items/{item_id}")
    @mini.get("/files/{file_path:path}")
    @mini.get("/users/42")
    @mini.get("/members/99")
    async def ok():
        return {"ok": True}

    asgi_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=mini), base_url="http://testserver")
    cfg = TargetEnvironmentConfig(environment_type=EnvironmentType.EXTERNAL, base_url="http://testserver")

    for template, params, expected in [
        ("/items/{item_id}", {"item_id": "12"}, "/items/12"),
        ("/files/{file_path:path}", {"file_path": "docs/readme.txt"}, "/files/docs/readme.txt"),
        ("/users/<int:user_id>", {"user_id": 42}, "/users/42"),
        ("/members/:memberId", {"memberId": 99}, "/members/99"),
    ]:
        spec = TestSpecification(
            id="s1",
            name="path test",
            endpoint_id="e1",
            test_type=TestType.HAPPY_PATH,
            method="GET",
            path=template,
            path_params=params,
            expected_status=[200],
            assertions=[AssertionRule(type=AssertionType.STATUS_CODE, expected=[200])],
        )
        res = await HTTPXTestRunner.run_spec(spec, cfg, custom_client=asgi_client)
        assert res["outcome"] == TestOutcome.PASS.value, f"{template} -> {res}"
        assert expected in res["request_data"]["url"]

    # Unresolved literal placeholder must ERROR immediately rather than sending literal {missing_id}
    bad_spec = TestSpecification(
        id="s_bad",
        name="unresolved",
        endpoint_id="e1",
        test_type=TestType.HAPPY_PATH,
        method="GET",
        path="/orders/{missing_id}",
        path_params={},
        expected_status=[200],
    )
    bad_res = await HTTPXTestRunner.run_spec(bad_spec, cfg, custom_client=asgi_client)
    assert bad_res["outcome"] == TestOutcome.ERROR.value
    assert "unresolved" in (bad_res["error_message"] or "").lower() or "placeholder" in (bad_res["error_message"] or "").lower()


def test_ws5_b_benchmark_apps_recall():
    """Recall across the 4 benchmark apps must satisfy floor >= 0.90 (and >= 0.98 excluding base_app factory /health)."""
    import importlib
    from fastapi.routing import APIRoute

    total_gt = 0
    total_direct_gt = 0
    total_matched = 0

    for svc in ("auth_service", "banking_service", "ecommerce_service", "student_service"):
        mod = importlib.import_module(f"benchmark_apps.{svc}.app")
        flat_routes = []
        for r in mod.app.routes:
            if hasattr(r, "effective_route_contexts"):
                flat_routes.extend(r.effective_route_contexts())
            else:
                flat_routes.append(r)
        gt = {
            (m, r.path)
            for r in flat_routes
            if isinstance(getattr(r, "original_route", r), APIRoute)
            for m in (r.methods - {"HEAD", "OPTIONS"})
        }
        # base_app.py creates the shared ("GET", "/health") route outside {svc}/
        direct_gt = gt - {("GET", "/health")}

        svc_dir = Path(__file__).resolve().parents[2] / "benchmark_apps" / svc
        sfs = FileScanner().scan(svc_dir)
        fns = [fn for sf in sfs if sf.language == "Python" for fn in PythonASTParser().parse(sf)]
        eps = EndpointExtractor().extract(fns, framework="PYTHON_FASTAPI", source_files=sfs)
        ext = {(e.method.upper(), e.path) for e in eps}

        total_gt += len(gt)
        total_direct_gt += len(direct_gt)
        total_matched += len(gt & ext)

    overall_recall = total_matched / total_gt
    direct_recall = total_matched / total_direct_gt
    assert overall_recall >= 0.90, f"Overall recall {overall_recall:.3f} below 0.90 floor"
    assert direct_recall >= 0.98, f"Direct route recall {direct_recall:.3f} below 0.98 target"


# ---------------------------------------------------------------------------
# PART C: Knowledge Graph Schema 2.0, Call Resolution & FaultLocalizer Paths
# ---------------------------------------------------------------------------

def test_ws5_c_kg_schema_v2_relative_ids_and_ambiguous_calls(tmp_path):
    """KG emits graph_schema_version='2.0', repo-relative node IDs/file_path, 4-tier call resolution, and tracks ambiguity."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "a.py").write_text(
        "def helper():\n    return 1\n"
        "def unique_helper():\n    return 2\n"
        "class Svc:\n"
        "    def step(self):\n        return 3\n"
        "    def run(self):\n        return self.step() + helper()\n",
        encoding="utf-8",
    )
    (tmp_path / "pkg" / "b.py").write_text(
        "def helper():\n    return 9\n"
        "def ambiguous_caller():\n    return unique_helper()\n",
        encoding="utf-8",
    )
    (tmp_path / "pkg" / "c.py").write_text(
        "def unimported_caller():\n    return helper()\n",
        encoding="utf-8",
    )

    sfs = FileScanner().scan(tmp_path)
    fns = [fn for sf in sfs for fn in PythonASTParser().parse(sf)]
    kg = ProjectKnowledgeGraph("v2test").build(sfs, fns, [])

    assert kg.get("graph_schema_version") == "2.0"

    # All node IDs and FUNCTION/MODULE properties.file_path must be repo-relative (no tmp_path prefix)
    abs_marker = str(tmp_path).replace("\\", "/")
    for n in kg["nodes"]:
        assert abs_marker not in n["id"], f"Absolute path leaked into node id: {n['id']}"
        fp = (n.get("properties") or {}).get("file_path")
        if fp:
            assert not os.path.isabs(fp) and abs_marker not in fp, f"Absolute file_path leaked: {fp}"

    calls = [(e["source"], e["target"]) for e in kg["edges"] if e["relationship"] == "CALLS"]
    # 1. same-module: Svc.run -> a.py helper
    assert ("func:pkg/a.py:Svc.run", "func:pkg/a.py:helper") in calls
    # 2. self. method within class: Svc.run -> Svc.step
    assert ("func:pkg/a.py:Svc.run", "func:pkg/a.py:Svc.step") in calls
    # 3. unique global: b.py ambiguous_caller -> a.py unique_helper
    assert ("func:pkg/b.py:ambiguous_caller", "func:pkg/a.py:unique_helper") in calls
    # 4. ambiguous call (`helper` exists in BOTH a.py and b.py; c.py calls `helper` without importing either): NO edge + counted!
    assert all(src != "func:pkg/c.py:unimported_caller" for src, _ in calls)
    assert kg["stats"].get("ambiguous_calls", 0) >= 1


def test_ws5_c_fault_localizer_path_component_exactness():
    """FaultLocalizer must match normalized path components, rejecting empty paths and partial substrings like xa/b.py."""
    g = nx.DiGraph()
    g.add_node("func::empty", type="FUNCTION", properties={"file_path": "", "qualified_name": "handler"})
    g.add_node("func:xa/b.py:handler", type="FUNCTION", properties={"file_path": "xa/b.py", "qualified_name": "handler"})
    g.add_node("func:a/b.py:handler", type="FUNCTION", properties={"file_path": "a/b.py", "qualified_name": "handler"})

    fl = FaultLocalizer(SimpleNamespace(graph=g))

    # Empty frame path returns None
    assert fl._find_pkg_func_node("", "handler") is None
    # Unmatched file must NOT match node with file_path=""
    assert fl._find_pkg_func_node("other/file.py", "handler") is None
    # a/b.py must NOT match xa/b.py
    matched = fl._find_pkg_func_node("/workspace/repo/a/b.py", "handler")
    assert matched == "func:a/b.py:handler"
    # Module name in stack vs different module file must not collide
    assert fl._find_pkg_func_node("c/b.py", "handler") is None


# ---------------------------------------------------------------------------
# PART D: UnitTestExecutor Real Coverage vs Pass Rate
# ---------------------------------------------------------------------------

def test_ws5_d_unit_test_executor_separates_pass_rate_from_coverage():
    """UnitTestExecutionResult must report pass_rate separately and never put pass_rate into line_coverage_percent."""
    import shutil
    import uuid
    scratch_root = Path("/app/scratch")
    if not scratch_root.exists():
        pytest.skip("Requires /app/scratch mounted in astra_backend container")
    ws_dir = scratch_root / f"ws5_cov_{uuid.uuid4().hex[:8]}"
    ws_dir.mkdir(parents=True, exist_ok=True)
    try:
        src_file = ws_dir / "calc.py"
        src_file.write_text(
            textwrap.dedent(
                """\
                def add(a: int, b: int) -> int:
                    return a + b

                def uncovered_branch(x: int) -> int:
                    if x > 999999:
                        y = x * 2
                        z = y + 3
                        return z
                    return x
                """
            ),
            encoding="utf-8",
        )
        contracts = FunctionExtractor.extract_from_file(str(src_file), str(ws_dir))
        result = UnitTestExecutor.execute_for_repo(str(ws_dir), contracts)

        assert isinstance(result, UnitTestExecutionResult)
        assert hasattr(result, "pass_rate")
        assert hasattr(result, "line_coverage_percent")
        assert hasattr(result, "skipped_generation_count")
        assert hasattr(result, "skipped_generation_reasons")
        assert result.pass_rate == pytest.approx(100.0)
        assert result.line_coverage_percent is not None
        assert 0.0 < result.line_coverage_percent < 100.0
    finally:
        shutil.rmtree(ws_dir, ignore_errors=True)
