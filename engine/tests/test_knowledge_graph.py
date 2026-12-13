import pytest
from engine.analyzer.models.source_file import SourceFile
from engine.analyzer.models.function import FunctionInfo
from engine.analyzer.models.endpoint import APIEndpoint, APIParameter
from engine.analyzer.knowledge_graph import ProjectKnowledgeGraph


def test_knowledge_graph_construction():
    pkg = ProjectKnowledgeGraph()

    source_files = [
        SourceFile(path="/app/main.py", relative_path="main.py", language="Python", size_bytes=1024, line_count=30)
    ]
    functions = [
        FunctionInfo(
            name="send_email",
            qualified_name="send_email",
            file_path="main.py",
            line_number=10,
            parameters=[{"name": "recipient", "type": "str", "required": True}],
            decorators=['@app.post("/send")'],
        )
    ]
    endpoints = [
        APIEndpoint(
            method="POST",
            path="/send",
            function_name="send_email",
            parameters=[APIParameter(name="recipient", type="str", location="body")],
            file_path="main.py",
            line_number=10,
        )
    ]

    graph_data = pkg.build_graph(
        project_name="Email SMTP",
        source_files=source_files,
        functions=functions,
        endpoints=endpoints,
    )

    assert "nodes" in graph_data
    assert "edges" in graph_data
    assert graph_data["stats"]["node_count"] >= 3
    assert graph_data["stats"]["edge_count"] >= 2

    node_types = [n["type"] for n in graph_data["nodes"]]
    assert "PROJECT" in node_types
    assert "MODULE" in node_types
    assert "FUNCTION" in node_types
    assert "ENDPOINT" in node_types


def test_knowledge_graph_links_absolute_parser_paths_to_relative_module_nodes(tmp_path):
    from engine.analyzer.file_scanner import FileScanner
    from engine.analyzer.parsers.python_ast import PythonASTParser
    from engine.analyzer.endpoint_extractor import EndpointExtractor

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "__init__.py").write_text("", encoding="utf-8")
    (app_dir / "helper.py").write_text("def helper_fn(x: int) -> int:\n    return x\n", encoding="utf-8")
    (app_dir / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "from app.helper import helper_fn\n"
        "app = FastAPI()\n"
        "@app.get('/ping')\n"
        "def ping():\n"
        "    return helper_fn(1)\n",
        encoding="utf-8",
    )

    scanned = FileScanner().scan(tmp_path)
    parser = PythonASTParser()
    functions = [fn for sf in scanned for fn in parser.parse(sf)]
    endpoints = EndpointExtractor().extract(functions, framework="PYTHON_FASTAPI", source_files=scanned)
    graph = ProjectKnowledgeGraph("sample").build_graph("sample", scanned, functions, endpoints)

    rels = {e["relationship"] for e in graph["edges"]}
    assert {"CONTAINS", "DEFINES", "CALLS", "DEPENDS_ON", "EXPOSES", "HANDLED_BY"}.issubset(rels)


def test_knowledge_graph_deterministic_edge_sets(tmp_path):
    from engine.analyzer.file_scanner import FileScanner
    from engine.analyzer.parsers.python_ast import PythonASTParser

    (tmp_path / "m.py").write_text("def a(): b()\ndef b(): pass\n", encoding="utf-8")
    scanned = FileScanner().scan(tmp_path)
    funcs = [fn for sf in scanned for fn in PythonASTParser().parse(sf)]

    g1 = ProjectKnowledgeGraph("d").build_graph("d", scanned, funcs, [])
    g2 = ProjectKnowledgeGraph("d").build_graph("d", scanned, funcs, [])

    e1 = {(e["source"], e["target"], e["relationship"]) for e in g1["edges"]}
    e2 = {(e["source"], e["target"], e["relationship"]) for e in g2["edges"]}
    assert e1 == e2
