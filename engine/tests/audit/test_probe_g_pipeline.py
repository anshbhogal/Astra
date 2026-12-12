import time
from collections import Counter
import pytest
from engine.analyzer.file_scanner import FileScanner
from engine.analyzer.parsers import ParserRegistry
from engine.analyzer.endpoint_extractor import EndpointExtractor
from engine.analyzer.knowledge_graph import ProjectKnowledgeGraph


def test_G1_end_to_end_mixed_repo_pipeline(tmp_path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside_g")
    (outside / "leak.py").write_text("def leak(): pass\n", encoding="utf-8")

    (tmp_path / "py_app.py").write_text(
        "from fastapi import APIRouter\n"
        "from main import app\n"
        "orders_router = APIRouter()\n"
        "@orders_router.get('/orders/{oid}')\n"
        "def get_order(oid: int): return oid\n"
        "@app.post('/root')\n"
        "def post_root(): return True\n",
        encoding="utf-8",
    )
    (tmp_path / "express_app.js").write_text(
        "const { Router } = require('express');\n"
        "const usersRouter = Router();\n"
        "usersRouter.get('/users/:userId', (req, res) => {});\n",
        encoding="utf-8",
    )
    (tmp_path / "nest.controller.ts").write_text(
        "@Controller('nest')\n"
        "export class NestCtrl {\n"
        "    @Get('/:id')\n"
        "    getOne(@Param('id') id: string): void {}\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "flask_app.py").write_text(
        "from flask import Blueprint\n"
        "bp = Blueprint('bp', __name__)\n"
        "@bp.route('/bp', methods=['GET', 'POST'])\n"
        "def bp_fn(): return 'ok'\n",
        encoding="utf-8",
    )
    (tmp_path / "Main.java").write_text("public class Main {}", encoding="utf-8")
    (tmp_path / "App.vue").write_text("<template><div/></template>", encoding="utf-8")
    (tmp_path / "null_file.py").write_bytes(b"def bad():\n\x00    return 1\n")
    (tmp_path / "huge_file.py").write_text("x = 1\n" * 400_000, encoding="utf-8")
    (tmp_path / "bundle.min.js").write_text("function m(){}", encoding="utf-8")
    (tmp_path / "bom_file.py").write_bytes(b"\xef\xbb\xbfdef bom_fn():\n    return 1\n")

    try:
        (tmp_path / "out_link.py").symlink_to(outside / "leak.py")
    except OSError:
        pass

    t0 = time.perf_counter()
    scanned = FileScanner().scan(tmp_path)
    registry = ParserRegistry()
    parsed_files_count = 0
    all_funcs = []
    for sf in scanned:
        parser = registry.get_parser(sf.language)
        if parser:
            parsed = parser.parse(sf)
            if parsed:
                parsed_files_count += 1
                all_funcs.extend(parsed)
    endpoints = EndpointExtractor().extract(all_funcs, framework="PYTHON_FASTAPI", source_files=scanned)
    graph = ProjectKnowledgeGraph("fixture").build_graph("fixture", scanned, all_funcs, endpoints)
    dt = time.perf_counter() - t0

    lang_counts = Counter(sf.language for sf in scanned)
    edge_counts = Counter(e["relationship"] for e in graph["edges"])
    ep_list = [(e.method, e.path, e.framework) for e in endpoints]

    print("RECORD G1 scanned_files_count:", len(scanned))
    print("RECORD G1 per_language:", dict(lang_counts))
    print("RECORD G1 parsed_files_count:", parsed_files_count)
    print("RECORD G1 endpoints:", ep_list)
    print("RECORD G1 graph_edges:", dict(edge_counts))
    print(f"RECORD G1 wall_time_s: {dt:.4f}")
