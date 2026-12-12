"""Shared JS/TS Parser Utilities: Quote/Comment Stripping, Brace Tracking, Lookahead & Security Bounds."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from engine.analyzer.models.function import FunctionInfo
from engine.analyzer.parsers.base import BaseASTParser

logger = logging.getLogger(__name__)

MAX_JS_PARSE_BYTES = 1_000_000
MAX_LINE_LENGTH = 4096
MAX_SIG_BUFFER_LINES = 15

CALLBACK_CALL_REGEX = re.compile(
    r"\b(?:describe|it|test|listen|use|then|catch|map|forEach|filter)\s*\("
)
CANDIDATE_FN_HEAD_REGEX = re.compile(
    r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?function\b"
)
CANDIDATE_ARROW_HEAD_REGEX = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+[a-zA-Z_$][a-zA-Z0-9_$]*\s*=\s*(?:async\s*)?\("
)
CANDIDATE_METHOD_HEAD_REGEX = re.compile(
    r"^(?:(?:public|private|protected|static|readonly|override|async|get|set)\s+)*"
    r"([a-zA-Z_$][a-zA-Z0-9_$]*)\s*\("
)
CLASS_DECL_REGEX = re.compile(
    r"^(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([a-zA-Z_$][a-zA-Z0-9_$]*)\b"
)


class JSBaseParser(BaseASTParser):
    """Shared stateful scanner and utilities for JavaScript and TypeScript line/signature parsing."""

    CONTROL_KEYWORDS = {"if", "for", "while", "switch", "catch", "with", "constructor"}
    EXPRESS_ROUTE_CHECK = re.compile(
        r"[a-zA-Z_$][a-zA-Z0-9_$]*\.(?:get|post|put|delete|patch|options|head)\(\s*['\"][^'\"]+['\"]\s*,",
        re.IGNORECASE,
    )

    @staticmethod
    def strip_unquoted_line_comment(line: str) -> str:
        """Strip trailing `// ...` comments while respecting single, double, and backtick quotes."""
        in_quote: Optional[str] = None
        escaped = False
        n = len(line)
        i = 0
        while i < n:
            ch = line[i]
            if escaped:
                escaped = False
                i += 1
                continue
            if ch == "\\" and in_quote is not None:
                escaped = True
                i += 1
                continue
            if in_quote is not None:
                if ch == in_quote:
                    in_quote = None
                i += 1
                continue
            if ch in ("'", '"', "`"):
                in_quote = ch
                i += 1
                continue
            if ch == "/" and i + 1 < n and line[i + 1] == "/":
                return line[:i].rstrip()
            i += 1
        return line

    @staticmethod
    def count_unquoted_chars(text: str) -> Tuple[int, int]:
        """Return (brace_delta, paren_delta) ignoring characters inside string/template quotes."""
        brace_delta = 0
        paren_delta = 0
        in_quote: Optional[str] = None
        escaped = False
        for ch in text:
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
            if ch == "{":
                brace_delta += 1
            elif ch == "}":
                brace_delta -= 1
            elif ch == "(":
                paren_delta += 1
            elif ch == ")":
                paren_delta -= 1
        return brace_delta, paren_delta

    @staticmethod
    def _split_comma_balanced(text: str) -> List[str]:
        tokens: List[str] = []
        cur: List[str] = []
        depth = 0
        in_quote: Optional[str] = None
        escaped = False
        for ch in text:
            if escaped:
                escaped = False
                cur.append(ch)
                continue
            if ch == "\\" and in_quote is not None:
                escaped = True
                cur.append(ch)
                continue
            if in_quote is not None:
                if ch == in_quote:
                    in_quote = None
                cur.append(ch)
                continue
            if ch in ("'", '"', "`"):
                in_quote = ch
                cur.append(ch)
                continue
            if ch in "([{<":
                depth += 1
            elif ch in ")]}>":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                tok = "".join(cur).strip()
                if tok:
                    tokens.append(tok)
                cur = []
                continue
            cur.append(ch)
        if cur:
            tok = "".join(cur).strip()
            if tok:
                tokens.append(tok)
        return tokens

    @staticmethod
    def strip_param_decorators(token: str) -> str:
        """Strip leading NestJS/TS parameter decorators including nested parens/braces."""
        s = token.strip()
        while s.startswith("@"):
            m = re.match(r"^@[a-zA-Z_$][a-zA-Z0-9_$]*\s*", s)
            if not m:
                break
            pos = m.end()
            if pos < len(s) and s[pos] == "(":
                depth = 0
                in_quote: Optional[str] = None
                escaped = False
                while pos < len(s):
                    ch = s[pos]
                    if escaped:
                        escaped = False
                    elif ch == "\\" and in_quote is not None:
                        escaped = True
                    elif in_quote is not None:
                        if ch == in_quote:
                            in_quote = None
                    elif ch in ("'", '"', "`"):
                        in_quote = ch
                    elif ch == "(":
                        depth += 1
                    elif ch == ")":
                        depth -= 1
                        if depth == 0:
                            pos += 1
                            break
                    pos += 1
            s = s[pos:].strip()
        return s

    @classmethod
    def is_candidate_multiline_declaration(cls, stripped_line: str, in_class_at_depth: bool) -> bool:
        """Return True only when a line starts a function/method signature eligible for lookahead."""
        if cls.EXPRESS_ROUTE_CHECK.search(stripped_line):
            return False
        if CALLBACK_CALL_REGEX.search(stripped_line):
            return False
        if "=>" in stripped_line:
            return False
        if CANDIDATE_FN_HEAD_REGEX.match(stripped_line) or CANDIDATE_ARROW_HEAD_REGEX.match(stripped_line):
            return True
        if in_class_at_depth:
            m = CANDIDATE_METHOD_HEAD_REGEX.match(stripped_line)
            if m and m.group(1) not in cls.CONTROL_KEYWORDS:
                return True
        return False

    def _run_statement_scan(
        self,
        file_path: str,
        file_content: str,
        statement_handler: Callable[[Dict[str, Any]], bool],
    ) -> None:
        if len(file_content.encode("utf-8", errors="replace")) > MAX_JS_PARSE_BYTES:
            logger.warning("Skipping %s: exceeds %d-byte JS/TS parse limit.", file_path, MAX_JS_PARSE_BYTES)
            return

        lines = file_content.lstrip("\ufeff").splitlines()
        n = len(lines)

        brace_depth = 0
        current_class: Optional[str] = None
        class_brace_depth = 0
        awaiting_class_brace = False
        current_class_decorators: List[str] = []

        pending_decorators: List[str] = []
        pending_docstring: Optional[str] = None
        in_block_comment = False
        in_jsdoc = False
        jsdoc_lines: List[str] = []
        warned_long_line = False

        idx = 0
        while idx < n:
            raw_line = lines[idx]
            raw_stripped = raw_line.strip()

            # 1. Multi-line JSDoc / Block comment handling (excluded from brace counting)
            if in_block_comment:
                if "*/" in raw_stripped:
                    if in_jsdoc:
                        jsdoc_lines.append(raw_stripped.split("*/", 1)[0].lstrip("* ").strip())
                        pending_docstring = " ".join(p for p in jsdoc_lines if p).strip() or None
                    in_block_comment = False
                    in_jsdoc = False
                elif in_jsdoc:
                    jsdoc_lines.append(raw_stripped.lstrip("* ").strip())
                idx += 1
                continue

            if raw_stripped.startswith("/**"):
                after = raw_stripped[3:]
                if "*/" in after:
                    pending_docstring = after.split("*/", 1)[0].strip() or None
                else:
                    in_block_comment = True
                    in_jsdoc = True
                    jsdoc_lines = [after.strip()]
                idx += 1
                continue

            if raw_stripped.startswith("/*"):
                after = raw_stripped[2:]
                if "*/" not in after:
                    in_block_comment = True
                    in_jsdoc = False
                idx += 1
                continue

            # 2. Exact column-0 `}` resync rule
            if raw_line.startswith("}"):
                brace_depth = 0
                current_class = None
                class_brace_depth = 0
                awaiting_class_brace = False
                current_class_decorators = []
                pending_decorators = []
                pending_docstring = None
                idx += 1
                continue

            clean_line = self.strip_unquoted_line_comment(raw_line)
            stripped = clean_line.strip()

            # 3. Long-line guard: skip regexes, still count unquoted braces linearly
            if len(raw_line) > MAX_LINE_LENGTH:
                if not warned_long_line:
                    logger.warning("Skipping regex parse on long line (>%d chars) in %s.", MAX_LINE_LENGTH, file_path)
                    warned_long_line = True
                b_delta, _ = self.count_unquoted_chars(clean_line)
                brace_depth = max(0, brace_depth + b_delta)
                if current_class is not None and not awaiting_class_brace and brace_depth < class_brace_depth:
                    current_class = None
                    class_brace_depth = 0
                    current_class_decorators = []
                idx += 1
                continue

            # 4. Pure `//` or blank line: preserve pending decorators and JSDoc across comment lines
            if not stripped:
                idx += 1
                continue

            # 5. Decorator lines
            if stripped.startswith("@"):
                pending_decorators.append(stripped)
                b_delta, _ = self.count_unquoted_chars(clean_line)
                brace_depth = max(0, brace_depth + b_delta)
                idx += 1
                continue

            # 6. Lookahead multi-line signature buffer (lookahead only; count braces once on consume)
            in_class_at_depth = (
                current_class is not None
                and not awaiting_class_brace
                and brace_depth == class_brace_depth
            )
            effective_stmt = stripped
            advance_to = idx + 1

            _, p_delta = self.count_unquoted_chars(clean_line)
            if p_delta > 0 and self.is_candidate_multiline_declaration(stripped, in_class_at_depth):
                buf = [stripped]
                j = idx + 1
                while j < n and (j - idx) < MAX_SIG_BUFFER_LINES and p_delta > 0:
                    next_clean = self.strip_unquoted_line_comment(lines[j]).strip()
                    if next_clean:
                        buf.append(next_clean)
                        _, next_p = self.count_unquoted_chars(next_clean)
                        p_delta += next_p
                    j += 1
                if p_delta <= 0:
                    effective_stmt = " ".join(buf)
                    advance_to = j

            # 7. Class declaration header tracking
            class_match = CLASS_DECL_REGEX.match(effective_stmt)
            if class_match:
                current_class = class_match.group(1)
                current_class_decorators = list(pending_decorators)
                pending_decorators = []
                pending_docstring = None
                awaiting_class_brace = True
                b_delta, _ = self.count_unquoted_chars(effective_stmt)
                brace_depth = max(0, brace_depth + b_delta)
                if "{" in effective_stmt:
                    if b_delta > 0:
                        class_brace_depth = brace_depth
                        awaiting_class_brace = False
                    else:
                        # Single-line empty/inline class `class Foo {}` opens and closes immediately
                        current_class = None
                        class_brace_depth = 0
                        awaiting_class_brace = False
                        current_class_decorators = []
                idx = advance_to
                continue

            # 8. Dispatch statement to language-specific extractor before opening-brace increment
            stmt_brace_depth = brace_depth
            in_class_now = (
                current_class is not None
                and not awaiting_class_brace
                and stmt_brace_depth == class_brace_depth
            )

            matched = statement_handler({
                "line_number": idx + 1,
                "statement": effective_stmt,
                "brace_depth": stmt_brace_depth,
                "current_class": current_class if in_class_now else None,
                "in_class_at_depth": in_class_now,
                "pending_decorators": pending_decorators,
                "class_decorators": current_class_decorators if in_class_now else [],
                "pending_docstring": pending_docstring,
            })

            if matched:
                pending_decorators.clear()
                pending_docstring = None

            # 9. Update brace depth ONCE for the consumed statement
            b_delta, _ = self.count_unquoted_chars(effective_stmt)
            brace_depth = max(0, brace_depth + b_delta)

            if awaiting_class_brace and "{" in effective_stmt:
                class_brace_depth = brace_depth
                awaiting_class_brace = False

            if current_class is not None and not awaiting_class_brace and brace_depth < class_brace_depth:
                current_class = None
                class_brace_depth = 0
                current_class_decorators = []

            idx = advance_to
