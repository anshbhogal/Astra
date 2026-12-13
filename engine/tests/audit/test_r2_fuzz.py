import random
from pathlib import Path

from engine.analyzer.endpoint_extractor import EndpointExtractor
from engine.analyzer.file_scanner import FileScanner
from engine.analyzer.knowledge_graph import ProjectKnowledgeGraph
from engine.analyzer.parsers.javascript import JavaScriptParser
from engine.analyzer.parsers.python_ast import PythonASTParser
from engine.analyzer.parsers.typescript import TypeScriptParser


def _mutate_text(src: str, rng: random.Random) -> str:
    if not src:
        return src
    op = rng.choice(["truncate", "insert_junk", "flip_eol", "bom", "long_line", "quotes_braces"])
    if op == "truncate":
        return src[: rng.randint(0, len(src))]
    if op == "insert_junk":
        pos = rng.randint(0, len(src))
        return src[:pos] + rng.choice(["\x00", "{[(", "*/ /**", "```", "\ud800", "// }}}}\n", "`${{"]) + src[pos:]
    if op == "flip_eol":
        return src.replace("\n", "\r\n")
    if op == "bom":
        return "\ufeff" + src
    if op == "long_line":
        return src + "\n" + ("a = 1 + " * 700) + "0\n"
    return src + "\n" + rng.choice(["'unterminated", "`unterminated ${", "function () { /*", "def broken(:"])


def test_7_1_fuzz_200_mutations_parsers_never_crash():
    rng = random.Random(2026)
    py_seeds = [Path(p).read_text(encoding="utf-8", errors="replace") for p in list(Path("d:/Astra/benchmark_apps").rglob("*.py"))[:8]]
    js_seeds = [
        "const express = require('express'); const app = express(); app.get('/x/:id', (req, res) => { res.send('ok'); });\n",
        "class Foo { async bar(x, y = 1) { return x + y; } }\nexport function baz(a) { return `hi ${a}`; }\n",
    ]
    ts_seeds = [
        "@Controller('users')\nexport class UserController {\n  @Get(':id')\n  findOne(@Param('id') id: string): Promise<any> { return id; }\n}\n",
        "export const f = async (x: number): Promise<number> => { return x * 2; };\n",
    ]

    py_p, js_p, ts_p = PythonASTParser(), JavaScriptParser(), TypeScriptParser()
    ext = EndpointExtractor()

    for i in range(200):
        kind = i % 3
        if kind == 0:
            s = _mutate_text(rng.choice(py_seeds), rng)
            fns = py_p.parse_file(f"fuzz_{i}.py", s)
            eps = ext.extract(fns, framework="PYTHON_FASTAPI")
        elif kind == 1:
            s = _mutate_text(rng.choice(js_seeds), rng)
            fns = js_p.parse_file(f"fuzz_{i}.js", s)
            eps = ext.extract(fns, framework="NODE_EXPRESS")
        else:
            s = _mutate_text(rng.choice(ts_seeds), rng)
            fns = ts_p.parse_file(f"fuzz_{i}.ts", s)
            eps = ext.extract(fns, framework="NODE_NESTJS")
        assert isinstance(fns, list) and isinstance(eps, list)


def test_7_2_eol_bom_whitespace_invariance():
    py_code = "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/ping')\ndef ping(x: int = 1):\n    return {'x': x}\n"
    ts_code = "@Controller('v1')\nexport class C {\n  @Get('hi')\n  hi(a: string): string { return a; }\n}\n"

    py_p, ts_p = PythonASTParser(), TypeScriptParser()
    for parser, fname, base in [(py_p, "a.py", py_code), (ts_p, "a.ts", ts_code)]:
        ref = [(f.qualified_name, f.parameters, f.decorators) for f in parser.parse_file(fname, base)]
        for variant in [base.replace("\n", "\r\n"), "\ufeff" + base, "\n\n" + base + "\n\n"]:
            got = [(f.qualified_name, f.parameters, f.decorators) for f in parser.parse_file(fname, variant)]
            assert got == ref, f"FINDING: EOL/BOM/blank-line invariance violated for {fname}: {got} != {ref}"


def test_7_3_fuzz_endpoint_extractor():
    rng = random.Random(99)
    ext = EndpointExtractor()
    from engine.analyzer.models.function import FunctionInfo
    for i in range(100):
        dec = rng.choice([
            "@app.get('/a/{id:path}')",
            "@unknown.get('/secret')",
            "@Get(['x', 'y'])",
            "@Controller(DYNAMIC_VAR)",
            f"@router.post('/{i}/:p\r\nX: 1')",
            "@@@broken(((",
        ])
        fn = FunctionInfo(
            name=f"fn_{i}", qualified_name=f"fn_{i}", file_path="app.ts" if i % 2 else "app.py",
            line_number=i + 1, parameters=[{"name": "*args", "kind": "var_positional", "type": "Any", "required": False, "default": None}],
            decorators=[dec],
        )
        res = ext.extract_endpoints([fn], framework="NODE_NESTJS" if i % 2 else "PYTHON_FASTAPI")
        assert isinstance(res, list)


def test_7_4_pkg_invariants(tmp_path):
    (tmp_path / "m.py").write_text("from fastapi import FastAPI\napp = FastAPI()\ndef a(): return b()\ndef b(): return 1\n@app.get('/x')\ndef x(): return a()\n", encoding="utf-8")
    sfs = FileScanner().scan(tmp_path)
    fns = PythonASTParser().parse(sfs[0])
    eps = EndpointExtractor().extract(fns, framework="PYTHON_FASTAPI", source_files=sfs)
    kg = ProjectKnowledgeGraph("inv").build(sfs, fns, eps)
    node_ids = [n["id"] for n in kg["nodes"]]
    assert len(node_ids) == len(set(node_ids)), "Duplicate node IDs"
    id_set = set(node_ids)
    for e in kg["edges"]:
        assert e["source"] in id_set and e["target"] in id_set, f"Dangling edge: {e}"
