"""Project Knowledge Graph builder for ASTRA (Schema v2.0)."""

import ast
import logging
from typing import Any, Dict, List, Optional, Tuple

import networkx as nx

from engine.analyzer.models.endpoint import APIEndpoint
from engine.analyzer.models.function import FunctionInfo
from engine.analyzer.models.source_file import SourceFile
from engine.analyzer.path_utils import normalize_path_key, safe_read_text

logger = logging.getLogger(__name__)

GRAPH_SCHEMA_VERSION = "2.0"


class ProjectKnowledgeGraph:
    """Builds a Directed Property Graph representing Project -> Module -> Function / Endpoint."""

    def __init__(self, repo_name: str = "astra-project"):
        self.repo_name = repo_name
        self.graph = nx.DiGraph()
        self._ambiguous_calls: int = 0
        self._ambiguous_call_details: List[Dict[str, Any]] = []

    def build(
        self,
        source_files: List[SourceFile],
        functions: List[FunctionInfo],
        endpoints: List[APIEndpoint],
    ) -> Dict[str, Any]:
        return self.build_graph(self.repo_name, source_files, functions, endpoints)

    def build_graph(
        self,
        project_name: str,
        source_files: List[SourceFile],
        functions: List[FunctionInfo],
        endpoints: List[APIEndpoint],
    ) -> Dict[str, Any]:
        self.graph.clear()
        self._ambiguous_calls = 0
        self._ambiguous_call_details = []

        # 1. Project Root Node
        project_node_id = f"project:{project_name}"
        self.graph.add_node(
            project_node_id,
            type="PROJECT",
            label=project_name,
            properties={"name": project_name},
        )

        # 2. Source File (Module) Nodes & normalized path lookup tables
        path_to_module_id: Dict[str, str] = {}
        path_to_rel: Dict[str, str] = {}
        rel_to_source_path: Dict[str, str] = {}
        py_module_to_rel: Dict[str, str] = {}

        for sf in source_files:
            rel_posix = (sf.relative_path or str(sf.path) or "").replace("\\", "/").lstrip("./")
            file_node_id = f"module:{rel_posix}"
            self.graph.add_node(
                file_node_id,
                type="MODULE",
                label=rel_posix,
                properties={
                    "language": sf.language,
                    "lines": sf.line_count,
                    "file_path": rel_posix,
                },
            )
            self.graph.add_edge(project_node_id, file_node_id, relationship="CONTAINS", confidence=1.0)

            for raw_key in (sf.relative_path, str(sf.path) if sf.path else ""):
                if raw_key:
                    nk = normalize_path_key(raw_key)
                    path_to_module_id[nk] = file_node_id
                    path_to_rel[nk] = rel_posix

            if sf.path:
                rel_to_source_path[rel_posix] = str(sf.path)
            if rel_posix.endswith(".py"):
                mod = rel_posix[:-3].replace("/", ".")
                if mod.endswith(".__init__"):
                    mod = mod[: -len(".__init__")]
                if mod:
                    py_module_to_rel[mod] = rel_posix

        def _rel_path_for(raw_fp: Optional[str]) -> str:
            if not raw_fp:
                return ""
            nk = normalize_path_key(raw_fp)
            if nk in path_to_rel:
                return path_to_rel[nk]
            return raw_fp.replace("\\", "/").lstrip("./")

        # Parse per-module Python import map for tier-2 call resolution
        imports_by_rel: Dict[str, Dict[str, Tuple[str, Optional[str]]]] = {}
        for rel_posix, disk_path in rel_to_source_path.items():
            if not rel_posix.endswith(".py"):
                continue
            src_text = safe_read_text(disk_path, max_bytes=1_000_000, strip_bom=True)
            if not src_text:
                continue
            try:
                tree = ast.parse(src_text)
            except Exception:
                continue

            imps: Dict[str, Tuple[str, Optional[str]]] = {}
            pkg_parts = rel_posix.split("/")[:-1]
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name in py_module_to_rel:
                            imps[alias.asname or alias.name.split(".")[0]] = (
                                py_module_to_rel[alias.name],
                                None,
                            )
                elif isinstance(node, ast.ImportFrom):
                    mod_name = node.module or ""
                    if node.level and node.level > 0:
                        up = node.level - 1
                        base_parts = pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
                        full_mod = ".".join(base_parts + ([mod_name] if mod_name else []))
                    else:
                        full_mod = mod_name
                    target_rel = py_module_to_rel.get(full_mod)
                    for alias in node.names:
                        local_name = alias.asname or alias.name
                        if target_rel:
                            imps[local_name] = (target_rel, alias.name)
                        elif full_mod:
                            sub_mod = f"{full_mod}.{alias.name}"
                            if sub_mod in py_module_to_rel:
                                imps[local_name] = (py_module_to_rel[sub_mod], None)
            imports_by_rel[rel_posix] = imps

        # 3. Function Nodes (strictly repo-relative node IDs & properties.file_path)
        by_mod_and_qname: Dict[Tuple[str, str], str] = {}
        by_mod_and_name: Dict[Tuple[str, str], List[str]] = {}
        global_by_qname: Dict[str, List[str]] = {}
        global_by_name: Dict[str, List[str]] = {}
        func_module_map: Dict[str, str] = {}
        func_rel_map: Dict[str, str] = {}
        func_node_ids: List[str] = []

        for fn in functions:
            rel_fp = _rel_path_for(fn.file_path)
            func_node_id = f"func:{rel_fp}:{fn.qualified_name}"
            func_node_ids.append(func_node_id)
            func_rel_map[func_node_id] = rel_fp

            by_mod_and_qname[(rel_fp, fn.qualified_name)] = func_node_id
            by_mod_and_name.setdefault((rel_fp, fn.name), []).append(func_node_id)
            global_by_qname.setdefault(fn.qualified_name, []).append(func_node_id)
            global_by_name.setdefault(fn.name, []).append(func_node_id)

            self.graph.add_node(
                func_node_id,
                type="FUNCTION",
                label=fn.name,
                properties={
                    "qualified_name": fn.qualified_name,
                    "file_path": rel_fp,
                    "line_number": fn.line_number,
                    "is_async": fn.is_async,
                },
            )

            module_node_id = path_to_module_id.get(normalize_path_key(fn.file_path)) if fn.file_path else None
            if not module_node_id and rel_fp:
                module_node_id = path_to_module_id.get(normalize_path_key(rel_fp))
            if module_node_id and self.graph.has_node(module_node_id):
                self.graph.add_edge(module_node_id, func_node_id, relationship="DEFINES", confidence=1.0)
                func_module_map[func_node_id] = module_node_id

        # 4. Internal Function Call Edges (4-tier deterministic priority, never guess on ambiguity)
        def _resolve_call(
            src_rel: str,
            src_class: Optional[str],
            called_expr: str,
        ) -> Tuple[Optional[str], bool]:
            """Return (target_func_id, is_ambiguous)."""
            # Handle dotted expressions emitted by FunctionVisitor ("self.step", "cls.step", "mod.fn")
            if "." in called_expr:
                recv, attr = called_expr.split(".", 1)
                if recv in ("self", "cls"):
                    if src_class:
                        target = by_mod_and_qname.get((src_rel, f"{src_class}.{attr}"))
                        if target:
                            return target, False
                    return None, False

                imp = imports_by_rel.get(src_rel, {}).get(recv)
                if imp:
                    t_rel, t_sym = imp
                    if t_sym is None:
                        target = by_mod_and_qname.get((t_rel, attr))
                        if target:
                            return target, False
                        cands = by_mod_and_name.get((t_rel, attr), [])
                        if len(cands) == 1:
                            return cands[0], False
                        if len(cands) > 1:
                            return None, True
                    else:
                        target = by_mod_and_qname.get((t_rel, f"{t_sym}.{attr}"))
                        if target:
                            return target, False
                # Fallback for unimported attr call: only unique Class.attr within same module or global qname
                same_mod_q = by_mod_and_qname.get((src_rel, called_expr))
                if same_mod_q:
                    return same_mod_q, False
                return None, False

            # Bare identifier `called_expr`
            # Tier 1: Same-module definition (prefer direct class method if ambiguous within module)
            if (src_rel, called_expr) in by_mod_and_qname:
                return by_mod_and_qname[(src_rel, called_expr)], False
            if src_class and (src_rel, f"{src_class}.{called_expr}") in by_mod_and_qname:
                return by_mod_and_qname[(src_rel, f"{src_class}.{called_expr}")], False
            local_cands = by_mod_and_name.get((src_rel, called_expr), [])
            if len(local_cands) == 1:
                return local_cands[0], False
            if len(local_cands) > 1:
                return None, True

            # Tier 2: Explicit import map from source module
            imp = imports_by_rel.get(src_rel, {}).get(called_expr)
            if imp:
                t_rel, t_sym = imp
                lookup_name = t_sym or called_expr
                target = by_mod_and_qname.get((t_rel, lookup_name))
                if target:
                    return target, False
                imp_cands = by_mod_and_name.get((t_rel, lookup_name), [])
                if len(imp_cands) == 1:
                    return imp_cands[0], False
                if len(imp_cands) > 1:
                    return None, True

            # Tier 3 (legacy unprefixed `self.` calls like synthetic Test FunctionInfo): check enclosing class
            if src_class:
                cls_target = by_mod_and_qname.get((src_rel, f"{src_class}.{called_expr}"))
                if cls_target:
                    return cls_target, False

            # Tier 4: Unique global name (emit NO edge and count if >1 candidates exist)
            global_cands = global_by_qname.get(called_expr) or global_by_name.get(called_expr) or []
            if len(global_cands) == 1:
                return global_cands[0], False
            if len(global_cands) > 1:
                return None, True

            return None, False

        for fn, source_func_id in zip(functions, func_node_ids):
            src_rel = func_rel_map[source_func_id]
            src_class = fn.qualified_name.rsplit(".", 1)[0] if "." in fn.qualified_name else None
            source_module_id = func_module_map.get(source_func_id)

            for called_expr in fn.called_functions:
                target_func_id, is_ambig = _resolve_call(src_rel, src_class, called_expr)
                if is_ambig:
                    self._ambiguous_calls += 1
                    if len(self._ambiguous_call_details) < 100:
                        self._ambiguous_call_details.append(
                            {
                                "source": source_func_id,
                                "callee": called_expr,
                                "reason": "ambiguous_multiple_definitions",
                            }
                        )
                    continue
                if target_func_id and source_func_id != target_func_id:
                    self.graph.add_edge(source_func_id, target_func_id, relationship="CALLS", confidence=0.90)
                    target_module_id = func_module_map.get(target_func_id)
                    if source_module_id and target_module_id and source_module_id != target_module_id:
                        self.graph.add_edge(
                            source_module_id, target_module_id, relationship="DEPENDS_ON", confidence=0.85
                        )

        # 5. Endpoint Nodes & HANDLED_BY Edges
        for ep in endpoints:
            ep_rel = _rel_path_for(ep.file_path)
            ep_node_id = f"endpoint:{ep.method}:{ep.path}"
            self.graph.add_node(
                ep_node_id,
                type="ENDPOINT",
                label=f"{ep.method} {ep.path}",
                properties={
                    "method": ep.method,
                    "path": ep.path,
                    "framework": ep.framework,
                    "confidence": ep.confidence,
                    "file_path": ep_rel,
                },
            )

            target_func_id: Optional[str] = None
            if ep_rel:
                if ep.qualified_function_name:
                    target_func_id = by_mod_and_qname.get((ep_rel, ep.qualified_function_name))
                if not target_func_id:
                    target_func_id = by_mod_and_qname.get((ep_rel, ep.function_name))
            if not target_func_id:
                q_cands = global_by_qname.get(ep.qualified_function_name or "", [])
                n_cands = global_by_name.get(ep.function_name, [])
                if len(q_cands) == 1:
                    target_func_id = q_cands[0]
                elif len(n_cands) == 1:
                    target_func_id = n_cands[0]

            if target_func_id:
                self.graph.add_edge(ep_node_id, target_func_id, relationship="HANDLED_BY", confidence=ep.confidence)

            if ep.file_path:
                ep_mod_id = path_to_module_id.get(normalize_path_key(ep.file_path))
                if not ep_mod_id and ep_rel:
                    ep_mod_id = path_to_module_id.get(normalize_path_key(ep_rel))
                if ep_mod_id and self.graph.has_node(ep_mod_id):
                    self.graph.add_edge(ep_mod_id, ep_node_id, relationship="EXPOSES", confidence=ep.confidence)

        return self.export_json()

    def export_json(self) -> Dict[str, Any]:
        """Export graph into serializable JSON payload with Schema v2.0 metadata."""
        nodes = []
        for node_id, data in self.graph.nodes(data=True):
            nodes.append(
                {
                    "id": node_id,
                    "type": data.get("type", "UNKNOWN"),
                    "label": data.get("label", node_id),
                    "properties": data.get("properties", {}),
                }
            )

        edges = []
        for u, v, data in self.graph.edges(data=True):
            edges.append(
                {
                    "source": u,
                    "target": v,
                    "relationship": data.get("relationship", "RELATED_TO"),
                    "confidence": data.get("confidence", 1.0),
                }
            )

        stats: Dict[str, Any] = {
            "node_count": len(nodes),
            "edge_count": len(edges),
            "ambiguous_calls": self._ambiguous_calls,
        }
        if self._ambiguous_call_details:
            stats["ambiguous_call_details"] = self._ambiguous_call_details

        return {
            "graph_schema_version": GRAPH_SCHEMA_VERSION,
            "nodes": nodes,
            "edges": edges,
            "stats": stats,
        }

    def to_dict(self) -> Dict[str, Any]:
        """Alias for export_json for consistent dict serialization."""
        return self.export_json()
