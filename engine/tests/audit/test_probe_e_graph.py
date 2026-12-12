import logging
import time
from collections import Counter
from engine.analyzer.file_scanner import FileScanner, SourceFile
from engine.analyzer.parsers.python_ast import PythonASTParser
from engine.analyzer.endpoint_extractor import EndpointExtractor
from engine.analyzer.knowledge_graph import ProjectKnowledgeGraph
from engine.analyzer.models.function import FunctionInfo


def test_E1_full_graph_relationships(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "helper.py").write_text("def helper_fn(x: int) -> int:\n    return x\n", encoding="utf-8")
    (tmp_path / "app" / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "from app.helper import helper_fn\n"
        "app = FastAPI()\n"
        "@app.get('/ping')\n"
        "def ping():\n"
        "    return helper_fn(1)\n",
        encoding="utf-8",
    )

    scanned = FileScanner().scan(tmp_path)
    funcs = [fn for sf in scanned for fn in PythonASTParser().parse(sf)]
    eps = EndpointExtractor().extract(funcs, framework="PYTHON_FASTAPI", source_files=scanned)
    graph = ProjectKnowledgeGraph("sample").build_graph("sample", scanned, funcs, eps)

    node_counts = Counter(n["type"] for n in graph["nodes"])
    edge_counts = Counter(e["relationship"] for e in graph["edges"])
    print("RECORD E1 nodes:", dict(node_counts), "edges:", dict(edge_counts))
    assert {"CONTAINS", "DEFINES", "CALLS", "DEPENDS_ON", "EXPOSES", "HANDLED_BY"}.issubset(edge_counts.keys())


def test_E2_same_basename_modules_not_cross_wired(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "utils.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "b" / "utils.py").write_text("def f():\n    return 2\n", encoding="utf-8")

    scanned = FileScanner().scan(tmp_path)
    funcs = [fn for sf in scanned for fn in PythonASTParser().parse(sf)]
    graph = ProjectKnowledgeGraph("dup").build_graph("dup", scanned, funcs, [])

    defines = [(e["source"], e["target"]) for e in graph["edges"] if e["relationship"] == "DEFINES"]
    depends = [e for e in graph["edges"] if e["relationship"] == "DEPENDS_ON"]
    print("RECORD E2 defines:", defines, "depends:", depends)
    assert len(defines) == 2
    assert any(s == "module:a/utils.py" and "a" in t for s, t in defines)
    assert any(s == "module:b/utils.py" and "b" in t for s, t in defines)
    assert depends == []


def test_E3_mixed_slashes_synthetic_RECORD():
    sfs = [SourceFile(path="C:/repo/app/main.py", relative_path="app/main.py", language="Python", size_bytes=10, line_count=2)]
    fns = [FunctionInfo(name="ping", qualified_name="ping", file_path=r"C:\repo\app\main.py", line_number=1, parameters=[])]
    graph = ProjectKnowledgeGraph("slash").build_graph("slash", sfs, fns, [])
    edge_counts = Counter(e["relationship"] for e in graph["edges"])
    print("RECORD E3 edges:", dict(edge_counts))


def test_E4_orphan_function_file_path_RECORD(caplog):
    caplog.set_level(logging.DEBUG)
    sfs = [SourceFile(path="/repo/a.py", relative_path="a.py", language="Python", size_bytes=10, line_count=2)]
    fns = [FunctionInfo(name="ghost", qualified_name="ghost", file_path="/repo/missing.py", line_number=1, parameters=[])]
    graph = ProjectKnowledgeGraph("orphan").build_graph("orphan", sfs, fns, [])
    edge_counts = Counter(e["relationship"] for e in graph["edges"])
    print("RECORD E4 edges:", dict(edge_counts), "logs:", [r.getMessage() for r in caplog.records])


def test_E5_deterministic_edge_sets(tmp_path):
    (tmp_path / "m.py").write_text("def a(): b()\ndef b(): pass\n", encoding="utf-8")
    scanned = FileScanner().scan(tmp_path)
    funcs = [fn for sf in scanned for fn in PythonASTParser().parse(sf)]
    g1 = ProjectKnowledgeGraph("d").build_graph("d", scanned, funcs, [])
    g2 = ProjectKnowledgeGraph("d").build_graph("d", scanned, funcs, [])
    e1 = {(e["source"], e["target"], e["relationship"]) for e in g1["edges"]}
    e2 = {(e["source"], e["target"], e["relationship"]) for e in g2["edges"]}
    assert e1 == e2


def test_E6_scale_1000_files_5000_functions():
    sfs = [
        SourceFile(path=f"/repo/pkg_{i // 50}/mod_{i}.py", relative_path=f"pkg_{i // 50}/mod_{i}.py", language="Python", size_bytes=500, line_count=50)
        for i in range(1000)
    ]
    fns = [
        FunctionInfo(
            name=f"fn_{i}_{j}",
            qualified_name=f"fn_{i}_{j}",
            file_path=f"/repo/pkg_{i // 50}/mod_{i}.py",
            line_number=j * 5 + 1,
            parameters=[],
            called_functions=[f"fn_{(i + 1) % 1000}_0"],
        )
        for i in range(1000)
        for j in range(5)
    ]
    t0 = time.perf_counter()
    graph = ProjectKnowledgeGraph("scale").build_graph("scale", sfs, fns, [])
    dt = time.perf_counter() - t0
    print(f"RECORD E6 scale build: {dt:.3f}s nodes={len(graph['nodes'])} edges={len(graph['edges'])}")
    assert dt < 5.0


def test_E7_method_name_collision_RECORD():
    sfs = [SourceFile(path="/repo/m.py", relative_path="m.py", language="Python", size_bytes=100, line_count=10)]
    fns = [
        FunctionInfo(name="run", qualified_name="Alpha.run", file_path="/repo/m.py", line_number=2, parameters=[]),
        FunctionInfo(name="run", qualified_name="Beta.run", file_path="/repo/m.py", line_number=6, parameters=[]),
        FunctionInfo(name="caller", qualified_name="Beta.caller", file_path="/repo/m.py", line_number=9, parameters=[], called_functions=["run"]),
    ]
    graph = ProjectKnowledgeGraph("coll").build_graph("coll", sfs, fns, [])
    calls = [(e["source"], e["target"]) for e in graph["edges"] if e["relationship"] == "CALLS"]
    print("RECORD E7 calls:", calls)
