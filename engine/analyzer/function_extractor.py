"""Function Extractor & Contract Analyzer for ASTRA Gen-2 Multi-Layer Testing (G2-03).

Extracts callable functions, methods, parameters, type hints, docstrings,
side-effect tags, and purity estimates using AST traversal.
"""

from __future__ import annotations

import ast
import hashlib
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger(__name__)
MAX_EXTRACTED_CONTRACTS = 50


class SideEffectTag:
    FILE_IO = "FILE_IO"
    NETWORK = "NETWORK"
    ENV = "ENV"
    DB = "DB"
    LLM = "LLM"
    RANDOM = "RANDOM"
    TIME = "TIME"


@dataclass(frozen=True)
class ParameterSchema:
    name: str
    type_annotation: str = "Any"
    has_default: bool = False
    default_value: Optional[str] = None
    kind: str = "positional"


@dataclass(frozen=True)
class FunctionContract:
    function_id: str
    qualified_name: str
    file_path: str
    source_hash: str
    line_number: int
    parameters: list[ParameterSchema]
    return_schema: str = "Any"
    docstring: Optional[str] = None
    side_effects: list[str] = field(default_factory=list)
    called_functions: list[str] = field(default_factory=list)
    purity_estimate: float = 1.0
    cyclomatic_complexity: int = 1
    is_async: bool = False
    decorators: list[str] = field(default_factory=list)
    is_method: bool = False
    is_staticmethod: bool = False
    is_classmethod: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "function_id": self.function_id,
            "qualified_name": self.qualified_name,
            "file_path": self.file_path,
            "source_hash": self.source_hash,
            "line_number": self.line_number,
            "parameters": [
                {
                    "name": p.name,
                    "type_annotation": p.type_annotation,
                    "has_default": p.has_default,
                    "default_value": p.default_value,
                }
                for p in self.parameters
            ],
            "return_schema": self.return_schema,
            "docstring": self.docstring,
            "side_effects": self.side_effects,
            "called_functions": self.called_functions,
            "purity_estimate": self.purity_estimate,
            "cyclomatic_complexity": self.cyclomatic_complexity,
            "is_async": self.is_async,
            "decorators": self.decorators,
            "is_method": self.is_method,
            "is_staticmethod": self.is_staticmethod,
            "is_classmethod": self.is_classmethod,
        }


class FunctionASTVisitor(ast.NodeVisitor):
    """Traverses an AST module to extract callable FunctionContracts."""

    def __init__(self, file_path: str, source_code: str):
        self.file_path = file_path
        self.source_code = source_code
        self.contracts: list[FunctionContract] = []
        self.current_class: Optional[str] = None
        self._in_direct_class_scope: bool = False

    def visit_ClassDef(self, node: ast.ClassDef):
        prev = self.current_class
        prev_direct = self._in_direct_class_scope
        self.current_class = node.name
        self._in_direct_class_scope = True
        self.generic_visit(node)
        self._in_direct_class_scope = prev_direct
        self.current_class = prev

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._process(node, is_async=False)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self._process(node, is_async=True)

    def _process(self, node: ast.FunctionDef | ast.AsyncFunctionDef, is_async: bool):
        from engine.analyzer.parsers.python_ast import extract_python_parameters

        func_name = node.name
        is_method = self._in_direct_class_scope

        # Skip private dunder helpers (except __init__ and __new__)
        if func_name.startswith("__") and func_name.endswith("__") and func_name not in ("__init__", "__new__"):
            prev_direct = self._in_direct_class_scope
            self._in_direct_class_scope = False
            try:
                self.generic_visit(node)
            finally:
                self._in_direct_class_scope = prev_direct
            return

        qualified = f"{self.current_class}.{func_name}" if (is_method and self.current_class) else func_name

        # Function segment source hash
        try:
            node_source = ast.get_source_segment(self.source_code, node) or ast.unparse(node)
        except Exception:
            node_source = ast.unparse(node)
        src_hash = hashlib.sha256(node_source.encode("utf-8")).hexdigest()[:16]

        decorators: list[str] = []
        is_staticmethod = False
        is_classmethod = False
        for dec in node.decorator_list:
            try:
                dec_str = ast.unparse(dec)
                decorators.append(dec_str)
                if dec_str == "staticmethod" or dec_str.endswith(".staticmethod"):
                    is_staticmethod = True
                elif dec_str == "classmethod" or dec_str.endswith(".classmethod"):
                    is_classmethod = True
            except Exception:
                pass

        raw_params = extract_python_parameters(
            node.args,
            is_method=is_method and not is_staticmethod,
            is_staticmethod=is_staticmethod,
        )
        parameters: list[ParameterSchema] = [
            ParameterSchema(
                name=p["name"],
                type_annotation=p["type"],
                has_default=not p["required"],
                default_value=p["default"],
                kind=p.get("kind", "positional"),
            )
            for p in raw_params
        ]

        # Return schema
        return_schema = "Any"
        if node.returns:
            try:
                return_schema = ast.unparse(node.returns)
            except Exception:
                pass

        docstring = ast.get_docstring(node)

        # Side effect profiling & complexity
        side_effects, called_funcs, complexity = self._profile_body(node)
        purity = max(0.0, 1.0 - (len(side_effects) * 0.25))

        contract_id = f"fn_{hashlib.sha256(f'{self.file_path}:{qualified}'.encode('utf-8')).hexdigest()[:12]}"

        self.contracts.append(FunctionContract(
            function_id=contract_id,
            qualified_name=qualified,
            file_path=self.file_path,
            source_hash=src_hash,
            line_number=node.lineno,
            parameters=parameters,
            return_schema=return_schema,
            docstring=docstring,
            side_effects=sorted(list(side_effects)),
            called_functions=called_funcs,
            purity_estimate=purity,
            cyclomatic_complexity=complexity,
            is_async=is_async,
            decorators=decorators,
            is_method=is_method,
            is_staticmethod=is_staticmethod,
            is_classmethod=is_classmethod,
        ))

        prev_direct = self._in_direct_class_scope
        self._in_direct_class_scope = False
        try:
            self.generic_visit(node)
        finally:
            self._in_direct_class_scope = prev_direct

    def _profile_body(self, node: ast.AST) -> tuple[set[str], list[str], int]:
        side_effects: set[str] = set()
        called_funcs: list[str] = []
        complexity = 1

        for child in ast.walk(node):
            # Complexity branches
            if isinstance(child, (ast.If, ast.While, ast.For, ast.ExceptHandler, ast.With, ast.Assert)):
                complexity += 1

            if isinstance(child, ast.Call):
                call_name = ""
                if isinstance(child.func, ast.Name):
                    call_name = child.func.id
                elif isinstance(child.func, ast.Attribute):
                    call_name = child.func.attr
                    # Detect common side effects
                    if child.func.attr in ("open", "read", "write", "listdir", "remove", "mkdir"):
                        side_effects.add(SideEffectTag.FILE_IO)
                    elif child.func.attr in ("get", "post", "put", "delete", "request"):
                        side_effects.add(SideEffectTag.NETWORK)
                    elif child.func.attr in ("getenv", "environ"):
                        side_effects.add(SideEffectTag.ENV)
                    elif child.func.attr in ("create", "encode", "predict", "generate", "chat"):
                        side_effects.add(SideEffectTag.LLM)
                    elif child.func.attr in ("query", "execute", "commit", "rollback"):
                        side_effects.add(SideEffectTag.DB)

                if call_name:
                    called_funcs.append(call_name)
                    if call_name in ("open", "print"):
                        side_effects.add(SideEffectTag.FILE_IO)

        return side_effects, called_funcs[:20], complexity


class FunctionExtractor:
    """Discovers and extracts all callable FunctionContracts in a codebase."""

    @classmethod
    def extract_from_file(cls, file_path: str, repo_root: str) -> list[FunctionContract]:
        p = Path(file_path)
        if not p.exists() or not p.is_file() or p.suffix != ".py":
            return []

        try:
            content = p.read_text(encoding="utf-8-sig", errors="replace").lstrip("\ufeff")
            tree = ast.parse(content, filename=str(p))
            rel_path = str(p.relative_to(Path(repo_root))).replace("\\", "/")
            visitor = FunctionASTVisitor(file_path=rel_path, source_code=content)
            visitor.visit(tree)
            return visitor.contracts
        except (OSError, SyntaxError, ValueError, RecursionError, MemoryError):
            return []
        except Exception:
            return []

    @classmethod
    def extract_from_directory(cls, repo_root: str) -> list[FunctionContract]:
        from engine.analyzer.file_scanner import FileScanner, DEFAULT_IGNORE_DIRS

        all_contracts: list[FunctionContract] = []
        ignore_dirs = DEFAULT_IGNORE_DIRS | {
            ".github", "tests", "test", "docs", "doc", "examples", "example", "samples"
        }
        scanner = FileScanner(max_file_size_mb=1, ignore_dirs=ignore_dirs)
        for sf in scanner.scan(Path(repo_root)):
            if sf.language == "Python":
                all_contracts.extend(cls.extract_from_file(sf.path, repo_root))

        # Sort: public pure functions first, then complexity descending, with deterministic path/line tie-breaker
        all_contracts.sort(
            key=lambda c: (
                0 if not c.qualified_name.startswith("_") else 1,
                -c.purity_estimate,
                -c.cyclomatic_complexity,
                c.file_path,
                c.line_number,
            )
        )
        if len(all_contracts) > MAX_EXTRACTED_CONTRACTS:
            logger.warning(
                "FunctionExtractor truncated extracted contracts from %d to %d limit",
                len(all_contracts),
                MAX_EXTRACTED_CONTRACTS,
            )
            return all_contracts[:MAX_EXTRACTED_CONTRACTS]
        return all_contracts
