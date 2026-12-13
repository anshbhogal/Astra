from pathlib import Path
from types import SimpleNamespace

from engine.analysis.localization import FaultLocalizer
from engine.analyzer.endpoint_extractor import EndpointExtractor
from engine.analyzer.file_scanner import FileScanner
from engine.analyzer.knowledge_graph import ProjectKnowledgeGraph
from engine.analyzer.parsers.javascript import JavaScriptParser
from engine.analyzer.parsers.python_ast import PythonASTParser
from engine.analyzer.parsers.typescript import TypeScriptParser


def test_2_2_endpoint_extractor_prefixes_and_false_positives(tmp_path):
    py_file = tmp_path / "routes.py"
    py_file.write_text(
        "from fastapi import FastAPI, APIRouter\n"
        "app = FastAPI()\n"
        "api = APIRouter(prefix='/v1')\n"
        "@api.get('/users/{file_path:path}')\n"
        "def get_user(file_path: str): pass\n"
        "app.include_router(api, prefix='/api')\n"
        "class FakeCache:\n"
        "    def get(self, k): return lambda fn: fn\n"
        "cache = FakeCache()\n"
        "@cache.get('secret_key')\n"
        "def helper(): pass\n",
        encoding="utf-8",
    )
    sf = FileScanner().scan(tmp_path)
    fns = PythonASTParser().parse(sf[0])
    eps = EndpointExtractor().extract(fns, framework="PYTHON_FASTAPI", source_files=sf)
    print("RECORD 2.2 FastAPI:", [(e.method, e.path, [p.__dict__ for p in e.parameters]) for e in eps])
    paths = [e.path for e in eps]
    assert "/api/v1/users/{file_path:path}" in paths, f"FINDING: FastAPI router/include_router prefixes dropped: {paths}"


def test_2_2_nestjs_and_express_variants(tmp_path):
    ts_file = tmp_path / "ctrl.ts"
    ts_file.write_text(
        "@Controller({ path: 'users', version: '1' })\n"
        "export class UsersCtrl {\n"
        "  @Get(['list', 'all'])\n"
        "  findAll(@Body(new ValidationPipe({ whitelist: true })) dto: CreateDto): Promise<{ ok: boolean }> { return { ok: true }; }\n"
        "}\n"
        "@Controller('items')\n"
        "export class ItemsCtrl {\n"
        "  @Get(':itemId')\n"
        "  getOne(@Param('itemId') itemId: string): { id: string } { return { id: itemId }; }\n"
        "}\n",
        encoding="utf-8",
    )
    sf = FileScanner().scan(tmp_path)
    fns = TypeScriptParser().parse(sf[0])
    ext = EndpointExtractor()
    eps = ext.extract(fns, framework="NODE_NESTJS", source_files=sf)
    print("RECORD 2.2 TS fns:", [(f.qualified_name, f.return_type, f.parameters, f.decorators) for f in fns])
    print("RECORD 2.2 NestJS eps:", [(e.method, e.path) for e in eps], "skipped:", ext.skipped_unparseable_controllers)


def test_2_3_jsts_parsing_traps():
    js_code = (
        "function before() {\n"
        "  const s = `hi ${{ a: 1 }}`;\n"
        "  const r = /\\{/g;\n"
        "}\n"
        "function after() { return 1; }\n"
    )
    js_fns = JavaScriptParser().parse_file("traps.js", js_code)
    print("RECORD 2.3 JS trap fns:", [f.qualified_name for f in js_fns])

    ts_code = (
        "class Allman\n"
        "{\n"
        "  async handle(\n"
        "    a: number,\n"
        "    b: string\n"
        "  ): Promise<void> { }\n"
        "}\n"
        "export const arrowFn = async (\n"
        "  req: Request,\n"
        "  res: Response\n"
        ") => { return 1; };\n"
    )
    ts_fns = TypeScriptParser().parse_file("traps.ts", ts_code)
    print("RECORD 2.3 TS Allman+multiline fns:", [(f.qualified_name, f.parameters, f.is_async) for f in ts_fns])
    assert any(f.qualified_name == "after" for f in js_fns), f"FINDING: JS trap broke brace depth, missed after(): {[f.qualified_name for f in js_fns]}"


def test_2_5_express_req_res_query_params(tmp_path):
    js_file = tmp_path / "srv.js"
    js_file.write_text(
        "const express = require('express');\n"
        "const app = express();\n"
        "app.get('/users/:userId', async (req, res) => { res.json([]); });\n",
        encoding="utf-8",
    )
    sf = FileScanner().scan(tmp_path)
    fns = JavaScriptParser().parse(sf[0])
    eps = EndpointExtractor().extract(fns, framework="NODE_EXPRESS", source_files=sf)
    p_names = [(p.name, p.location) for p in eps[0].parameters]
    print("RECORD 2.5 Express params:", p_names)
    assert ("req", "query") not in p_names and ("res", "query") not in p_names, f"FINDING: Express handler params req/res leaked as query params: {p_names}"


def test_2_7_kg_collision_and_fault_localizer(tmp_path):
    f1 = tmp_path / "a.py"
    f2 = tmp_path / "b.py"
    f1.write_text("def helper(): return 1\ndef caller_a(): return helper()\n", encoding="utf-8")
    f2.write_text("def helper(): return 2\ndef caller_b(): return helper()\n", encoding="utf-8")
    sfs = FileScanner().scan(tmp_path)
    fns = []
    for sf in sfs:
        fns.extend(PythonASTParser().parse(sf))
    kg = ProjectKnowledgeGraph("proj").build(sfs, fns, [])
    calls = [e for e in kg["edges"] if e["relationship"] == "CALLS"]
    deps = [e for e in kg["edges"] if e["relationship"] == "DEPENDS_ON"]
    print("RECORD 2.7 KG CALLS edges:", calls)
    print("RECORD 2.7 KG false DEPENDS_ON edges:", deps)

    # FaultLocalizer unparenthesized `or` bug: pkg_file == "" matches ANY norm_path!
    import networkx as nx
    g = nx.DiGraph()
    g.add_node("func:unrelated.py:handler", type="FUNCTION", properties={"file_path": "", "qualified_name": "handler"})
    fl = FaultLocalizer(SimpleNamespace(graph=g))
    node = fl._find_pkg_func_node("completely_different/file.py", "handler")
    print("RECORD 2.7 FaultLocalizer empty file_path match:", node)
    assert node is None, "FINDING: FaultLocalizer._find_pkg_func_node unparenthesized `or` matched empty file_path!"
