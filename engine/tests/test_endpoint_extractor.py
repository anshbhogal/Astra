import logging
import pytest
from engine.analyzer.parsers.python_ast import PythonASTParser
from engine.analyzer.endpoint_extractor import EndpointExtractor

SAMPLE_ROUTER_CODE = """
from fastapi import APIRouter

router = APIRouter(prefix="/api/v1")

@router.get("/items/{item_id}")
async def get_item(item_id: int, q: str = None):
    return {"item_id": item_id}

@router.post("/items")
async def create_item(payload: dict):
    return payload
"""


def test_endpoint_extractor():
    parser = PythonASTParser()
    functions = parser.parse_file("router.py", SAMPLE_ROUTER_CODE)

    extractor = EndpointExtractor()
    endpoints = extractor.extract_endpoints(functions, framework="PYTHON_FASTAPI")

    assert len(endpoints) == 2

    get_ep = next(e for e in endpoints if e.method == "GET")
    assert get_ep.path == "/items/{item_id}"
    assert len(get_ep.parameters) == 2

    path_param = next(p for p in get_ep.parameters if p.name == "item_id")
    assert path_param.location == "path"

    query_param = next(p for p in get_ep.parameters if p.name == "q")
    assert query_param.location == "query"

    post_ep = next(e for e in endpoints if e.method == "POST")
    assert post_ep.path == "/items"
    body_param = post_ep.parameters[0]
    assert body_param.location == "body"


def test_endpoint_extractor_custom_and_imported_routers_rejects_cache(tmp_path):
    from engine.analyzer.file_scanner import FileScanner
    from engine.analyzer.parsers import ParserRegistry

    py_file = tmp_path / "orders.py"
    py_file.write_text(
        "from fastapi import APIRouter\n"
        "from main import app\n"
        "api_router: APIRouter = APIRouter()\n\n"
        "@api_router.get('/files/{file_path:path}')\n"
        "def get_file(file_path: str, *args, **kwargs):\n"
        "    return file_path\n\n"
        "@app.get('/imported')\n"
        "def imported_route():\n"
        "    return True\n\n"
        "@cache.get('orders')\n"
        "@session.get('session')\n"
        "@mock.patch('svc.db')\n"
        "def helper():\n"
        "    pass\n",
        encoding="utf-8",
    )

    scanned = FileScanner().scan(tmp_path)
    registry = ParserRegistry()
    funcs = [fn for sf in scanned if (p := registry.get_parser(sf.language)) for fn in p.parse(sf)]
    eps = EndpointExtractor().extract(funcs, framework="PYTHON_FASTAPI", source_files=scanned)

    paths = {(e.method, e.path, e.framework) for e in eps}
    assert ("GET", "/files/{file_path:path}", "PYTHON_FASTAPI") in paths
    assert ("GET", "/imported", "PYTHON_FASTAPI") in paths
    assert all(e.path not in ("orders", "session", "svc.db") for e in eps)

    py_ep = next(e for e in eps if e.path == "/files/{file_path:path}")
    assert [p.name for p in py_ep.parameters] == ["file_path"]
    assert py_ep.parameters[0].location == "path"


def test_endpoint_extractor_express_nestjs_and_case_sensitivity(tmp_path):
    from engine.analyzer.file_scanner import FileScanner
    from engine.analyzer.parsers import ParserRegistry

    (tmp_path / "users.js").write_text(
        "import { Router } from 'express';\n"
        "const usersRouter = Router();\n"
        "usersRouter.get('/users/:userId', (req, res) => {});\n",
        encoding="utf-8",
    )
    (tmp_path / "items.controller.ts").write_text(
        "@Controller('items')\n"
        "export class ItemsCtrl {\n"
        "    @Get('/:id')\n"
        "    findOne(@Param('id') id: string): void {}\n\n"
        "    @Get()\n"
        "    findAll(): void {}\n\n"
        "    @get('/lowercase')\n"
        "    ignoredLower(): void {}\n"
        "}\n\n"
        "@Controller({ path: 'v2', version: '1' })\n"
        "export class ObjCtrl {\n"
        "    @Get('/:objId')\n"
        "    skipObj(@Param('objId') objId: string): void {}\n"
        "}\n",
        encoding="utf-8",
    )

    scanned = FileScanner().scan(tmp_path)
    registry = ParserRegistry()
    funcs = [fn for sf in scanned if (p := registry.get_parser(sf.language)) for fn in p.parse(sf)]
    eps = EndpointExtractor().extract(funcs, framework="PYTHON_FASTAPI", source_files=scanned)

    paths = {(e.method, e.path, e.framework) for e in eps}
    assert ("GET", "/users/:userId", "NODE_EXPRESS") in paths
    assert ("GET", "/items/:id", "NODE_NESTJS") in paths
    assert ("GET", "/items", "NODE_NESTJS") in paths
    assert all("/lowercase" not in e.path for e in eps)
    assert all("/:objId" not in e.path for e in eps)

    express_ep = next(e for e in eps if e.path == "/users/:userId")
    assert any(p.name == "userId" and p.location == "path" for p in express_ep.parameters)

    nest_ep = next(e for e in eps if e.path == "/items/:id")
    assert any(p.name == "id" and p.location == "path" for p in nest_ep.parameters)


def test_endpoint_extractor_flask_blueprint_multi_methods(tmp_path):
    from engine.analyzer.file_scanner import FileScanner
    from engine.analyzer.parsers import ParserRegistry

    (tmp_path / "auth.py").write_text(
        "from flask import Blueprint\n"
        "auth_bp = Blueprint('auth', __name__)\n"
        "@auth_bp.route('/session', methods=['GET', 'POST'])\n"
        "def manage_session():\n"
        "    return 'ok'\n",
        encoding="utf-8",
    )

    scanned = FileScanner().scan(tmp_path)
    registry = ParserRegistry()
    funcs = [fn for sf in scanned if (p := registry.get_parser(sf.language)) for fn in p.parse(sf)]
    eps = EndpointExtractor().extract(funcs, framework="PYTHON_FLASK", source_files=scanned)

    methods = {(e.method, e.path, e.framework) for e in eps}
    assert methods == {
        ("GET", "/session", "PYTHON_FLASK"),
        ("POST", "/session", "PYTHON_FLASK"),
    }


def test_endpoint_extractor_logs_warning_on_unparseable_controller(tmp_path, caplog):
    from engine.analyzer.file_scanner import FileScanner
    from engine.analyzer.parsers import ParserRegistry

    (tmp_path / "obj.controller.ts").write_text(
        "@Controller({ path: 'v2' })\n"
        "export class ObjController {\n"
        "    @Get('/:id')\n"
        "    getOne(@Param('id') id: string): void {}\n"
        "}\n",
        encoding="utf-8",
    )

    scanned = FileScanner().scan(tmp_path)
    registry = ParserRegistry()
    funcs = [fn for sf in scanned if (p := registry.get_parser(sf.language)) for fn in p.parse(sf)]
    extractor = EndpointExtractor()

    caplog.set_level(logging.WARNING)
    eps = extractor.extract(funcs, framework="NODE_NESTJS", source_files=scanned)

    assert eps == []
    assert extractor.skipped_unparseable_controllers >= 1
    assert any(r.levelno == logging.WARNING for r in caplog.records)
