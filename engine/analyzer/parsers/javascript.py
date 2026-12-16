"""JavaScript & Express AST Parser for ASTRA.

Extracts functions, arrow functions, class methods, parameters, and Express route handlers.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List

from engine.analyzer.models.function import FunctionInfo
from engine.analyzer.parsers.js_base import JSBaseParser


class JavaScriptParser(JSBaseParser):
    """JavaScript AST Parser for Node.js / Express applications."""

    EXPRESS_ROUTE_REGEX = re.compile(
        r"([a-zA-Z_$][a-zA-Z0-9_$]*)\.(get|post|put|delete|patch|options|head)\(\s*['\"]([^'\"]+)['\"]\s*,\s*(async\s*)?(?:\(([^)]*)\)|([a-zA-Z0-9_$]+))",
        re.IGNORECASE,
    )

    FN_DECL_REGEX = re.compile(
        r"^(?:export\s+)?(?:default\s+)?(async\s+)?function(?:\s+([a-zA-Z0-9_$]+))?\s*\(([^)]*)\)",
        re.IGNORECASE,
    )

    ARROW_FN_REGEX = re.compile(
        r"^(?:export\s+)?(?:const|let|var)\s+([a-zA-Z0-9_$]+)\s*=\s*(async\s*)?(?:\(([^)]*)\)|([a-zA-Z0-9_$]+))\s*=>",
        re.IGNORECASE,
    )

    FN_EXPR_REGEX = re.compile(
        r"^(?:export\s+)?(?:const|let|var)\s+([a-zA-Z0-9_$]+)\s*=\s*(async\s*)?function\s*\(([^)]*)\)",
        re.IGNORECASE,
    )

    METHOD_DECL_REGEX = re.compile(
        r"^(?:(?:static|async|get|set)\s+)*([a-zA-Z0-9_$]+)\s*\(([^)]*)\)\s*\{",
    )

    def parse_file(self, file_path: str, file_content: str) -> List[FunctionInfo]:
        functions: List[FunctionInfo] = []
        seen_keys = set()

        def handle_statement(ctx: Dict[str, Any]) -> bool:
            idx: int = ctx["line_number"]
            stmt: str = ctx["statement"]
            brace_depth: int = ctx["brace_depth"]
            current_class = ctx["current_class"]
            in_class_at_depth: bool = ctx["in_class_at_depth"]
            pending_decorators: List[str] = ctx["pending_decorators"]
            pending_docstring = ctx["pending_docstring"]

            # 1. Express Routes (allowed at top-level or inside route-registration functions)
            route_match = self.EXPRESS_ROUTE_REGEX.search(stmt)
            if route_match:
                router_var = route_match.group(1)
                method = route_match.group(2).lower()
                path = route_match.group(3)
                is_async = bool(route_match.group(4))
                raw_params = route_match.group(5) or route_match.group(6) or "req, res"
                route_params = [
                    p
                    for p in self._parse_parameters(raw_params)
                    if p.get("name") not in {"req", "res", "next", "request", "response", "ctx"}
                ]

                path_slug = re.sub(r"[^a-zA-Z0-9_]", "_", path.strip("/")) or "root"
                fn_name = f"route_{method}_{path_slug}"
                route_dec = f"@{router_var}.{method}('{path}')"

                key = (fn_name, idx)
                if key not in seen_keys:
                    seen_keys.add(key)
                    functions.append(
                        FunctionInfo(
                            name=fn_name,
                            qualified_name=fn_name,
                            file_path=file_path,
                            line_number=idx,
                            parameters=route_params,
                            return_type="void",
                            decorators=[route_dec],
                            docstring=pending_docstring,
                            called_functions=[],
                            is_async=is_async,
                        )
                    )
                return True

            # 2. Top-level declarations gated to brace_depth == 0
            if brace_depth == 0:
                fn_match = self.FN_DECL_REGEX.match(stmt)
                if fn_match:
                    is_async = bool(fn_match.group(1))
                    fn_name = fn_match.group(2) or f"anonymous_fn_L{idx}"
                    raw_params = fn_match.group(3) or ""
                    if fn_name not in self.CONTROL_KEYWORDS:
                        key = (fn_name, idx)
                        if key not in seen_keys:
                            seen_keys.add(key)
                            functions.append(
                                FunctionInfo(
                                    name=fn_name,
                                    qualified_name=fn_name,
                                    file_path=file_path,
                                    line_number=idx,
                                    parameters=self._parse_parameters(raw_params),
                                    return_type="any",
                                    decorators=list(pending_decorators),
                                    docstring=pending_docstring,
                                    called_functions=[],
                                    is_async=is_async,
                                )
                            )
                        return True

                arrow_match = self.ARROW_FN_REGEX.match(stmt)
                if arrow_match:
                    fn_name = arrow_match.group(1)
                    is_async = bool(arrow_match.group(2))
                    raw_params = arrow_match.group(3) or arrow_match.group(4) or ""
                    key = (fn_name, idx)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        functions.append(
                            FunctionInfo(
                                name=fn_name,
                                qualified_name=fn_name,
                                file_path=file_path,
                                line_number=idx,
                                parameters=self._parse_parameters(raw_params),
                                return_type="any",
                                decorators=list(pending_decorators),
                                docstring=pending_docstring,
                                called_functions=[],
                                is_async=is_async,
                            )
                        )
                    return True

                expr_match = self.FN_EXPR_REGEX.match(stmt)
                if expr_match:
                    fn_name = expr_match.group(1)
                    is_async = bool(expr_match.group(2))
                    raw_params = expr_match.group(3) or ""
                    key = (fn_name, idx)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        functions.append(
                            FunctionInfo(
                                name=fn_name,
                                qualified_name=fn_name,
                                file_path=file_path,
                                line_number=idx,
                                parameters=self._parse_parameters(raw_params),
                                return_type="any",
                                decorators=list(pending_decorators),
                                docstring=pending_docstring,
                                called_functions=[],
                                is_async=is_async,
                            )
                        )
                    return True

            # 3. Class Methods strictly gated to class body brace depth
            if in_class_at_depth and current_class and "{" in stmt and "(" in stmt:
                method_match = self.METHOD_DECL_REGEX.match(stmt)
                if method_match:
                    fn_name = method_match.group(1)
                    raw_params = method_match.group(2)
                    if fn_name not in self.CONTROL_KEYWORDS:
                        is_async = bool(re.search(r"\basync\b", stmt[: stmt.find(fn_name)]))
                        q_name = f"{current_class}.{fn_name}"
                        key = (fn_name, idx)
                        if key not in seen_keys:
                            seen_keys.add(key)
                            functions.append(
                                FunctionInfo(
                                    name=fn_name,
                                    qualified_name=q_name,
                                    file_path=file_path,
                                    line_number=idx,
                                    parameters=self._parse_parameters(raw_params),
                                    return_type="any",
                                    decorators=list(pending_decorators),
                                    docstring=pending_docstring,
                                    called_functions=[],
                                    is_async=is_async,
                                )
                            )
                        return True

            return False

        self._run_statement_scan(file_path, file_content, handle_statement)
        return functions

    def _parse_parameters(self, raw_params: str) -> List[Dict[str, Any]]:
        if not raw_params or not raw_params.strip():
            return []
        params: List[Dict[str, Any]] = []
        for tok in self._split_comma_balanced(raw_params):
            tok_clean = tok.strip()
            if not tok_clean:
                continue
            default_val = None
            if "=" in tok_clean:
                tok_clean, default_val = tok_clean.split("=", 1)
                tok_clean = tok_clean.strip()
                default_val = default_val.strip()

            params.append({
                "name": tok_clean,
                "type": "any",
                "required": default_val is None,
                "default": default_val,
            })
        return params
