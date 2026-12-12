import logging
import textwrap
import time
from engine.analyzer.parsers.javascript import JavaScriptParser
from engine.analyzer.parsers.typescript import TypeScriptParser

TS, JS = TypeScriptParser(), JavaScriptParser()
names = lambda fs: [f.qualified_name for f in fs]


def test_C1_scope_exit_and_allman():
    code = "class A\n{\n  m1() {}\n}\nfunction free() {}\nclass B {\n  m2() {}\n}\nexport const arrow = (x: number) => x;\n"
    n = names(TS.parse_file("a.ts", code))
    print("RECORD C1:", n)
    assert "A.m1" in n and "B.m2" in n and "free" in n and "arrow" in n


def test_C2_control_flow_never_methods():
    code = textwrap.dedent('''
    class S {
      run(x: number) {
        if (x) { }
        for (const a of []) { }
        while (x) { }
        switch (x) { }
        try { } catch (e) { }
        return x;
      }
    }
    ''')
    n = [f.name for f in TS.parse_file("s.ts", code)]
    assert n == ["run"], n


def test_C3_comments_and_jsdoc():
    code = textwrap.dedent('''
    /** @param {string} id {@link Foo */
    function documented(id) {}
    // function dead() {}
    /* function dead2() {} */
    function live() { // }
      return 1;
    }
    function after() {}
    ''')
    n = [f.name for f in JS.parse_file("a.js", code)]
    print("RECORD C3:", n)
    assert "dead" not in n and "dead2" not in n and {"documented", "live", "after"} <= set(n)


def test_C4_template_literal_with_braces_RECORD():
    code = "const s = `a ${ {x:1}.x } {`;\nfunction afterTpl() {}\nfunction second() {}\n"
    print("RECORD C4 (known limitation):", names(JS.parse_file("t.js", code)))


def test_C5_regex_literal_then_col0_close():
    code = "function a() {\n  const re = /{/g;\n}\nfunction recovered() {}\n"
    assert "recovered" in names(JS.parse_file("r.js", code))


def test_C6_iife_umd_RECORD():
    code = "(function (root) {\n'use strict';\nfunction inner() {}\n})(this);\nfunction top() {}\n"
    print("RECORD C6 (resync limitation):", names(JS.parse_file("u.js", code)))


def test_C7_hostile_performance():
    cases = {
        "longline": "function a() {}\n" + ("x" * 100_000) + "\nfunction b() {}\n",
        "parens":   "function " + "a(" * 5000 + "\nfunction ok() {}\n",
        "braces":   "{" * 20000 + "\nfunction ok() {}\n",
        "quotes":   "'" * 50000 + "\nfunction ok() {}\n",
        "decor":    "@Get(" * 3000 + "\nfunction ok() {}\n",
        "arrow":    "const f = " + "(a) => " * 3000 + "1;\nfunction ok() {}\n",
    }
    for label, src in cases.items():
        for parser, fname in ((JS, "h.js"), (TS, "h.ts")):
            t0 = time.perf_counter()
            r = parser.parse_file(fname, src)
            dt = time.perf_counter() - t0
            print(f"RECORD C7 {label} {fname}: {dt:.3f}s -> {names(r)[:5]}")
            assert dt < 2.0, f"FINDING: {label} took {dt:.2f}s (ReDoS?)"


def test_C8_calls_that_leave_parens_open_do_not_swallow():
    code = textwrap.dedent('''
    export const handler = withAuth(async (req) => {
      return 1;
    });
    describe('suite', () => {
      it('x', () => {});
    });
    app.listen(3000, () => {
      console.log('up');
    });
    function afterAll() {}
    ''')
    assert "afterAll" in names(JS.parse_file("e.js", code))


def test_C9_multiline_and_overflow_signature():
    ok = "export async function save(\n  id: string,\n  data: Payload,\n  opts?: { a: number }\n): Promise<void> {\n}\n"
    f = next(f for f in TS.parse_file("m.ts", ok) if f.name == "save")
    assert [p["name"] for p in f.parameters] == ["id", "data", "opts"]
    overflow = "function broken(\n" + "  a,\n" * 30 + "function recovered() {}\n"
    assert "recovered" in names(TS.parse_file("o.ts", overflow))


def test_C10_parens_in_strings_and_comments_during_balance():
    code = "function f(a = '(', b = \")\", // )\n  c) {}\nfunction next() {}\n"
    n = names(JS.parse_file("p.js", code))
    print("RECORD C10:", n)
    assert "f" in n and "next" in n


def test_C11_ts_constructs_RECORD():
    code = textwrap.dedent('''
    interface I { m(): void }
    abstract class Base { abstract go(): void; helper(): number { return 1 } }
    export default class Dflt { handler = async (x: number) => x; static s() {} private p() {} }
    function over(a: string): void;
    function over(a: number): void;
    function over(a: any): void {}
    function gen<T extends { a: 1 }>(x: T): T { return x }
    const obj = { method() {}, arrow: () => {} };
    namespace NS { export function inNs() {} }
    ''')
    print("RECORD C11:", names(TS.parse_file("c.ts", code)))


def test_C12_nest_parameter_decorators():
    code = textwrap.dedent('''
    @Controller('users')
    export class U {
      @Post()
      create(@Body(new ValidationPipe({ whitelist: true })) dto: CreateDto, @Query('a') a?: string): void {}
    }
    ''')
    f = next(f for f in TS.parse_file("u.ts", code) if f.name == "create")
    print("RECORD C12 params:", f.parameters, "decorators:", f.decorators)
    assert [p["name"] for p in f.parameters] == ["dto", "a"]
    assert "@Controller('users')" in f.decorators and "@Post()" in f.decorators


def test_C13_express_custom_router_names():
    code = "const usersRouter = Router();\nusersRouter.get('/u/:id', (req, res) => {});\nadminApi.post('/x', h);\n"
    print("RECORD C13:", [(f.name, f.decorators) for f in JS.parse_file("r.js", code)])


def test_C14_file_size_cap(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    big = "function f() {}\n" * 100_000
    r = JS.parse_file("big.js", big)
    print("RECORD C14: parsed", len(r), "| logs:", [x.getMessage() for x in caplog.records])
