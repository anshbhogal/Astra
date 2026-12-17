"""AST-driven Unit Test Synthesizer for ASTRA.

Generates executable pytest suites directly from FunctionContract schemas
with zero hardcoded application references and zero tautological assertions.
"""

from __future__ import annotations

import ast
import keyword
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from engine.analyzer.function_extractor import FunctionContract, ParameterSchema


MAX_ANNOTATION_CHARS = 2048
MAX_AST_DEPTH = 32
MAX_LITERAL_CHOICES = 64


@dataclass
class SynthesizeResult:
    """Result of contract/smoke unit test synthesis including skip telemetry."""

    code: str
    generated_count: int = 0
    skipped_count: int = 0
    skipped_reasons: List[Dict[str, str]] = field(default_factory=list)
    generation_scope: str = "contract_smoke"


class _UnsynthesizableTypeError(Exception):
    """Raised internally when a required parameter or return type cannot be synthesized."""


_SIMPLE_VALUE_MAP: Dict[str, Tuple[str, str]] = {
    "bool": ("True", "False"),
    "int": ("1", "0"),
    "float": ("1.5", "0.0"),
    "str": ("'sample_input'", "''"),
    "bytes": ("b'sample'", "b''"),
    "bytearray": ("bytearray(b'sample')", "bytearray()"),
    "list": ("['item_1']", "[]"),
    "dict": ("{'key': 'value'}", "{}"),
    "tuple": ("(1,)", "()"),
    "set": ("{1}", "set()"),
    "frozenset": ("frozenset({1})", "frozenset()"),
    "Any": ("'sample_input'", "'boundary'"),
    "object": ("'sample_input'", "'boundary'"),
    "None": ("None", "None"),
    "NoneType": ("None", "None"),
}

_STDLIB_VALUE_MAP: Dict[str, Tuple[str, str, str]] = {
    "datetime": (
        "datetime(2025, 1, 1, 12, 0, 0)",
        "datetime(2000, 1, 1, 0, 0, 0)",
        "from datetime import datetime",
    ),
    "date": (
        "date(2025, 1, 1)",
        "date(2000, 1, 1)",
        "from datetime import date",
    ),
    "UUID": (
        "UUID('00000000-0000-4000-8000-000000000001')",
        "UUID('00000000-0000-4000-8000-000000000000')",
        "from uuid import UUID",
    ),
    "Path": (
        "Path('sample_path')",
        "Path('.')",
        "from pathlib import Path",
    ),
    "Decimal": (
        "Decimal('1.5')",
        "Decimal('0')",
        "from decimal import Decimal",
    ),
}

_BUILTIN_RETURN_CLASSES: Dict[str, str] = {
    "bool": "bool",
    "int": "int",
    "float": "(int, float)",
    "str": "str",
    "bytes": "bytes",
    "bytearray": "bytearray",
    "list": "list",
    "List": "list",
    "dict": "dict",
    "Dict": "dict",
    "tuple": "tuple",
    "Tuple": "tuple",
    "set": "set",
    "Set": "set",
    "frozenset": "frozenset",
    "FrozenSet": "frozenset",
    "object": "object",
}

_STDLIB_RETURN_IMPORTS: Dict[str, str] = {
    "datetime": "from datetime import datetime",
    "date": "from datetime import date",
    "UUID": "from uuid import UUID",
    "Path": "from pathlib import Path",
    "Decimal": "from decimal import Decimal",
}


def _safe_identifier(raw: str, prefix: str = "fn") -> str:
    """Convert an arbitrary string into a safe non-keyword Python identifier."""
    cleaned = re.sub(r"[^0-9a-zA-Z_]", "_", raw or "")
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        cleaned = prefix
    if cleaned[0].isdigit() or keyword.iskeyword(cleaned):
        cleaned = f"{prefix}_{cleaned}"
    return cleaned


def _render_safe_literal(expr: ast.AST) -> str:
    """Render only constant scalar Literal choices safely via repr(), rejecting expressions/calls."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, (str, bytes, bool, int, float, type(None))):
        return repr(expr.value)
    if (
        isinstance(expr, ast.UnaryOp)
        and isinstance(expr.op, ast.USub)
        and isinstance(expr.operand, ast.Constant)
        and isinstance(expr.operand.value, (int, float))
        and not isinstance(expr.operand.value, bool)
    ):
        return repr(-expr.operand.value)
    raise _UnsynthesizableTypeError("Literal contains non-constant or unsafe expression")


def _parse_annotation_ast(annotation: Optional[str]) -> Optional[ast.AST]:
    """Parse a type annotation string (including quoted forward refs) via ast.parse(mode='eval') with depth/size caps."""
    if annotation is None:
        return None
    text = annotation.strip()
    if not text or len(text) > MAX_ANNOTATION_CHARS:
        return None
    # Unwrap outer string literals produced by quoted forward references like "'list[int]'"
    for _ in range(3):
        if len(text) > MAX_ANNOTATION_CHARS:
            return None
        try:
            expr = ast.parse(text, mode="eval").body
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return None
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            text = expr.value.strip()
            if not text:
                return None
            continue
        return expr
    return None


def _expr_name(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _is_none_node(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and node.value is None:
        return True
    return _expr_name(node) in ("None", "NoneType")


def _extract_union_members(node: ast.AST, _depth: int = 0) -> Optional[List[ast.AST]]:
    """Return flattened Union/Optional/X|Y members if node is a union annotation."""
    if _depth > MAX_AST_DEPTH:
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left = _extract_union_members(node.left, _depth + 1) or [node.left]
        right = _extract_union_members(node.right, _depth + 1) or [node.right]
        return (left + right)[:MAX_LITERAL_CHOICES]
    if isinstance(node, ast.Subscript):
        base = _expr_name(node.value)
        if base == "Optional":
            return [node.slice, ast.Constant(value=None)]
        if base == "Union":
            if isinstance(node.slice, ast.Tuple):
                return list(node.slice.elts)[:MAX_LITERAL_CHOICES]
            return [node.slice]
    return None


class UnitTestSynthesizer:
    """AST-based Python unit test generator with strict oracle and skip guarantees."""

    last_report: Optional[SynthesizeResult] = None

    @classmethod
    def synthesize_suite_with_report(
        cls,
        contracts: List[FunctionContract],
        module_name: str,
        repo_root: str,
        has_pytest_asyncio: bool = False,
    ) -> SynthesizeResult:
        """Synthesize a pytest unit suite and return structured code + skip telemetry."""
        extra_imports: Set[str] = set()
        needs_asyncio = False
        generated_blocks: List[str] = []
        skipped_reasons: List[Dict[str, str]] = []
        generated_count = 0

        # Map ClassName -> __init__ FunctionContract so methods can check constructor requirements
        init_contracts: Dict[str, FunctionContract] = {}
        for c in contracts:
            if c.qualified_name.endswith(".__init__") and "." in c.qualified_name:
                cls_name = c.qualified_name.rsplit(".", 1)[0]
                init_contracts[cls_name] = c

        used_test_names: Set[str] = set()

        for contract in contracts:
            if not contract.qualified_name:
                continue

            # Resolve method / class / standalone calling strategy.
            # FunctionExtractor sets is_method=True for class methods and unqualified names for functions;
            # manually constructed contracts (e.g. "utils.format_name") may use a module prefix with is_method=False.
            class_name: Optional[str] = None
            raw_fn_name = contract.qualified_name
            decs = set(contract.decorators or [])
            has_cls_dec = (
                contract.is_staticmethod
                or contract.is_classmethod
                or any(d in ("staticmethod", "classmethod") or d.endswith((".staticmethod", ".classmethod")) for d in decs)
            )
            if "." in contract.qualified_name:
                prefix, leaf = contract.qualified_name.rsplit(".", 1)
                file_stem = (contract.file_path or "").replace("\\", "/").rsplit("/", 1)[-1].replace(".py", "")
                if contract.is_method or has_cls_dec or (leaf in ("__init__", "__new__")) or (
                    prefix and prefix[0].isupper() and prefix not in (file_stem, module_name)
                ):
                    class_name, raw_fn_name = prefix, leaf
                else:
                    raw_fn_name = leaf

            # __init__ / __new__: synthesize instantiation test only if constructor params are synthesizable
            if raw_fn_name in ("__init__", "__new__"):
                if not class_name or not class_name.isidentifier() or keyword.iskeyword(class_name):
                    skipped_reasons.append(
                        {"function": contract.qualified_name, "reason": "invalid class identifier"}
                    )
                    continue
                try:
                    happy_init, boundary_init, init_imports = cls._synthesize_args(
                        contract.parameters, extra_imports
                    )
                except _UnsynthesizableTypeError as exc:
                    skipped_reasons.append(
                        {"function": contract.qualified_name, "reason": str(exc)}
                    )
                    continue
                extra_imports.update(init_imports)
                file_rel = (contract.file_path or "").replace("\\", "/")
                mod_parts = [p for p in file_rel.replace(".py", "").split("/") if p]
                init_target_mod = ".".join(mod_parts) if mod_parts else _safe_identifier(module_name, prefix="mod")
                if all(pt.isidentifier() and not keyword.iskeyword(pt) for pt in init_target_mod.split(".")):
                    init_import_stmt = f"from {init_target_mod} import {class_name}"
                else:
                    init_import_stmt = f"import importlib; _mod = importlib.import_module({module_name!r}); {class_name} = getattr(_mod, {class_name!r})"
                base_label = _safe_identifier(f"{module_name}_{class_name}_init", prefix="fn")
                happy_test_name = cls._unique_test_name(f"test_{base_label}_happy_path", used_test_names)
                generated_blocks.extend(
                    [
                        f"# Instantiation Contract Test: {contract.qualified_name}",
                        f"def {happy_test_name}():",
                        f"    {init_import_stmt}",
                        f"    instance = {class_name}({', '.join(happy_init)})",
                        f"    assert isinstance(instance, {class_name})",
                        "",
                    ]
                )
                generated_count += 1
                continue

            # Validate callable identifier names early
            if not raw_fn_name.isidentifier() or keyword.iskeyword(raw_fn_name):
                skipped_reasons.append(
                    {
                        "function": contract.qualified_name,
                        "reason": f"non-synthesizable identifier '{raw_fn_name}'",
                    }
                )
                continue
            if class_name and (not class_name.isidentifier() or keyword.iskeyword(class_name)):
                skipped_reasons.append(
                    {
                        "function": contract.qualified_name,
                        "reason": f"non-synthesizable class identifier '{class_name}'",
                    }
                )
                continue

            # Determine decorators / method dispatch form
            is_static = contract.is_staticmethod or any(
                d == "staticmethod" or d.endswith(".staticmethod") for d in decs
            )
            is_cls_method = contract.is_classmethod or any(
                d == "classmethod" or d.endswith(".classmethod") for d in decs
            )
            is_method = class_name is not None

            # Synthesize return oracles first (skip if tautological fallback would be needed)
            try:
                oracles, oracle_imports = cls._synthesize_return_oracles(contract.return_schema)
            except _UnsynthesizableTypeError as exc:
                skipped_reasons.append(
                    {"function": contract.qualified_name, "reason": str(exc)}
                )
                continue

            # Determine call target expression + parameter synthesis
            try:
                happy_args, boundary_args, arg_imports = cls._synthesize_args(
                    contract.parameters, extra_imports
                )
            except _UnsynthesizableTypeError as exc:
                skipped_reasons.append(
                    {"function": contract.qualified_name, "reason": str(exc)}
                )
                continue

            import_symbol = class_name if (is_method and class_name) else raw_fn_name
            call_target_happy = raw_fn_name
            call_target_boundary = raw_fn_name

            init_imports_needed: Set[str] = set()
            if is_method and class_name:
                if is_static or is_cls_method:
                    call_target_happy = f"{class_name}.{raw_fn_name}"
                    call_target_boundary = f"{class_name}.{raw_fn_name}"
                else:
                    init_contract = init_contracts.get(class_name)
                    if init_contract is not None:
                        try:
                            init_happy, init_boundary, init_imports_needed = cls._synthesize_args(
                                init_contract.parameters, extra_imports
                            )
                        except _UnsynthesizableTypeError as exc:
                            skipped_reasons.append(
                                {
                                    "function": contract.qualified_name,
                                    "reason": f"class __init__ unsynthesizable: {exc}",
                                }
                            )
                            continue
                        call_target_happy = f"{class_name}({', '.join(init_happy)}).{raw_fn_name}"
                        call_target_boundary = f"{class_name}({', '.join(init_boundary)}).{raw_fn_name}"
                    else:
                        call_target_happy = f"{class_name}().{raw_fn_name}"
                        call_target_boundary = f"{class_name}().{raw_fn_name}"

            extra_imports.update(oracle_imports)
            extra_imports.update(arg_imports)
            extra_imports.update(init_imports_needed)

            # Determine relative file import path
            file_rel = (contract.file_path or "").replace("\\", "/")
            mod_path_parts = [p for p in file_rel.replace(".py", "").split("/") if p]
            target_module = ".".join(mod_path_parts) if mod_path_parts else _safe_identifier(module_name, prefix="mod")
            if not all(part.isidentifier() and not keyword.iskeyword(part) for part in target_module.split(".")):
                target_module = None
                extra_imports.add("import importlib.util")

            base_label = _safe_identifier(f"{module_name}_{contract.qualified_name}", prefix="fn")
            happy_test_name = cls._unique_test_name(f"test_{base_label}_happy_path", used_test_names)

            def _emit_import_line() -> str:
                if target_module is not None:
                    return f"from {target_module} import {import_symbol}"
                return f"import importlib; _mod = importlib.import_module({module_name!r}); {import_symbol} = getattr(_mod, {import_symbol!r})"

            import_stmt = _emit_import_line()

            if contract.is_async and has_pytest_asyncio:
                async_dec = "@pytest.mark.asyncio\n"
                def_prefix = "async def"
                call_prefix = "await "
                call_suffix = ""
            elif contract.is_async:
                needs_asyncio = True
                async_dec = ""
                def_prefix = "def"
                call_prefix = "asyncio.run("
                call_suffix = ")"
            else:
                async_dec = ""
                def_prefix = "def"
                call_prefix = ""
                call_suffix = ""

            generated_blocks.append(f"# Invariant Test: {contract.qualified_name}")
            if async_dec:
                generated_blocks.append(async_dec.rstrip("\n"))
            generated_blocks.append(f"{def_prefix} {happy_test_name}():")
            generated_blocks.append(f"    {import_stmt}")
            generated_blocks.append(
                f"    res = {call_prefix}{call_target_happy}({', '.join(happy_args)}){call_suffix}"
            )
            for oracle in oracles:
                generated_blocks.append(f"    {oracle}")
            generated_blocks.append("")
            generated_count += 1

            # Emit distinct boundary case if contract has parameters and boundary differs or tests edge inputs
            if contract.parameters:
                boundary_test_name = cls._unique_test_name(
                    f"test_{base_label}_boundary_cases", used_test_names
                )
                generated_blocks.append(f"# Boundary Edge Case Test: {contract.qualified_name}")
                if async_dec:
                    generated_blocks.append(async_dec.rstrip("\n"))
                generated_blocks.append(f"{def_prefix} {boundary_test_name}():")
                generated_blocks.append(f"    {import_stmt}")
                generated_blocks.append(
                    f"    res = {call_prefix}{call_target_boundary}({', '.join(boundary_args)}){call_suffix}"
                )
                for oracle in oracles:
                    generated_blocks.append(f"    {oracle}")
                generated_blocks.append("")
                generated_count += 1

        header_lines = [
            f'"""Autonomous Spec-Grounded Unit Tests for module `{module_name}`.',
            f'Generated deterministically from AST FunctionContracts.',
            f'"""',
            "import sys",
            "from pathlib import Path",
            "import pytest",
        ]
        if needs_asyncio:
            header_lines.append("import asyncio")
        for imp in sorted(extra_imports):
            if imp not in header_lines:
                header_lines.append(imp)

        header_lines.extend(
            [
                "",
                f"REPO_ROOT = Path({repo_root!r})",
                "if str(REPO_ROOT) not in sys.path:",
                "    sys.path.insert(0, str(REPO_ROOT))",
                "",
            ]
        )

        # If every contract was skipped, emit valid module docstring/imports only (valid Python AST, 0 generated tests)
        full_code = "\n".join(header_lines + generated_blocks)
        result = SynthesizeResult(
            code=full_code,
            generated_count=generated_count,
            skipped_count=len(skipped_reasons),
            skipped_reasons=skipped_reasons,
        )
        cls.last_report = result
        return result

    @classmethod
    def synthesize_suite_for_contracts(
        cls,
        contracts: List[FunctionContract],
        module_name: str,
        repo_root: str,
        has_pytest_asyncio: bool = False,
    ) -> str:
        """Backward-compatible wrapper returning generated pytest source code."""
        return cls.synthesize_suite_with_report(
            contracts=contracts,
            module_name=module_name,
            repo_root=repo_root,
            has_pytest_asyncio=has_pytest_asyncio,
        ).code

    @staticmethod
    def _unique_test_name(candidate: str, seen: Set[str]) -> str:
        name = candidate
        idx = 2
        while name in seen:
            name = f"{candidate}_{idx}"
            idx += 1
        seen.add(name)
        return name

    @classmethod
    def _synthesize_args(
        cls,
        parameters: List[ParameterSchema],
        existing_imports: Set[str],
    ) -> Tuple[List[str], List[str], Set[str]]:
        happy_args: List[str] = []
        boundary_args: List[str] = []
        needed_imports: Set[str] = set()

        for p in parameters:
            kind = getattr(p, "kind", "positional")
            if kind in ("var_positional", "var_keyword") or p.name.startswith("*"):
                continue

            try:
                happy_val, happy_imp = cls._synthesize_annotation_value(p.type_annotation, boundary=False)
                boundary_val, boundary_imp = cls._synthesize_annotation_value(p.type_annotation, boundary=True)
            except _UnsynthesizableTypeError:
                if p.has_default and p.default_value is not None:
                    # Omit optional params with unsynthesizable annotations so the function's own default is used
                    continue
                raise _UnsynthesizableTypeError(
                    f"unsynthesizable required parameter '{p.name}: {p.type_annotation or 'Any'}'"
                )

            needed_imports.update(happy_imp)
            needed_imports.update(boundary_imp)

            if kind in ("kwonly", "keyword_only"):
                happy_args.append(f"{p.name}={happy_val}")
                boundary_args.append(f"{p.name}={boundary_val}")
            else:
                happy_args.append(happy_val)
                boundary_args.append(boundary_val)

        return happy_args, boundary_args, needed_imports

    @classmethod
    def _synthesize_annotation_value(
        cls,
        annotation: Optional[str],
        boundary: bool = False,
    ) -> Tuple[str, Set[str]]:
        """Recursively synthesize a valid Python literal/constructor expression for annotation."""
        if not annotation or not annotation.strip():
            return ("'sample_input'", set()) if not boundary else ("''", set())

        node = _parse_annotation_ast(annotation)
        if node is None:
            raise _UnsynthesizableTypeError(f"unparseable type annotation '{annotation}'")
        return cls._synthesize_from_ast(node, boundary=boundary)

    @classmethod
    def _synthesize_from_ast(cls, node: ast.AST, boundary: bool = False, _depth: int = 0) -> Tuple[str, Set[str]]:
        if _depth > MAX_AST_DEPTH:
            raise _UnsynthesizableTypeError(f"annotation nesting exceeds MAX_AST_DEPTH ({MAX_AST_DEPTH})")

        imports: Set[str] = set()

        if _is_none_node(node):
            return "None", imports

        # 1. Union / Optional / PEP 604 X | Y (outer container before inner)
        union_members = _extract_union_members(node)
        if union_members is not None:
            non_none = [m for m in union_members if not _is_none_node(m)]
            has_none = len(non_none) < len(union_members)
            if boundary and has_none:
                return "None", imports
            for member in non_none[:MAX_LITERAL_CHOICES]:
                try:
                    return cls._synthesize_from_ast(member, boundary=boundary, _depth=_depth + 1)
                except _UnsynthesizableTypeError:
                    continue
            if has_none:
                return "None", imports
            raise _UnsynthesizableTypeError("unsynthesizable union annotation")

        # 2. Parameterized generic subscripts (outer container matched first!)
        if isinstance(node, ast.Subscript):
            outer = _expr_name(node.value) or ""
            sl = node.slice

            if outer == "Literal":
                elts = list(sl.elts) if isinstance(sl, ast.Tuple) else [sl]
                if not elts:
                    raise _UnsynthesizableTypeError("empty Literal annotation")
                capped = elts[:MAX_LITERAL_CHOICES]
                chosen = capped[-1] if (boundary and len(capped) > 1) else capped[0]
                return _render_safe_literal(chosen), imports

            if outer in ("list", "List", "Sequence", "Iterable", "Collection"):
                if boundary:
                    return "[]", imports
                inner_expr, inner_imp = cls._synthesize_from_ast(sl, boundary=False, _depth=_depth + 1)
                return f"[{inner_expr}]", inner_imp

            if outer in ("set", "Set", "frozenset", "FrozenSet"):
                if boundary:
                    return ("frozenset()" if outer in ("frozenset", "FrozenSet") else "set()"), imports
                inner_expr, inner_imp = cls._synthesize_from_ast(sl, boundary=False, _depth=_depth + 1)
                if outer in ("frozenset", "FrozenSet"):
                    return f"frozenset({{{inner_expr}}})", inner_imp
                return f"{{{inner_expr}}}", inner_imp

            if outer in ("dict", "Dict", "Mapping", "MutableMapping"):
                if isinstance(sl, ast.Tuple) and len(sl.elts) == 2:
                    if boundary:
                        return "{}", imports
                    k_expr, k_imp = cls._synthesize_from_ast(sl.elts[0], boundary=False, _depth=_depth + 1)
                    v_expr, v_imp = cls._synthesize_from_ast(sl.elts[1], boundary=False, _depth=_depth + 1)
                    return f"{{{k_expr}: {v_expr}}}", (k_imp | v_imp)
                return ("{}" if boundary else "{'key': 'value'}"), imports

            if outer in ("tuple", "Tuple"):
                if isinstance(sl, ast.Tuple):
                    elts = list(sl.elts)
                    if len(elts) == 2 and isinstance(elts[1], ast.Constant) and elts[1].value is Ellipsis:
                        if boundary:
                            return "()", imports
                        elem_expr, elem_imp = cls._synthesize_from_ast(elts[0], boundary=False, _depth=_depth + 1)
                        return f"({elem_expr},)", elem_imp
                    rendered: List[str] = []
                    for elt in elts[:MAX_LITERAL_CHOICES]:
                        e_expr, e_imp = cls._synthesize_from_ast(elt, boundary=boundary, _depth=_depth + 1)
                        rendered.append(e_expr)
                        imports.update(e_imp)
                    suffix = "," if len(rendered) == 1 else ""
                    return f"({', '.join(rendered)}{suffix})", imports
                elem_expr, elem_imp = cls._synthesize_from_ast(sl, boundary=boundary, _depth=_depth + 1)
                return f"({elem_expr},)", elem_imp

            if outer in ("Annotated",):
                if isinstance(sl, ast.Tuple) and sl.elts:
                    return cls._synthesize_from_ast(sl.elts[0], boundary=boundary, _depth=_depth + 1)

            raise _UnsynthesizableTypeError(f"unsupported generic container '{outer}'")

        # 3. Bare identifier / dotted stdlib type (bool checked before int explicitly)
        name = _expr_name(node)
        if name == "bool":
            val_pair = _SIMPLE_VALUE_MAP["bool"]
            return (val_pair[1] if boundary else val_pair[0]), imports

        if name in _SIMPLE_VALUE_MAP:
            val_pair = _SIMPLE_VALUE_MAP[name]
            return (val_pair[1] if boundary else val_pair[0]), imports

        if name in _STDLIB_VALUE_MAP:
            happy_v, bound_v, imp = _STDLIB_VALUE_MAP[name]
            return (bound_v if boundary else happy_v), {imp}

        raise _UnsynthesizableTypeError(f"unknown or custom parameter type '{ast.unparse(node)}'")

    @classmethod
    def _synthesize_return_oracles(cls, return_schema: Optional[str]) -> Tuple[List[str], Set[str]]:
        """Derive strict non-tautological assertions from return annotation, or raise _UnsynthesizableTypeError."""
        if not return_schema or return_schema.strip() in ("", "Any", "object"):
            raise _UnsynthesizableTypeError("missing or Any return annotation (skipping instead of tautological oracle)")

        node = _parse_annotation_ast(return_schema)
        if node is None:
            raise _UnsynthesizableTypeError(f"unparseable return annotation '{return_schema}'")

        imports: Set[str] = set()

        # Union / Optional / X | None return checks
        union_members = _extract_union_members(node)
        if union_members is not None:
            non_none = [m for m in union_members if not _is_none_node(m)]
            has_none = len(non_none) < len(union_members)
            if not non_none:
                return ["assert res is None"], imports
            type_names: List[str] = []
            for m in non_none:
                t_name, t_imp = cls._resolve_isinstance_target(m)
                type_names.append(t_name)
                imports.update(t_imp)
            uniq_types = list(dict.fromkeys(type_names))
            tuple_expr = uniq_types[0] if len(uniq_types) == 1 else f"({', '.join(uniq_types)})"
            if has_none:
                return [f"assert res is None or isinstance(res, {tuple_expr})"], imports
            return [f"assert isinstance(res, {tuple_expr})"], imports

        if _is_none_node(node):
            return ["assert res is None"], imports

        # Literal return values
        if isinstance(node, ast.Subscript) and _expr_name(node.value) == "Literal":
            elts = list(node.slice.elts) if isinstance(node.slice, ast.Tuple) else [node.slice]
            if not elts:
                raise _UnsynthesizableTypeError("empty Literal return annotation")
            vals = ", ".join(_render_safe_literal(e) for e in elts[:MAX_LITERAL_CHOICES])
            return [f"assert res in ({vals},)"], imports

        target_cls, t_imports = cls._resolve_isinstance_target(node)
        imports.update(t_imports)
        return [f"assert isinstance(res, {target_cls})"], imports

    @classmethod
    def _resolve_isinstance_target(cls, node: ast.AST) -> Tuple[str, Set[str]]:
        """Map a return AST type node to a valid runtime class name for isinstance(res, T)."""
        if isinstance(node, ast.Subscript):
            outer = _expr_name(node.value) or ""
            if outer == "Annotated" and isinstance(node.slice, ast.Tuple) and node.slice.elts:
                return cls._resolve_isinstance_target(node.slice.elts[0])
            if outer in _BUILTIN_RETURN_CLASSES:
                return _BUILTIN_RETURN_CLASSES[outer], set()
            if outer in ("Sequence", "Iterable", "Collection"):
                return "(list, tuple)", set()
            if outer in ("Mapping", "MutableMapping"):
                return "dict", set()
            raise _UnsynthesizableTypeError(f"unsupported return container '{outer}' for runtime isinstance oracle")

        name = _expr_name(node)
        if name == "bool":
            return "bool", set()
        if name in _BUILTIN_RETURN_CLASSES:
            return _BUILTIN_RETURN_CLASSES[name], set()
        if name in _STDLIB_RETURN_IMPORTS:
            return name, {_STDLIB_RETURN_IMPORTS[name]}

        raise _UnsynthesizableTypeError(f"unverifiable custom/unknown return type '{ast.unparse(node)}'")
