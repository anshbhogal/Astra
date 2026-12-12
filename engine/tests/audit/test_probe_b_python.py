import textwrap
import time
from engine.analyzer.file_scanner import FileScanner, SourceFile
from engine.analyzer.parsers.python_ast import PythonASTParser

P = PythonASTParser()


def params(fn):
    return {p["name"]: p for p in fn.parameters}


def get(funcs, q):
    return next(f for f in funcs if f.qualified_name == q)


def test_B1_default_alignment_matrix():
    code = "def f(a=1, /, b=2): pass\ndef g(a, b=1, /, c=2): pass\ndef h(a, /, b, c=3): pass\n"
    fs = P.parse_file("m.py", code)
    f, g, h = get(fs, "f"), get(fs, "g"), get(fs, "h")
    assert [(p["name"], p["required"]) for p in f.parameters] == [("a", False), ("b", False)]
    assert [(p["name"], p["required"]) for p in g.parameters] == [("a", True), ("b", False), ("c", False)]
    assert [(p["name"], p["required"]) for p in h.parameters] == [("a", True), ("b", True), ("c", False)]
    assert [p["kind"] for p in g.parameters] == ["posonly", "posonly", "positional"]


def test_B2_receiver_rules():
    code = textwrap.dedent('''
    class Meta(type):
        def __new__(mcs, name, bases, ns): pass
    class C:
        def inst(self, x): pass
        def odd(_self, x): pass
        @classmethod
        def cm(cls, x): pass
        @staticmethod
        def sm(cls, y): pass
        async def am(self, z): pass
        def outer(self):
            def inner(self, q): pass
            return inner
    def free(self, a): pass
    ''')
    fs = P.parse_file("m.py", code)
    names = lambda q: [p["name"] for p in get(fs, q).parameters]
    assert names("Meta.__new__") == ["name", "bases", "ns"]
    assert names("C.inst") == ["x"]
    assert names("C.odd") == ["x"]
    assert names("C.cm") == ["x"]
    assert names("C.sm") == ["cls", "y"]
    assert names("C.am") == ["z"]
    assert names("free") == ["self", "a"]
    inner = [f for f in fs if f.name == "inner"]
    assert inner and [p["name"] for p in inner[0].parameters] == ["self", "q"]


def test_B3_decorators_async_nested_lambda():
    code = textwrap.dedent('''
    import functools
    @functools.lru_cache(maxsize=2)
    @other.dec("x", y=1)
    async def a(): pass
    sq = lambda x: x * x
    def outer():
        async def inner(): pass
    ''')
    fs = P.parse_file("m.py", code)
    a = get(fs, "a")
    print("RECORD B3 decorators:", a.decorators, "is_async:", getattr(a, "is_async", "n/a"))
    assert len(a.decorators) == 2
    assert not any(f.name in ("sq", "<lambda>") for f in fs)
    assert any(f.name == "inner" for f in fs)


def test_B4_hostile_inputs_never_raise(tmp_path):
    t0 = time.perf_counter()
    assert P.parse_file("n.py", "def f():\n    x = '\x00'\n") is not None
    assert P.parse_file("deep.py", "x = " + "(" * 5000 + "1" + ")" * 5000 + "\n") is not None
    assert P.parse_file("deep2.py", "x = " + "[" * 3000 + "]" * 3000 + "\n") is not None
    assert P.parse_file("empty.py", "") == []
    assert P.parse_file("bad.py", "def (:\n") == []
    assert time.perf_counter() - t0 < 10


def test_B5_encoding_and_offsets(tmp_path):
    p = tmp_path / "m.py"
    p.write_bytes(b"\xef\xbb\xbf# c\r\ndef a(x): pass\r\n\xff\xfe = 1\r\ndef b(): pass\r\n")
    sf = SourceFile(
        path=str(p),
        relative_path="m.py",
        language="Python",
        size_bytes=p.stat().st_size,
        line_count=4,
    )
    fs = P.parse(sf)
    print("RECORD B5:", [(f.name, getattr(f, "line_number", None)) for f in fs])


def test_B6_parse_returns_relative_or_absolute_path(tmp_path):
    sf = next(iter(FileScanner().scan(_mk_repo(tmp_path))))
    fs = P.parse(sf)
    print("RECORD B6: file_path =", fs[0].file_path, "| sf.path =", sf.path, "| rel =", sf.relative_path)


def _mk_repo(tmp_path):
    def _w2(p, t):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(t, encoding="utf-8")

    _w2(tmp_path / "app" / "m.py", "def f(): pass\n")
    return tmp_path
