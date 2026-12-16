"""TypeScript & NestJS AST Parser for ASTRA.

Extracts typed functions, arrow functions, NestJS decorators, interfaces, and class methods.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from engine.analyzer.models.function import FunctionInfo
from engine.analyzer.parsers.js_base import JSBaseParser


class TypeScriptParser(JSBaseParser):
    """TypeScript AST Parser for Node.js / NestJS / Next.js applications."""

    TS_FN_DECL_REGEX = re.compile(
        r"^(?:export\s+)?(?:default\s+)?(async\s+)?function(?:\s+([a-zA-Z0-9_$]+))?\s*\((.*)\)(?:\s*:\s*([^;{]+))?",
        re.IGNORECASE,
    )

    TS_ARROW_FN_REGEX = re.compile(
        r"^(?:export\s+)?(?:const|let|var)\s+([a-zA-Z0-9_$]+)\s*=\s*(async\s*)?(?:\((.*)\)|([a-zA-Z0-9_$]+))(?:\s*:\s*([^=>;{]+))?\s*=>",
        re.IGNORECASE,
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
            class_decorators: List[str] = ctx["class_decorators"]
            pending_docstring = ctx["pending_docstring"]

            # 1. Top-level Function & Arrow Declarations (brace_depth == 0)
            if brace_depth == 0:
                fn_sig = self._extract_top_level_fn(stmt)
                if fn_sig:
                    fn_name, raw_params, ret_type, is_async = fn_sig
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
                                    return_type=ret_type,
                                    decorators=list(pending_decorators),
                                    docstring=pending_docstring,
                                    called_functions=[],
                                    is_async=is_async or ret_type.startswith("Promise<"),
                                )
                            )
                        return True

                arrow_match = self.TS_ARROW_FN_REGEX.match(stmt)
                if arrow_match:
                    fn_name = arrow_match.group(1)
                    is_async = bool(arrow_match.group(2))
                    raw_params = arrow_match.group(3) or arrow_match.group(4) or ""
                    ret_type = (arrow_match.group(5) or "any").strip()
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
                                return_type=ret_type,
                                decorators=list(pending_decorators),
                                docstring=pending_docstring,
                                called_functions=[],
                                is_async=is_async or ret_type.startswith("Promise<"),
                            )
                        )
                    return True

            # 2. Class Methods strictly gated to class body depth
            if in_class_at_depth and current_class and "(" in stmt and "{" in stmt:
                method_info = self._extract_method_signature(stmt)
                if method_info:
                    fn_name, raw_params, ret_type, is_async = method_info
                    if fn_name not in self.CONTROL_KEYWORDS:
                        q_name = f"{current_class}.{fn_name}"
                        combined_decorators = [
                            d for d in class_decorators if d.startswith("@Controller(")
                        ] + list(pending_decorators)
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
                                    return_type=ret_type,
                                    decorators=combined_decorators,
                                    docstring=pending_docstring,
                                    called_functions=[],
                                    is_async=is_async or ret_type.startswith("Promise<"),
                                )
                            )
                        return True

            return False

        self._run_statement_scan(file_path, file_content, handle_statement)
        return functions

    @classmethod
    def _find_balanced_paren_range(cls, text: str, open_idx: int) -> int:
        depth = 0
        in_quote: Optional[str] = None
        escaped = False
        for i in range(open_idx, len(text)):
            ch = text[i]
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_quote is not None:
                escaped = True
                continue
            if in_quote is not None:
                if ch == in_quote:
                    in_quote = None
                continue
            if ch in ("'", '"', "`"):
                in_quote = ch
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
        return -1

    @classmethod
    def _extract_balanced_return_type(cls, rest: str) -> str:
        """Scan return type annotation respecting nested <>, (), [], {}, and string literals."""
        s = rest.strip()
        if not s.startswith(":"):
            return "any"
        s = s[1:].strip()
        angle = paren = bracket = brace = 0
        in_quote: Optional[str] = None
        escaped = False
        end_idx = len(s)
        for idx, ch in enumerate(s):
            if escaped:
                escaped = False
                continue
            if in_quote is not None:
                if ch == "\\":
                    escaped = True
                elif ch == in_quote:
                    in_quote = None
                continue
            if ch in ("'", '"', "`"):
                in_quote = ch
                continue
            if ch == "<":
                angle += 1
            elif ch == ">":
                # Do not treat arrow '=>' as closing angle bracket
                if idx > 0 and s[idx - 1] == "=":
                    if angle == 0 and paren == 0 and bracket == 0 and brace == 0:
                        end_idx = idx - 1
                        break
                elif angle > 0:
                    angle -= 1
            elif ch == "(":
                paren += 1
            elif ch == ")":
                paren = max(0, paren - 1)
            elif ch == "[":
                bracket += 1
            elif ch == "]":
                bracket = max(0, bracket - 1)
            elif ch == "{":
                if angle == 0 and paren == 0 and bracket == 0 and brace == 0:
                    end_idx = idx
                    break
                brace += 1
            elif ch == "}":
                brace = max(0, brace - 1)
            elif ch == ";" and angle == 0 and paren == 0 and bracket == 0 and brace == 0:
                end_idx = idx
                break
        extracted = s[:end_idx].strip()
        return extracted or "any"

    @classmethod
    def _extract_top_level_fn(cls, line: str) -> Optional[Tuple[str, str, str, bool]]:
        head_match = re.match(
            r"^(?:export\s+)?(?:default\s+)?(async\s+)?function(?:\s+([a-zA-Z0-9_$]+))?\s*\(",
            line,
            re.IGNORECASE,
        )
        if not head_match:
            return None
        is_async = bool(head_match.group(1))
        fn_name = head_match.group(2) or "anonymous_fn"
        open_idx = head_match.end() - 1
        close_idx = cls._find_balanced_paren_range(line, open_idx)
        if close_idx == -1:
            return None
        raw_params = line[open_idx + 1 : close_idx].strip()
        rest = line[close_idx + 1 :].strip()
        ret_type = cls._extract_balanced_return_type(rest)
        return fn_name, raw_params, ret_type, is_async

    @classmethod
    def _extract_method_signature(cls, line: str) -> Optional[Tuple[str, str, str, bool]]:
        open_idx = line.find("(")
        if open_idx == -1:
            return None
        prefix = line[:open_idx].strip()
        tokens = prefix.split()
        if not tokens:
            return None
        fn_name = tokens[-1]
        if not re.match(r"^[a-zA-Z0-9_$]+$", fn_name):
            return None
        is_async = "async" in tokens[:-1]

        close_idx = cls._find_balanced_paren_range(line, open_idx)
        if close_idx == -1:
            return None

        raw_params = line[open_idx + 1 : close_idx].strip()
        rest = line[close_idx + 1 :].strip()
        ret_type = cls._extract_balanced_return_type(rest)

        return fn_name, raw_params, ret_type, is_async

    def _parse_parameters(self, raw_params: str) -> List[Dict[str, Any]]:
        if not raw_params or not raw_params.strip():
            return []
        params: List[Dict[str, Any]] = []
        for tok in self._split_comma_balanced(raw_params):
            tok_clean = self.strip_param_decorators(tok)
            if not tok_clean:
                continue
            default_val = None
            if "=" in tok_clean:
                tok_clean, default_val = tok_clean.split("=", 1)
                tok_clean = tok_clean.strip()
                default_val = default_val.strip()

            type_ann = "any"
            is_optional = False
            if ":" in tok_clean:
                name_part, type_ann = tok_clean.split(":", 1)
                name_part = name_part.strip()
                type_ann = type_ann.strip()
            else:
                name_part = tok_clean.strip()

            if name_part.endswith("?"):
                name_part = name_part[:-1].strip()
                is_optional = True

            params.append({
                "name": name_part,
                "type": type_ann,
                "required": not is_optional and default_val is None,
                "default": default_val,
            })
        return params
