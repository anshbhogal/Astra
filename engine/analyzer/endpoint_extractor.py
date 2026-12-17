import ast
import logging
import posixpath
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from engine.analyzer.models.endpoint import APIEndpoint, APIParameter
from engine.analyzer.models.function import FunctionInfo
from engine.analyzer.path_utils import normalize_path_key, safe_read_text

logger = logging.getLogger(__name__)

MAX_ROUTE_SCAN_BYTES = 1_000_000
DEFAULT_TRUSTED_ROUTERS = frozenset({"app", "router"})

PYTHON_ROUTER_ASSIGN_REGEX = re.compile(
    r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)(?:\s*:\s*[^=]+)?\s*=\s*"
    r"(?:fastapi\.|flask\.)?(?:FastAPI|APIRouter|Flask|Blueprint)\(",
    re.MULTILINE,
)
NODE_ROUTER_ASSIGN_REGEX = re.compile(
    r"(?:const|let|var)\s+([a-zA-Z_$][a-zA-Z0-9_$]*)\s*=\s*"
    r"(?:(?:express\.)?Router|express|[a-zA-Z_$][a-zA-Z0-9_$]*\.Router)\(",
    re.MULTILINE,
)


class EndpointExtractor:
    """Extracts and normalizes REST API endpoints and parameter schemas from AST parsed function metadata."""

    # Match NestJS controller & route decorators strictly case-sensitively
    NESTJS_CONTROLLER_PATTERN = re.compile(
        r"@Controller\(\s*(?:[\"']([^\"']*)[\"'])?\s*\)"
    )
    NESTJS_ROUTE_PATTERN = re.compile(
        r"@(Get|Post|Put|Delete|Patch|Options|Head)\(\s*(?:[\"']([^\"']*)[\"'])?\s*\)"
    )

    # Match FastAPI / Express / Flask 2+ route decorators: @router_var.get("/path", ...)
    VERB_ROUTE_PATTERN = re.compile(
        r"@([a-zA-Z_$][a-zA-Z0-9_$]*)\.(get|post|put|delete|patch|options|head)\(\s*[\"']([^\"']*)[\"']",
        re.IGNORECASE,
    )

    # Match Flask .route("/path", methods=["GET", "POST"]) decorators
    FLASK_ROUTE_PATTERN = re.compile(
        r"@([a-zA-Z_$][a-zA-Z0-9_$]*)\.route\(\s*[\"']([^\"']*)[\"'](?:.*methods\s*=\s*\[([^\]]+)\])?",
        re.IGNORECASE,
    )

    # Match Django URL pattern declarations: path('path/', views.func), re_path(...)
    DJANGO_PATH_PATTERN = re.compile(
        r"(?:path|re_path)\(\s*['\"]([^'\"]*)['\"]\s*,\s*([a-zA-Z0-9_\.]+)",
        re.IGNORECASE,
    )

    def __init__(self) -> None:
        self.skipped_unparseable_controllers: int = 0

    @staticmethod
    def _build_router_resolution(
        source_files: Optional[List[Any]],
    ) -> Tuple[Dict[str, Set[str]], Dict[Tuple[str, str], List[Tuple[str, bool]]]]:
        trusted_map: Dict[str, Set[str]] = {}
        prefix_map: Dict[Tuple[str, str], List[Tuple[str, bool]]] = {}
        if not source_files:
            return trusted_map, prefix_map

        canon_contents: Dict[str, str] = {}
        canon_aliases: Dict[str, List[str]] = {}
        py_module_to_canon: Dict[str, str] = {}
        rel_to_canon: Dict[str, str] = {}

        for sf in source_files:
            raw_path = getattr(sf, "path", "")
            rel_path = getattr(sf, "relative_path", "") or raw_path
            content = safe_read_text(raw_path, max_bytes=MAX_ROUTE_SCAN_BYTES, strip_bom=True)
            if content is None:
                continue
            rel_norm = rel_path.replace("\\", "/").lstrip("./")
            canon_contents[rel_norm] = content
            aliases = [normalize_path_key(k) for k in (raw_path, rel_path) if k]
            canon_aliases[rel_norm] = aliases
            rel_to_canon[rel_norm] = rel_norm

            detected: Set[str] = set(PYTHON_ROUTER_ASSIGN_REGEX.findall(content))
            detected.update(NODE_ROUTER_ASSIGN_REGEX.findall(content))
            for k in aliases:
                trusted_map[k] = detected | set(DEFAULT_TRUSTED_ROUTERS)

            if rel_norm.endswith(".py"):
                mod = rel_norm[:-3].replace("/", ".")
                if mod.endswith(".__init__"):
                    mod = mod[: -len(".__init__")]
                if mod:
                    py_module_to_canon[mod] = rel_norm

        own_prefix: Dict[Tuple[str, str], str] = {}
        unresolved_nodes: Set[Tuple[str, str]] = set()
        mount_parents: Dict[Tuple[str, str], List[Tuple[Tuple[str, str], str, bool]]] = {}

        py_imports: Dict[str, Dict[str, Tuple[str, Optional[str]]]] = {}
        for rel_norm, content in canon_contents.items():
            if not rel_norm.endswith(".py"):
                continue
            try:
                tree = ast.parse(content)
            except Exception:
                continue

            imports_here: Dict[str, Tuple[str, Optional[str]]] = {}
            pkg_parts = rel_norm.split("/")[:-1]
            for stmt in ast.walk(tree):
                if isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        if alias.name in py_module_to_canon:
                            imports_here[alias.asname or alias.name.split(".")[0]] = (
                                py_module_to_canon[alias.name],
                                None,
                            )
                elif isinstance(stmt, ast.ImportFrom):
                    mod_name = stmt.module or ""
                    if stmt.level and stmt.level > 0:
                        up = stmt.level - 1
                        base_parts = pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
                        full_mod = ".".join(base_parts + ([mod_name] if mod_name else []))
                    else:
                        full_mod = mod_name
                    target_canon = py_module_to_canon.get(full_mod)
                    for alias in stmt.names:
                        local_name = alias.asname or alias.name
                        if target_canon:
                            imports_here[local_name] = (target_canon, alias.name)
                        elif full_mod:
                            sub_mod = f"{full_mod}.{alias.name}"
                            if sub_mod in py_module_to_canon:
                                imports_here[local_name] = (py_module_to_canon[sub_mod], None)
            py_imports[rel_norm] = imports_here

        def _const_str(expr: Optional[ast.AST]) -> Tuple[Optional[str], bool]:
            if expr is None:
                return "", False
            if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                return expr.value, False
            return None, True

        def _extract_kw(call: ast.Call, name: str) -> Optional[ast.AST]:
            for kw in call.keywords:
                if kw.arg == name:
                    return kw.value
            return None

        def _resolve_py_ref(rel_norm: str, expr: ast.AST) -> Optional[Tuple[str, str]]:
            if isinstance(expr, ast.Name):
                imp = py_imports.get(rel_norm, {}).get(expr.id)
                if imp and imp[1]:
                    return (imp[0], imp[1])
                return (rel_norm, expr.id)
            if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
                imp = py_imports.get(rel_norm, {}).get(expr.value.id)
                if imp and imp[1] is None:
                    return (imp[0], expr.attr)
            return None

        for rel_norm, content in canon_contents.items():
            if not rel_norm.endswith(".py"):
                continue
            try:
                tree = ast.parse(content)
            except Exception:
                continue

            for stmt in ast.walk(tree):
                assign_target: Optional[str] = None
                assign_val: Optional[ast.AST] = None
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                    assign_target, assign_val = stmt.targets[0].id, stmt.value
                elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    assign_target, assign_val = stmt.target.id, stmt.value

                if assign_target and isinstance(assign_val, ast.Call):
                    cal_name = (
                        assign_val.func.id
                        if isinstance(assign_val.func, ast.Name)
                        else (assign_val.func.attr if isinstance(assign_val.func, ast.Attribute) else "")
                    )
                    if cal_name == "APIRouter":
                        kw_expr = _extract_kw(assign_val, "prefix")
                        pval, unres = _const_str(kw_expr)
                        if unres:
                            unresolved_nodes.add((rel_norm, assign_target))
                        elif pval:
                            own_prefix[(rel_norm, assign_target)] = pval
                    elif cal_name == "Blueprint":
                        kw_expr = _extract_kw(assign_val, "url_prefix")
                        if kw_expr is None and len(assign_val.args) >= 3:
                            kw_expr = assign_val.args[2]
                        pval, unres = _const_str(kw_expr)
                        if unres:
                            unresolved_nodes.add((rel_norm, assign_target))
                        elif pval:
                            own_prefix[(rel_norm, assign_target)] = pval

                if isinstance(stmt, ast.Call) and isinstance(stmt.func, ast.Attribute):
                    if stmt.func.attr in ("include_router", "register_blueprint") and stmt.args:
                        parent_var = stmt.func.value.id if isinstance(stmt.func.value, ast.Name) else None
                        child_ref = _resolve_py_ref(rel_norm, stmt.args[0])
                        if parent_var and child_ref:
                            kw_name = "prefix" if stmt.func.attr == "include_router" else "url_prefix"
                            m_expr = _extract_kw(stmt, kw_name)
                            mp_val, mp_unres = _const_str(m_expr)
                            mount_parents.setdefault(child_ref, []).append(
                                ((rel_norm, parent_var), mp_val or "", mp_unres)
                            )

        js_exts = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx")
        js_imports: Dict[str, Dict[str, str]] = {}
        js_exports: Dict[str, str] = {}
        for rel_norm, content in canon_contents.items():
            if not rel_norm.lower().endswith(js_exts):
                continue
            base_dir = posixpath.dirname(rel_norm)

            def _resolve_js_mod(spec: str) -> Optional[str]:
                if not spec.startswith("."):
                    return None
                joined = posixpath.normpath(posixpath.join(base_dir, spec))
                candidates = [joined] + [f"{joined}{ext}" for ext in js_exts] + [
                    f"{joined}/index{ext}" for ext in js_exts
                ]
                for c in candidates:
                    if c in rel_to_canon:
                        return c
                return None

            imps: Dict[str, str] = {}
            for m in re.finditer(
                r"""(?:const|let|var)\s+([a-zA-Z_$][a-zA-Z0-9_$]*)\s*=\s*require\(\s*['"]([^'"]+)['"]\s*\)""",
                content,
            ):
                resolved = _resolve_js_mod(m.group(2))
                if resolved:
                    imps[m.group(1)] = resolved
            for m in re.finditer(
                r"""import\s+([a-zA-Z_$][a-zA-Z0-9_$]*)\s+from\s+['"]([^'"]+)['"]""",
                content,
            ):
                resolved = _resolve_js_mod(m.group(2))
                if resolved:
                    imps[m.group(1)] = resolved
            js_imports[rel_norm] = imps

            exp_m = re.search(r"""(?:module\.exports\s*=|export\s+default)\s+([a-zA-Z_$][a-zA-Z0-9_$]*)""", content)
            if exp_m:
                js_exports[rel_norm] = exp_m.group(1)
            else:
                assigned = NODE_ROUTER_ASSIGN_REGEX.findall(content)
                if assigned:
                    js_exports[rel_norm] = assigned[0]

        for rel_norm, content in canon_contents.items():
            if not rel_norm.lower().endswith(js_exts):
                continue
            for m in re.finditer(
                r"""\b([a-zA-Z_$][a-zA-Z0-9_$]*)\.use\(\s*([^,\n;]+?)\s*,\s*([a-zA-Z_$][a-zA-Z0-9_$]*)\s*\)""",
                content,
            ):
                parent_var = m.group(1)
                prefix_expr = m.group(2).strip()
                target_var = m.group(3)
                child_canon = js_imports.get(rel_norm, {}).get(target_var)
                if child_canon and child_canon in js_exports:
                    child_ref = (child_canon, js_exports[child_canon])
                elif target_var in (trusted_map.get(canon_aliases[rel_norm][0], set()) if canon_aliases[rel_norm] else set()):
                    child_ref = (rel_norm, target_var)
                else:
                    continue

                str_m = re.fullmatch(r"""['"]([^'"]*)['"]""", prefix_expr)
                if str_m:
                    mount_parents.setdefault(child_ref, []).append(
                        ((rel_norm, parent_var), str_m.group(1), False)
                    )
                else:
                    mount_parents.setdefault(child_ref, []).append(
                        ((rel_norm, parent_var), "", True)
                    )

        resolved_cache: Dict[Tuple[str, str], List[Tuple[str, bool]]] = {}

        def _resolve_node(
            node: Tuple[str, str],
            visiting: Optional[Set[Tuple[str, str]]] = None,
        ) -> List[Tuple[str, bool]]:
            if node in resolved_cache:
                return resolved_cache[node]
            seen = set(visiting or ())
            if node in seen:
                return [("", True)]
            seen.add(node)

            own = own_prefix.get(node, "")
            is_unres = node in unresolved_nodes
            parents = mount_parents.get(node)
            results: List[Tuple[str, bool]] = []
            if parents:
                for parent_node, m_prefix, m_unres in parents:
                    for p_prefix, p_unres in _resolve_node(parent_node, seen):
                        composed = EndpointExtractor._join_route_paths(
                            EndpointExtractor._join_route_paths(p_prefix, m_prefix), own
                        )
                        if composed == "/" and not (p_prefix or m_prefix or own):
                            composed = ""
                        pair = (composed, is_unres or m_unres or p_unres)
                        if pair not in results:
                            results.append(pair)
            else:
                results.append((own, is_unres))

            resolved_cache[node] = results
            return results

        all_nodes: Set[Tuple[str, str]] = (
            set(own_prefix.keys()) | set(mount_parents.keys()) | set(unresolved_nodes)
        )
        for node in all_nodes:
            canon_file, var_name = node
            composed_list = _resolve_node(node)
            for alias_key in canon_aliases.get(canon_file, []):
                prefix_map[(alias_key, var_name)] = list(composed_list)

        return trusted_map, prefix_map

    @staticmethod
    def _build_trusted_router_map(source_files: Optional[List[Any]]) -> Dict[str, Set[str]]:
        trusted_map, _ = EndpointExtractor._build_router_resolution(source_files)
        return trusted_map

    def extract_endpoints(
        self,
        functions: List[FunctionInfo],
        framework: str = "PYTHON_FASTAPI",
        trusted_routers_by_file: Optional[Dict[str, Set[str]]] = None,
        router_prefix_map: Optional[Dict[Tuple[str, str], List[Tuple[str, bool]]]] = None,
    ) -> List[APIEndpoint]:
        discovered_endpoints: List[APIEndpoint] = []

        for func in functions:
            file_key = normalize_path_key(func.file_path) if func.file_path else ""
            if trusted_routers_by_file and file_key in trusted_routers_by_file:
                trusted_routers = trusted_routers_by_file[file_key]
            else:
                trusted_routers = set(DEFAULT_TRUSTED_ROUTERS)

            # Collect class-level @Controller metadata once per function
            controller_prefix = ""
            has_controller_dec = False
            has_unparseable_controller = False
            for dec in func.decorators:
                if dec.startswith("@Controller("):
                    has_controller_dec = True
                    ctrl_match = self.NESTJS_CONTROLLER_PATTERN.search(dec)
                    if ctrl_match:
                        controller_prefix = (ctrl_match.group(1) or "").strip()
                    else:
                        has_unparseable_controller = True

            if has_unparseable_controller:
                self.skipped_unparseable_controllers += 1
                logger.warning(
                    "Skipping NestJS routes on %s: unsupported @Controller(...) argument syntax.",
                    func.qualified_name,
                )
                continue

            for dec in func.decorators:
                if dec.startswith("@Controller("):
                    continue
                endpoints = self._parse_decorator(
                    dec,
                    func,
                    framework,
                    trusted_routers=trusted_routers,
                    controller_prefix=controller_prefix if has_controller_dec else None,
                    file_key=file_key,
                    router_prefix_map=router_prefix_map,
                )
                discovered_endpoints.extend(endpoints)

        return discovered_endpoints

    def extract(
        self,
        functions: List[FunctionInfo],
        framework: str = "PYTHON_FASTAPI",
        source_files: Optional[List[Any]] = None,
    ) -> List[APIEndpoint]:
        self.skipped_unparseable_controllers = 0
        trusted_map, router_prefix_map = self._build_router_resolution(source_files)
        endpoints = self.extract_endpoints(
            functions,
            framework,
            trusted_routers_by_file=trusted_map,
            router_prefix_map=router_prefix_map,
        )
        if framework == "PYTHON_DJANGO" and source_files:
            endpoints.extend(self.extract_django_endpoints(source_files))
        return endpoints

    def extract_django_endpoints(self, source_files: List[Any]) -> List[APIEndpoint]:
        django_endpoints: List[APIEndpoint] = []
        for sf in source_files:
            if not str(sf.path).endswith("urls.py"):
                continue
            try:
                content = safe_read_text(sf.path, max_bytes=MAX_ROUTE_SCAN_BYTES, strip_bom=True)
                if content is None:
                    continue
                for i, line in enumerate(content.splitlines(), start=1):
                    match = self.DJANGO_PATH_PATTERN.search(line)
                    if match:
                        raw_path = match.group(1).strip()
                        handler = match.group(2).strip()
                        clean_path = ("/" + raw_path.lstrip("/")).rstrip("/") or "/"

                        path_vars = re.findall(r"<(?:\w+:)?(\w+)>", clean_path)
                        params = [
                            APIParameter(
                                name=pv,
                                type="int" if "int" in pv else "str",
                                required=True,
                                location="path",
                                source="ast",
                            )
                            for pv in path_vars
                        ]

                        django_endpoints.append(
                            APIEndpoint(
                                method="GET",
                                path=clean_path,
                                function_name=handler.split(".")[-1],
                                qualified_function_name=handler,
                                parameters=params,
                                response_model="HttpResponse",
                                file_path=sf.path,
                                line_number=i,
                                framework="PYTHON_DJANGO",
                                confidence=0.95,
                            )
                        )
            except Exception:
                pass
        return django_endpoints

    @staticmethod
    def _join_route_paths(prefix: str, route: str) -> str:
        p = "/" + prefix.strip("/") if prefix.strip("/") else ""
        r = "/" + route.strip("/") if route.strip("/") else ""
        joined = f"{p}{r}"
        return joined or "/"

    def _parse_decorator(
        self,
        decorator_str: str,
        func: FunctionInfo,
        framework: str,
        trusted_routers: Optional[Set[str]] = None,
        controller_prefix: Optional[str] = None,
        file_key: str = "",
        router_prefix_map: Optional[Dict[Tuple[str, str], List[Tuple[str, bool]]]] = None,
    ) -> List[APIEndpoint]:
        endpoints: List[APIEndpoint] = []
        allowed_routers = trusted_routers if trusted_routers is not None else set(DEFAULT_TRUSTED_ROUTERS)

        # 1. NestJS route decorators FIRST (strictly case-sensitive)
        nest_match = self.NESTJS_ROUTE_PATTERN.search(decorator_str)
        if nest_match:
            http_method = nest_match.group(1).upper()
            method_path = nest_match.group(2) or ""
            full_path = self._join_route_paths(controller_prefix or "", method_path)
            params = self._normalize_parameters(func.parameters, full_path, target_framework="NODE_NESTJS")
            endpoints.append(
                APIEndpoint(
                    method=http_method,
                    path=full_path,
                    function_name=func.name,
                    qualified_function_name=func.qualified_name,
                    parameters=params,
                    response_model=func.return_type,
                    file_path=func.file_path,
                    line_number=func.line_number,
                    framework="NODE_NESTJS",
                    confidence=0.96,
                )
            )
            return endpoints

        # 2. FastAPI / Express / Flask 2+ @router_var.<verb>("path")
        verb_match = self.VERB_ROUTE_PATTERN.search(decorator_str)
        if verb_match:
            router_var = verb_match.group(1)
            if router_var not in allowed_routers:
                return endpoints

            http_method = verb_match.group(2).upper()
            raw_route_path = verb_match.group(3) or "/"
            mount_entries: List[Tuple[str, bool]] = [("", False)]
            if router_prefix_map and file_key:
                raw_map_val = router_prefix_map.get((file_key, router_var))
                if raw_map_val:
                    mount_entries = raw_map_val if isinstance(raw_map_val, list) else [raw_map_val]

            is_node_file = func.file_path.lower().endswith((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"))
            if framework.startswith("NODE_") or is_node_file:
                target_fw = "NODE_EXPRESS"
            elif framework == "PYTHON_FLASK":
                target_fw = "PYTHON_FLASK"
            else:
                target_fw = "PYTHON_FASTAPI"

            for mount_prefix, prefix_unresolved in mount_entries:
                route_path = self._join_route_paths(mount_prefix, raw_route_path)
                params = self._normalize_parameters(func.parameters, route_path, target_framework=target_fw)
                conf = 0.6 if prefix_unresolved else (0.98 if target_fw == "PYTHON_FASTAPI" else 0.95)
                meta = {"prefix_unresolved": True} if prefix_unresolved else {}
                endpoints.append(
                    APIEndpoint(
                        method=http_method,
                        path=route_path,
                        function_name=func.name,
                        qualified_function_name=func.qualified_name,
                        parameters=params,
                        response_model=func.return_type,
                        file_path=func.file_path,
                        line_number=func.line_number,
                        framework=target_fw,
                        confidence=conf,
                        metadata=meta,
                    )
                )
            return endpoints

        # 3. Flask .route("/path", methods=["GET", "POST"])
        flask_match = self.FLASK_ROUTE_PATTERN.search(decorator_str)
        if flask_match:
            router_var = flask_match.group(1)
            if router_var not in allowed_routers:
                return endpoints

            raw_route_path = flask_match.group(2) or "/"
            mount_entries = [("", False)]
            if router_prefix_map and file_key:
                raw_map_val = router_prefix_map.get((file_key, router_var))
                if raw_map_val:
                    mount_entries = raw_map_val if isinstance(raw_map_val, list) else [raw_map_val]

            methods_raw = flask_match.group(3)
            methods = ["GET"]
            if methods_raw:
                methods = [m.strip(" \"'") for m in methods_raw.split(",") if m.strip(" \"'")]

            for mount_prefix, prefix_unresolved in mount_entries:
                route_path = self._join_route_paths(mount_prefix, raw_route_path)
                params = self._normalize_parameters(func.parameters, route_path, target_framework="PYTHON_FLASK")
                conf = 0.6 if prefix_unresolved else 0.95
                meta = {"prefix_unresolved": True} if prefix_unresolved else {}
                for method in methods:
                    endpoints.append(
                        APIEndpoint(
                            method=method.upper(),
                            path=route_path,
                            function_name=func.name,
                            qualified_function_name=func.qualified_name,
                            parameters=params,
                            response_model=func.return_type,
                        file_path=func.file_path,
                        line_number=func.line_number,
                        framework="PYTHON_FLASK",
                        confidence=conf,
                        metadata=meta,
                    )
                )
            return endpoints

        return endpoints

    def _normalize_parameters(
        self,
        raw_params: List[Dict[str, Any]],
        route_path: str,
        target_framework: str = "PYTHON_FASTAPI",
    ) -> List[APIParameter]:
        # Extract path variable names from {user_id}, {file_path:path}, or <int:item_id>
        path_vars = set(re.findall(r"\{([^:\}]+)(?::[^\}]+)?\}", route_path))
        path_vars.update(re.findall(r"<(?:\w+:)?(\w+)>", route_path))

        # Only match :param syntax on Node frameworks so {file_path:path} never produces bogus "path"
        if target_framework in ("NODE_EXPRESS", "NODE_NESTJS"):
            cleaned_route = re.sub(r"\{[^}]+\}|<[^>]+>", "", route_path)
            path_vars.update(re.findall(r":([a-zA-Z_][a-zA-Z0-9_]*)", cleaned_route))

        normalized: List[APIParameter] = []
        seen_names: Set[str] = set()
        for p in raw_params:
            p_name = p["name"]
            if p.get("kind") in ("var_positional", "var_keyword") or p_name.startswith("*"):
                continue
            if target_framework == "NODE_EXPRESS" and p_name in {"req", "res", "next", "request", "response", "ctx"}:
                continue
            p_type = p.get("type", "Any")
            required = p.get("required", True)
            default = p.get("default")

            if p_name in path_vars:
                location = "path"
            elif any(keyword in p_type.lower() for keyword in ["schema", "model", "body", "dict", "create", "update", "payload", "dto"]):
                location = "body"
            else:
                location = "query"

            seen_names.add(p_name)
            normalized.append(
                APIParameter(
                    name=p_name,
                    type=p_type,
                    required=required,
                    location=location,
                    default=default,
                    source="ast",
                )
            )

        # Synthesize path parameters present in the route template (e.g. Express :userId)
        for pv in sorted(path_vars):
            if pv not in seen_names:
                normalized.append(
                    APIParameter(
                        name=pv,
                        type="str",
                        required=True,
                        location="path",
                        default=None,
                        source="ast",
                    )
                )
        return normalized
