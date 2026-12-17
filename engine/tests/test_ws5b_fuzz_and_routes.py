"""WS5b Precision & Fuzzing Tests (Multi-Mount Routers, create_app nested routes, Synthesizer Fuzzing)."""

import time
from types import SimpleNamespace

from engine.analyzer.endpoint_extractor import EndpointExtractor
from engine.analyzer.models.function import FunctionInfo
from engine.analyzer.parsers.python_ast import PythonASTParser
from engine.analyzer.function_extractor import FunctionContract, ParameterSchema
from engine.generator import unit_test_synthesizer as uts
from engine.generator.unit_test_synthesizer import UnitTestSynthesizer


def _sf(path_obj, root_obj):
    return SimpleNamespace(path=str(path_obj), relative_path=path_obj.relative_to(root_obj).as_posix())


# ---------------------------------------------------------------------------
# WS5b (4): Router mounted more than once + same-file create_app() nested routes
# ---------------------------------------------------------------------------

def test_ws5b_router_mounted_under_two_prefixes_emits_both_endpoints(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    routes_file = tmp_path / "app" / "items.py"
    routes_file.write_text(
        "from fastapi import APIRouter\n\n"
        "items_router = APIRouter()\n\n"
        "@items_router.get('/items')\n"
        "def list_items():\n"
        "    return []\n",
        encoding="utf-8",
    )
    main_file = tmp_path / "app" / "main.py"
    main_file.write_text(
        "from fastapi import FastAPI\n"
        "from app.items import items_router\n\n"
        "app = FastAPI()\n"
        "app.include_router(items_router, prefix='/v1')\n"
        "app.include_router(items_router, prefix='/v2')\n",
        encoding="utf-8",
    )

    parser = PythonASTParser()
    funcs = parser.parse_file(str(routes_file), routes_file.read_text(encoding="utf-8"))
    funcs += parser.parse_file(str(main_file), main_file.read_text(encoding="utf-8"))
    sfs = [_sf(routes_file, tmp_path), _sf(main_file, tmp_path)]

    endpoints = EndpointExtractor().extract(funcs, framework="PYTHON_FASTAPI", source_files=sfs)
    paths = sorted(ep.path for ep in endpoints)
    assert paths == ["/v1/items", "/v2/items"], f"Expected both mounted prefixes, got {paths}"


def test_ws5b_same_file_create_app_with_nested_decorators_extracted(tmp_path):
    app_file = tmp_path / "factory.py"
    code = (
        "from fastapi import FastAPI, APIRouter\n\n"
        "def create_app():\n"
        "    app = FastAPI()\n"
        "    custom = APIRouter(prefix='/api')\n\n"
        "    @custom.get('/health')\n"
        "    def health_check() -> dict:\n"
        "        return {'ok': True}\n\n"
        "    app.include_router(custom, prefix='/v3')\n"
        "    return app\n"
    )
    app_file.write_text(code, encoding="utf-8")
    funcs = PythonASTParser().parse_file(str(app_file), code)
    endpoints = EndpointExtractor().extract(funcs, framework="PYTHON_FASTAPI", source_files=[_sf(app_file, tmp_path)])
    paths = [ep.path for ep in endpoints]
    assert "/v3/api/health" in paths, f"Expected nested create_app route '/v3/api/health', got {paths}"


# ---------------------------------------------------------------------------
# WS5b (5): Fuzzing UnitTestSynthesizer + REPO_ROOT == '/workspace'
# ---------------------------------------------------------------------------

def test_ws5b_fuzz_synthesizer_hostile_annotations_under_1s_no_eval():
    deep_nested = ("list[" * 5000) + "int" + ("]" * 5000)
    evil_literal = "Literal[__import__('os').system('echo PWNED')]"
    huge_literal = "Literal[" + ", ".join(str(i) for i in range(5000)) + "]"

    contracts = [
        FunctionContract(
            function_id="mod:f_deep",
            qualified_name="f_deep",
            file_path="mod.py",
            source_hash="h1",
            line_number=1,
            parameters=[ParameterSchema(name="x", type_annotation=deep_nested, has_default=False)],
            return_schema="int",
        ),
        FunctionContract(
            function_id="mod:f_evil",
            qualified_name="f_evil",
            file_path="mod.py",
            source_hash="h2",
            line_number=5,
            parameters=[ParameterSchema(name="x", type_annotation=evil_literal, has_default=False)],
            return_schema="int",
        ),
        FunctionContract(
            function_id="mod:f_huge_lit",
            qualified_name="f_huge_lit",
            file_path="mod.py",
            source_hash="h3",
            line_number=9,
            parameters=[ParameterSchema(name="x", type_annotation=huge_literal, has_default=False)],
            return_schema="int",
        ),
    ]

    t0 = time.perf_counter()
    res = UnitTestSynthesizer.synthesize_suite_with_report(
        contracts=contracts,
        module_name="mod",
        repo_root="/workspace",
    )
    elapsed = time.perf_counter() - t0

    assert elapsed < 1.0, f"Fuzzed synthesis took too long: {elapsed:.3f}s"
    max_depth = getattr(uts, "MAX_AST_DEPTH", None)
    assert isinstance(max_depth, int) and max_depth <= 64, f"Missing MAX_AST_DEPTH guard: {max_depth}"
    assert "__import__" not in res.code
    assert "system(" not in res.code
    assert "REPO_ROOT = Path('/workspace')" in res.code
    # f_deep and f_evil must be cleanly skipped instead of crashing or emitting unsafe code
    skipped_fns = {item["function"] for item in res.skipped_reasons}
    assert "f_deep" in skipped_fns
    assert "f_evil" in skipped_fns
