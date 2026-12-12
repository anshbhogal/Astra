import logging
import textwrap
from engine.analyzer.file_scanner import FileScanner
from engine.analyzer.parsers import ParserRegistry
from engine.analyzer.endpoint_extractor import EndpointExtractor


def _run_pipeline(tmp_path, files_dict, framework="PYTHON_FASTAPI"):
    for rel, content in files_dict.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(content), encoding="utf-8")

    scanned = FileScanner().scan(tmp_path)
    registry = ParserRegistry()
    funcs = [fn for sf in scanned if (p := registry.get_parser(sf.language)) for fn in p.parse(sf)]
    extractor = EndpointExtractor()
    eps = extractor.extract(funcs, framework=framework, source_files=scanned)
    summary = [(e.method, e.path, e.framework, [(p.name, p.location) for p in e.parameters]) for e in eps]
    return eps, summary, extractor


def test_D1_fastapi_annotated_router_and_converter(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "orders.py": """
        from fastapi import APIRouter
        api_router: APIRouter = APIRouter()

        @api_router.get('/files/{file_path:path}')
        def f(file_path: str):
            return file_path
        """
    })
    print("RECORD D1:", summary)
    assert len(eps) == 1
    assert [(p.name, p.location) for p in eps[0].parameters] == [("file_path", "path")]


def test_D2_imported_app_trusted(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "routes.py": """
        from main import app

        @app.get('/imported')
        def imp():
            return True
        """
    })
    print("RECORD D2:", summary)
    assert len(eps) == 1 and eps[0].path == "/imported"


def test_D3_non_route_decorators_rejected(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "helpers.py": """
        @cache.get('k')
        @session.get('s')
        @mock.patch('a.b')
        def h():
            pass
        """
    })
    print("RECORD D3:", summary)
    assert eps == []


def test_D4_flask_blueprint_multimethod(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "bp.py": """
        from flask import Blueprint
        bp = Blueprint('auth', __name__)

        @bp.route('/s', methods=['GET', 'POST'])
        def sess():
            return 'ok'
        """
    }, framework="PYTHON_FLASK")
    print("RECORD D4:", summary)
    assert {(e.method, e.path, e.framework) for e in eps} == {
        ("GET", "/s", "PYTHON_FLASK"),
        ("POST", "/s", "PYTHON_FLASK"),
    }


def test_D5_flask2_shorthand_get(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "bp.py": """
        from flask import Blueprint
        bp = Blueprint('x', __name__)

        @bp.get('/x')
        def get_x():
            return 'ok'
        """
    }, framework="PYTHON_FLASK")
    print("RECORD D5:", summary)
    assert len(eps) == 1 and eps[0].method == "GET" and eps[0].path == "/x" and eps[0].framework == "PYTHON_FLASK"


def test_D6_flask_route_no_methods_defaults_to_get(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "app.py": """
        from flask import Flask
        app = Flask(__name__)

        @app.route('/r')
        def r():
            return 'ok'
        """
    }, framework="PYTHON_FLASK")
    print("RECORD D6:", summary)
    assert [(e.method, e.path) for e in eps] == [("GET", "/r")]


def test_D7_flask_converter_path_param(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "app.py": """
        from flask import Flask
        app = Flask(__name__)

        @app.route('/p/<int:pid>')
        def get_p(pid: int):
            return str(pid)
        """
    }, framework="PYTHON_FLASK")
    print("RECORD D7:", summary)
    assert any(p.name == "pid" and p.location == "path" for p in eps[0].parameters)


def test_D8_fastapi_undeclared_path_param_RECORD(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "app.py": """
        from fastapi import FastAPI
        app = FastAPI()

        @app.get('/items/{item_id}')
        def f():
            return {}
        """
    })
    print("RECORD D8:", summary)


def test_D9_fastapi_declared_path_param_no_duplicate(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "app.py": """
        from fastapi import FastAPI
        app = FastAPI()

        @app.get('/items/{item_id}')
        def f(item_id: int):
            return {"id": item_id}
        """
    })
    print("RECORD D9:", summary)
    item_params = [p for p in eps[0].parameters if p.name == "item_id"]
    assert len(item_params) == 1 and item_params[0].location == "path"


def test_D10_variadics_excluded_from_endpoint_parameters(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "app.py": """
        from fastapi import FastAPI
        app = FastAPI()

        @app.get('/items')
        def f(a: str, *args, **kwargs):
            return a
        """
    })
    print("RECORD D10:", summary)
    assert [p.name for p in eps[0].parameters] == ["a"]


def test_D11_express_custom_router_path_param(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "users.js": """
        const express = require('express');
        const r = express.Router();
        r.get('/users/:userId', (req, res) => {});
        """
    }, framework="NODE_EXPRESS")
    print("RECORD D11:", summary)
    assert len(eps) == 1
    assert eps[0].method == "GET" and eps[0].path == "/users/:userId" and eps[0].framework == "NODE_EXPRESS"
    assert any(p.name == "userId" and p.location == "path" for p in eps[0].parameters)


def test_D12_express_app_use_mount_RECORD(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "app.js": """
        const express = require('express');
        const app = express();
        const r = express.Router();
        r.get('/items', (req, res) => {});
        app.use('/api', r);
        """
    }, framework="NODE_EXPRESS")
    print("RECORD D12:", summary)


def test_D13_nestjs_controller_routes(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "items.controller.ts": """
        @Controller('items')
        export class ItemsController {
            @Get('/:id')
            getOne(@Param('id') id: string): void {}

            @Get()
            getAll(): void {}

            @Post('create')
            create(@Body() dto: CreateDto): void {}
        }
        """
    }, framework="NODE_NESTJS")
    print("RECORD D13:", summary)
    assert {(e.method, e.path, e.framework) for e in eps} == {
        ("GET", "/items/:id", "NODE_NESTJS"),
        ("GET", "/items", "NODE_NESTJS"),
        ("POST", "/items/create", "NODE_NESTJS"),
    }


def test_D14_nestjs_empty_controller(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "health.controller.ts": """
        @Controller()
        export class HealthController {
            @Get('ping')
            ping(): void {}
        }
        """
    }, framework="NODE_NESTJS")
    print("RECORD D14:", summary)
    assert [(e.method, e.path) for e in eps] == [("GET", "/ping")]


def test_D15_nestjs_wrong_case_ignored(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "bad.controller.ts": """
        @Controller('x')
        export class BadController {
            @get('/x')
            low(): void {}

            @GET('/y')
            high(): void {}
        }
        """
    }, framework="NODE_NESTJS")
    print("RECORD D15:", summary)
    assert eps == []


def test_D16_nestjs_object_controller_skipped_with_warning(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    eps, summary, extractor = _run_pipeline(tmp_path, {
        "obj.controller.ts": """
        @Controller({ path: 'v2' })
        export class ObjController {
            @Get('/:id')
            getOne(@Param('id') id: string): void {}
        }
        """
    }, framework="NODE_NESTJS")
    print("RECORD D16:", summary, "skipped:", extractor.skipped_unparseable_controllers)
    assert eps == []
    assert extractor.skipped_unparseable_controllers >= 1
    assert caplog.records


def test_D17_nestjs_const_controller_skipped_with_warning(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    eps, summary, extractor = _run_pipeline(tmp_path, {
        "const.controller.ts": """
        @Controller(PREFIX)
        export class ConstController {
            @Get('/a')
            getA(): void {}
        }
        """
    }, framework="NODE_NESTJS")
    print("RECORD D17:", summary, "skipped:", extractor.skipped_unparseable_controllers)
    assert eps == []
    assert extractor.skipped_unparseable_controllers >= 1
    assert caplog.records


def test_D18_nestjs_array_paths_RECORD(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "arr.controller.ts": """
        @Controller('arr')
        export class ArrController {
            @Get(['a', 'b'])
            getBoth(): void {}
        }
        """
    }, framework="NODE_NESTJS")
    print("RECORD D18:", summary)


def test_D19_factory_router_still_trusted(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "fac.py": """
        router = make_router()

        @router.get('/x')
        def x():
            return 1
        """
    })
    print("RECORD D19:", summary)
    assert [(e.method, e.path) for e in eps] == [("GET", "/x")]


def test_D20_duplicate_routes_across_files_RECORD(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "a.py": """
        from fastapi import FastAPI
        app = FastAPI()
        @app.get('/dup')
        def a(): pass
        """,
        "b.py": """
        from fastapi import FastAPI
        app = FastAPI()
        @app.get('/dup')
        def b(): pass
        """,
    })
    print("RECORD D20:", summary)


def test_D21_apirouter_prefix_documented_out_of_scope(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "r.py": """
        from fastapi import APIRouter
        router = APIRouter(prefix="/api/v1")

        @router.get('/items/{item_id}')
        def item(item_id: int):
            return item_id
        """
    })
    print("RECORD D21:", summary)
    assert len(eps) == 1 and eps[0].path == "/items/{item_id}"


def test_D22_django_urls_RECORD(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "urls.py": """
        from django.urls import path
        from . import views
        urlpatterns = [
            path('x/<int:id>/', views.detail),
        ]
        """
    }, framework="PYTHON_DJANGO")
    print("RECORD D22:", summary)


def test_D23_docstring_fake_decorator_RECORD(tmp_path):
    eps, summary, _ = _run_pipeline(tmp_path, {
        "doc.py": '''
        def not_a_route():
            """Example:
            @app.get('/fake')
            """
            return 1
        '''
    })
    print("RECORD D23:", summary)
