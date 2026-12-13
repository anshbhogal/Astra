import time
import pytest
from engine.analyzer.parsers.python_ast import PythonASTParser

SAMPLE_FASTAPI_CODE = """
from fastapi import FastAPI, Depends

app = FastAPI()

@app.get("/health")
def health_check():
    \"\"\"Basic health probe.\"\"\"
    return {"status": "healthy"}

@app.post("/users/{user_id}")
async def create_user_item(user_id: int, item_name: str, active: bool = True):
    \"\"\"Create user item endpoint.\"\"\"
    validate_item(item_name)
    return {"user_id": user_id, "item_name": item_name}

def validate_item(name: str):
    pass
"""


def test_python_ast_parser_extraction():
    parser = PythonASTParser()
    functions = parser.parse_file("main.py", SAMPLE_FASTAPI_CODE)

    assert len(functions) == 3

    # Check health_check function
    health_func = next(f for f in functions if f.name == "health_check")
    assert "/health" in health_func.decorators[0] and "app.get" in health_func.decorators[0]
    assert health_func.docstring == "Basic health probe."

    # Check create_user_item async function
    user_func = next(f for f in functions if f.name == "create_user_item")
    assert user_func.is_async is True
    assert len(user_func.parameters) == 3
    assert user_func.parameters[0]["name"] == "user_id"
    assert user_func.parameters[0]["type"] == "int"
    assert user_func.parameters[2]["name"] == "active"
    assert user_func.parameters[2]["default"] == "True"
    assert "validate_item" in user_func.called_functions


def test_python_ast_parser_posonly_kwonly_varargs_nested_and_receivers():
    code = (
        "\ufeff"
        "def standalone(self: str, a: int = 1, /, b: str = 'x', *args: str, flag: bool, limit: int = 10, **kwargs: int) -> None:\n"
        "    pass\n\n"
        "class Svc:\n"
        "    def __new__(cls, token: str):\n"
        "        pass\n"
        "    async def inst(self, x: int = 2):\n"
        "        async def inner_async(self, y: int):\n"
        "            return y\n"
        "        return await inner_async('s', x)\n"
        "    def custom_recv(_self, z: int):\n"
        "        def nested(mcs, w: int):\n"
        "            return w\n"
        "        return nested(1, z)\n"
        "    @staticmethod\n"
        "    def stat(cls: type, y: int):\n"
        "        pass\n"
    )
    funcs = PythonASTParser().parse_file("bom_mod.py", code)

    st = next(f for f in funcs if f.name == "standalone")
    by_name = {p["name"]: p for p in st.parameters}
    assert "self" in by_name
    assert by_name["a"] == {"name": "a", "type": "int", "required": False, "default": "1", "kind": "posonly"}
    assert by_name["b"] == {"name": "b", "type": "str", "required": False, "default": "'x'", "kind": "positional"}
    assert by_name["*args"]["kind"] == "var_positional" and by_name["*args"]["required"] is False
    assert by_name["flag"]["kind"] == "kwonly" and by_name["flag"]["required"] is True
    assert by_name["limit"]["kind"] == "kwonly" and by_name["limit"]["default"] == "10"
    assert by_name["**kwargs"]["kind"] == "var_keyword" and by_name["**kwargs"]["required"] is False

    new_fn = next(f for f in funcs if f.qualified_name == "Svc.__new__")
    assert [p["name"] for p in new_fn.parameters] == ["token"]

    inst = next(f for f in funcs if f.qualified_name == "Svc.inst")
    assert [p["name"] for p in inst.parameters] == ["x"]

    inner_async = next(f for f in funcs if f.name == "inner_async")
    assert [p["name"] for p in inner_async.parameters] == ["self", "y"]

    custom_recv = next(f for f in funcs if f.qualified_name == "Svc.custom_recv")
    assert [p["name"] for p in custom_recv.parameters] == ["z"]

    nested = next(f for f in funcs if f.name == "nested")
    assert [p["name"] for p in nested.parameters] == ["mcs", "w"]

    stat = next(f for f in funcs if f.qualified_name == "Svc.stat")
    assert [p["name"] for p in stat.parameters] == ["cls", "y"]


def test_python_ast_parser_reads_utf8_bom_and_handles_null_bytes(tmp_path):
    from engine.analyzer.models.source_file import SourceFile

    bom_file = tmp_path / "bom_disk.py"
    bom_file.write_bytes(b"\xef\xbb\xbfdef hello(x: int) -> int:\n    return x\n")
    sf_bom = SourceFile(
        path=str(bom_file),
        relative_path="bom_disk.py",
        language="Python",
        size_bytes=bom_file.stat().st_size,
        line_count=2,
    )
    funcs = PythonASTParser().parse(sf_bom)
    assert len(funcs) == 1 and funcs[0].name == "hello"

    null_file = tmp_path / "null_bytes.py"
    null_file.write_bytes(b"def bad():\n\x00    return 1\n")
    sf_null = SourceFile(
        path=str(null_file),
        relative_path="null_bytes.py",
        language="Python",
        size_bytes=null_file.stat().st_size,
        line_count=2,
    )
    assert PythonASTParser().parse(sf_null) == []


def test_python_ast_parser_hostile_inputs_never_raise():
    parser = PythonASTParser()
    t0 = time.perf_counter()
    assert parser.parse_file("n.py", "def f():\n    x = '\x00'\n") is not None
    assert parser.parse_file("deep.py", "x = " + "(" * 5000 + "1" + ")" * 5000 + "\n") is not None
    assert parser.parse_file("deep2.py", "x = " + "[" * 3000 + "]" * 3000 + "\n") is not None
    assert parser.parse_file("empty.py", "") == []
    assert parser.parse_file("bad.py", "def (:\n") == []
    assert time.perf_counter() - t0 < 10.0

