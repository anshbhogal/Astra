import ast
from pathlib import Path
from typing import List, Dict, Any, Optional
from engine.analyzer.parsers.base import BaseASTParser
from engine.analyzer.models.function import FunctionInfo


def _safe_unparse(node: ast.AST, fallback: str = "Any") -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return fallback


def extract_python_parameters(
    args: ast.arguments,
    is_method: bool = False,
    is_staticmethod: bool = False,
) -> List[Dict[str, Any]]:
    """Extract positional-only, regular, vararg, keyword-only, and kwarg parameters."""
    params: List[Dict[str, Any]] = []

    positional = list(args.posonlyargs) + list(args.args)
    posonly_count = len(args.posonlyargs)
    defaults = list(args.defaults)
    default_offset = len(positional) - len(defaults)

    for idx, arg in enumerate(positional):
        default_val = None
        if idx >= default_offset:
            default_val = _safe_unparse(defaults[idx - default_offset], "...")

        # Skip index-0 receiver (self, cls, mcs, etc.) only on direct non-@staticmethod methods
        if is_method and not is_staticmethod and idx == 0:
            continue

        param_type = _safe_unparse(arg.annotation, "Any") if arg.annotation else "Any"
        kind = "posonly" if idx < posonly_count else "positional"
        params.append({
            "name": arg.arg,
            "type": param_type,
            "required": default_val is None,
            "default": default_val,
            "kind": kind,
        })

    if args.vararg:
        var_type = _safe_unparse(args.vararg.annotation, "Any") if args.vararg.annotation else "Any"
        params.append({
            "name": f"*{args.vararg.arg}",
            "type": var_type,
            "required": False,
            "default": None,
            "kind": "var_positional",
        })

    for kw_arg, kw_def in zip(args.kwonlyargs, args.kw_defaults):
        kw_type = _safe_unparse(kw_arg.annotation, "Any") if kw_arg.annotation else "Any"
        default_val = _safe_unparse(kw_def, "...") if kw_def is not None else None
        params.append({
            "name": kw_arg.arg,
            "type": kw_type,
            "required": kw_def is None,
            "default": default_val,
            "kind": "kwonly",
        })

    if args.kwarg:
        kwarg_type = _safe_unparse(args.kwarg.annotation, "Any") if args.kwarg.annotation else "Any"
        params.append({
            "name": f"**{args.kwarg.arg}",
            "type": kwarg_type,
            "required": False,
            "default": None,
            "kind": "var_keyword",
        })

    return params


class FunctionVisitor(ast.NodeVisitor):
    """AST NodeVisitor traversing Python modules to extract function metadata and route decorators."""

    def __init__(self, file_path: str):
        self.file_path = file_path
        self.functions: List[FunctionInfo] = []
        self.current_class: Optional[str] = None
        self._in_direct_class_scope: bool = False

    def visit_ClassDef(self, node: ast.ClassDef):
        prev_class = self.current_class
        prev_direct = self._in_direct_class_scope
        self.current_class = node.name
        self._in_direct_class_scope = True
        self.generic_visit(node)
        self._in_direct_class_scope = prev_direct
        self.current_class = prev_class

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._process_function(node, is_async=False)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self._process_function(node, is_async=True)

    def _process_function(self, node: ast.AST, is_async: bool):
        func_node = node  # type: ignore
        func_name = func_node.name
        is_method = self._in_direct_class_scope

        if is_method and self.current_class:
            qualified_name = f"{self.current_class}.{func_name}"
        else:
            qualified_name = func_name

        # Extract Decorators
        decorators: List[str] = []
        is_staticmethod = False
        for dec in func_node.decorator_list:
            try:
                dec_str = ast.unparse(dec)
                if dec_str == "staticmethod" or dec_str.endswith(".staticmethod"):
                    is_staticmethod = True
                if not dec_str.startswith("@"):
                    dec_str = f"@{dec_str}"
                decorators.append(dec_str)
            except Exception:
                pass

        # Extract Parameters
        parameters = extract_python_parameters(
            func_node.args,
            is_method=is_method,
            is_staticmethod=is_staticmethod,
        )

        # Return Annotation
        return_type = "Any"
        if func_node.returns:
            return_type = _safe_unparse(func_node.returns, "Any")

        # Docstring
        docstring = ast.get_docstring(func_node)

        # Extracted Called Functions inside body
        called_functions = self._extract_called_functions(func_node)

        self.functions.append(
            FunctionInfo(
                name=func_name,
                qualified_name=qualified_name,
                file_path=self.file_path,
                line_number=func_node.lineno,
                parameters=parameters,
                return_type=return_type,
                decorators=decorators,
                docstring=docstring,
                called_functions=called_functions,
                is_async=is_async,
            )
        )

        prev_direct = self._in_direct_class_scope
        self._in_direct_class_scope = False
        try:
            self.generic_visit(node)
        finally:
            self._in_direct_class_scope = prev_direct

    def _extract_called_functions(self, func_node: ast.AST) -> List[str]:
        calls = []

        class CallVisitor(ast.NodeVisitor):
            def visit_Call(self, call_node: ast.Call):
                try:
                    if isinstance(call_node.func, ast.Name):
                        calls.append(call_node.func.id)
                    elif isinstance(call_node.func, ast.Attribute):
                        if isinstance(call_node.func.value, ast.Name):
                            calls.append(f"{call_node.func.value.id}.{call_node.func.attr}")
                        else:
                            calls.append(call_node.func.attr)
                except Exception:
                    pass
                self.generic_visit(call_node)

        call_visitor = CallVisitor()
        for stmt in getattr(func_node, "body", []):
            call_visitor.visit(stmt)

        return list(set(calls))


class PythonASTParser(BaseASTParser):
    """Deterministic Python AST Parser using built-in ast module."""

    def parse_file(self, file_path: str, file_content: str) -> List[FunctionInfo]:
        try:
            clean_content = file_content.lstrip("\ufeff")
            tree = ast.parse(clean_content, filename=file_path)
            visitor = FunctionVisitor(file_path=file_path)
            visitor.visit(tree)
            return visitor.functions
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            # Gracefully handle syntax errors, null bytes, or pathological nesting in untrusted repos
            return []
        except Exception:
            return []
