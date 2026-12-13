"""Tests for Phase 2 Task P2-2: Polyglot AST Parsers (JavaScript & TypeScript)."""

import textwrap
import time
import pytest
from dataclasses import dataclass
from engine.analyzer.parsers.javascript import JavaScriptParser
from engine.analyzer.parsers.typescript import TypeScriptParser
from engine.analyzer.parsers import ParserRegistry


@dataclass
class DummySourceFile:
    path: str


SAMPLE_JS_CODE = """
// Express application sample
const express = require('express');
const router = express.Router();

function calculateTotal(items, discount = 0) {
    /** Calculates total sum with optional discount. */
    return items.reduce((acc, it) => acc + it.price, 0) - discount;
}

const findAccount = async (accountId) => {
    return await db.accounts.findOne({ id: accountId });
};

router.get('/health', (req, res) => {
    res.json({ status: 'ok' });
});

router.post('/login', async (req, res) => {
    const { email, password } = req.body;
    res.status(200).json({ token: 'abc' });
});
"""

SAMPLE_TS_CODE = """
import { Controller, Get, Post, Body, Param } from '@nestjs/common';

export async function processPayment(amount: number, currency: string = 'USD'): Promise<boolean> {
    /** Process transaction via payment gateway. */
    return true;
}

const formatAddress = (street: string, zipCode?: number): string => {
    return `${street}, ${zipCode || ''}`;
};

@Controller('users')
export class UsersController {
    @Get('/:id')
    async getUserById(@Param('id') id: string): Promise<UserDto> {
        return await this.userService.find(id);
    }

    @Post('/create')
    createUser(@Body() dto: CreateUserDto): void {
        this.userService.create(dto);
    }
}
"""


def test_javascript_parser_extracts_functions_and_routes():
    parser = JavaScriptParser()
    functions = parser.parse_file("server.js", SAMPLE_JS_CODE)

    assert len(functions) >= 4, f"Expected at least 4 functions, got {len(functions)}"

    # Check calculateTotal function declaration
    calc_func = next((f for f in functions if f.name == "calculateTotal"), None)
    assert calc_func is not None
    assert calc_func.is_async is False
    assert len(calc_func.parameters) == 2
    assert calc_func.parameters[0]["name"] == "items"
    assert calc_func.parameters[1]["name"] == "discount"

    # Check async arrow function
    account_func = next((f for f in functions if f.name == "findAccount"), None)
    assert account_func is not None
    assert account_func.is_async is True
    assert len(account_func.parameters) == 1
    assert account_func.parameters[0]["name"] == "accountId"

    # Check Express routes
    health_route = next((f for f in functions if "health" in f.name or any("health" in d for d in f.decorators)), None)
    assert health_route is not None
    assert any("router.get" in d or "get" in d.lower() for d in health_route.decorators)

    login_route = next((f for f in functions if "login" in f.name or any("login" in d for d in f.decorators)), None)
    assert login_route is not None
    assert login_route.is_async is True


def test_typescript_parser_extracts_typed_functions_and_decorators():
    parser = TypeScriptParser()
    functions = parser.parse_file("users.controller.ts", SAMPLE_TS_CODE)

    assert len(functions) >= 4, f"Expected at least 4 functions, got {len(functions)}"

    # Check processPayment typed function
    pay_func = next((f for f in functions if f.name == "processPayment"), None)
    assert pay_func is not None
    assert pay_func.is_async is True
    assert pay_func.return_type == "Promise<boolean>"
    assert len(pay_func.parameters) == 2
    assert pay_func.parameters[0]["name"] == "amount"
    assert pay_func.parameters[0]["type"] == "number"

    # Check formatAddress arrow function
    fmt_func = next((f for f in functions if f.name == "formatAddress"), None)
    assert fmt_func is not None
    assert fmt_func.return_type == "string"

    # Check class methods with decorators
    get_user = next((f for f in functions if f.name == "getUserById"), None)
    assert get_user is not None
    assert get_user.is_async is True
    assert any("@Get" in d for d in get_user.decorators)
    assert get_user.return_type == "Promise<UserDto>"


def test_parser_registry_polyglot_dispatch():
    registry = ParserRegistry()

    js_parser = registry.get_parser("JavaScript")
    assert isinstance(js_parser, JavaScriptParser)
    assert len(js_parser.parse_file("index.js", SAMPLE_JS_CODE)) >= 4

    ts_parser = registry.get_parser("TypeScript")
    assert isinstance(ts_parser, TypeScriptParser)
    assert len(ts_parser.parse_file("index.ts", SAMPLE_TS_CODE)) >= 4


def test_ts_parser_comment_handling_preserves_decorators_and_ignores_commented_routes():
    code = """
@Controller('orders')
export class OrdersController { // { brace inside comment must not break depth
    /**
     * @param {string} id {@link Order
     */
    // @Get('/deprecated')
    // oldHandler() {}

    @Get('/:id')
    // comment between decorator and method must preserve @Get
    async getOrder(@Param('id') id: string): Promise<OrderDto> {
        return this.svc.get(id);
    }
}
"""
    funcs = TypeScriptParser().parse_file("orders.controller.ts", code)
    assert all(f.name != "oldHandler" for f in funcs)
    get_order = next(f for f in funcs if f.name == "getOrder")
    assert "@Controller('orders')" in get_order.decorators
    assert "@Get('/:id')" in get_order.decorators


def test_ts_parser_depth_gates_class_methods_and_supports_allman_braces():
    code = """
@Controller('items')
export class ItemsController
{
    async findOne(id: string): Promise<Item> {
        if (id) {
            for (const ch of id) {
                switch (ch) {
                    default: break;
                }
            }
        }
        return this.svc.find(id);
    }
}

export function standaloneHelper(x: number): number {
    return x + 1;
}
"""
    funcs = TypeScriptParser().parse_file("items.controller.ts", code)
    names = [f.name for f in funcs]
    assert "if" not in names and "for" not in names and "switch" not in names
    find_one = next(f for f in funcs if f.name == "findOne")
    assert find_one.qualified_name == "ItemsController.findOne"
    helper = next(f for f in funcs if f.name == "standaloneHelper")
    assert helper.qualified_name == "standaloneHelper"


def test_ts_parser_multiline_signature_with_nested_brace_parameter_decorator():
    code = """
@Controller('orders')
export class OrdersController {
    @Post('/update')
    async updateOrder(
        @Param('id') id: string, // inline comment with ) inside signature
        @Body(new ValidationPipe({ whitelist: true })) dto: UpdateOrderDto,
        label: string = '('
    ): Promise<OrderDto> {
        return this.svc.update(id, dto);
    }
}
"""
    funcs = TypeScriptParser().parse_file("orders.controller.ts", code)
    upd = next(f for f in funcs if f.name == "updateOrder")
    assert [p["name"] for p in upd.parameters] == ["id", "dto", "label"]
    assert upd.parameters[0]["type"] == "string"
    assert upd.parameters[1]["type"] == "UpdateOrderDto"
    assert upd.parameters[2]["default"] == "'('"


def test_js_parser_resyncs_brace_depth_after_regex_literal_and_exempts_callbacks():
    code = """
function brokenByRegex() {
    const re = /{/g;
    return re;
}

describe('suite', () => {
    it('does not swallow next function', () => {});
});

app.listen(3000, () => {
    console.log('ready');
});

export const x = withAuth(async (req) => {
    return true;
});

function recovered(a, b) {
    return a + b;
}
"""
    funcs = JavaScriptParser().parse_file("app.js", code)
    names = [f.name for f in funcs]
    assert "brokenByRegex" in names
    assert "recovered" in names
    assert "console" not in names


def test_js_parser_iife_resync_documented_limitation():
    """Column-0 } resets depth even inside IIFE wrappers (explicit documented trade-off)."""
    code = """
(function() {
    class Inner {
        helper() { return 1; }
    }
}());

function afterIife() {
    return 2;
}
"""
    funcs = JavaScriptParser().parse_file("iife.js", code)
    after = next(f for f in funcs if f.name == "afterIife")
    assert after.qualified_name == "afterIife"


def test_parser_registry_returns_none_for_unsupported_and_pins_counts(tmp_path):
    from engine.analyzer.file_scanner import FileScanner

    (tmp_path / "Main.java").write_text("public class Main {}", encoding="utf-8")
    (tmp_path / "Helper.html").write_text("<html></html>", encoding="utf-8")
    (tmp_path / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")

    scanned = FileScanner().scan(tmp_path)
    registry = ParserRegistry()
    assert registry.get_parser("Java") is None
    assert registry.get_parser("C++") is None
    assert registry.get_parser("HTML") is None

    parsed_files = sum(1 for sf in scanned if (p := registry.get_parser(sf.language)) and p.parse(sf))
    assert len(scanned) == 3
    assert parsed_files == 1


def test_jsts_parsers_resist_hostile_redos_inputs():
    cases = {
        "longline": "function a() {}\n" + ("x" * 100_000) + "\nfunction b() {}\n",
        "parens": "function " + "a(" * 5000 + "\nfunction ok() {}\n",
        "braces": "{" * 20000 + "\nfunction ok() {}\n",
        "quotes": "'" * 50000 + "\nfunction ok() {}\n",
        "decor": "@Get(" * 3000 + "\nfunction ok() {}\n",
        "arrow": "const f = " + "(a) => " * 3000 + "1;\nfunction ok() {}\n",
    }
    js, ts = JavaScriptParser(), TypeScriptParser()
    for label, src in cases.items():
        for parser, fname in ((js, "h.js"), (ts, "h.ts")):
            t0 = time.perf_counter()
            parser.parse_file(fname, src)
            dt = time.perf_counter() - t0
            assert dt < 2.0, f"{label} ({fname}) took {dt:.2f}s"


@pytest.mark.xfail(strict=True, reason="Known line-based JS/TS limitation: unclosed braces inside multiline template literals skew brace_depth")
def test_jsts_template_literal_with_unbalanced_brace_known_limitation():
    code = "const s = `multiline\n  { unclosed on line 2\n`;\nfunction afterTpl() {}\n"
    names = [f.name for f in JavaScriptParser().parse_file("t.js", code)]
    assert "afterTpl" in names


@pytest.mark.xfail(strict=True, reason="Known JS/TS depth-0 scope limitation: functions nested inside IIFE wrappers are omitted")
def test_jsts_iife_inner_function_known_limitation():
    code = "(function (root) {\n'use strict';\nfunction inner() {}\n})(this);\nfunction top() {}\n"
    names = [f.name for f in JavaScriptParser().parse_file("u.js", code)]
    assert "inner" in names


@pytest.mark.xfail(strict=True, reason="Known TS scope limitation: object-literal methods and namespace functions are out of scope")
def test_ts_object_method_and_namespace_known_limitation():
    code = textwrap.dedent("""
        const obj = { method() {}, arrow: () => {} };
        namespace NS { export function inNs() {} }
    """)
    names = [f.name for f in TypeScriptParser().parse_file("c.ts", code)]
    assert {"method", "inNs"}.issubset(names)
