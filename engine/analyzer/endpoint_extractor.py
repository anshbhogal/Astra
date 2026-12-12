import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from engine.analyzer.models.endpoint import APIEndpoint, APIParameter
from engine.analyzer.models.function import FunctionInfo
from engine.analyzer.path_utils import normalize_path_key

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
    def _build_trusted_router_map(source_files: Optional[List[Any]]) -> Dict[str, Set[str]]:
        trusted_map: Dict[str, Set[str]] = {}
        if not source_files:
            return trusted_map

        for sf in source_files:
            raw_path = getattr(sf, "path", "")
            rel_path = getattr(sf, "relative_path", "")
            try:
                p = Path(raw_path)
                if not p.is_file():
                    continue
                if p.stat().st_size > MAX_ROUTE_SCAN_BYTES:
                    logger.warning("Skipping router scan on %s: exceeds %d bytes.", raw_path, MAX_ROUTE_SCAN_BYTES)
                    continue
                content = p.read_text(encoding="utf-8-sig", errors="replace").lstrip("\ufeff")
            except OSError:
                continue

            detected: Set[str] = set(PYTHON_ROUTER_ASSIGN_REGEX.findall(content))
            detected.update(NODE_ROUTER_ASSIGN_REGEX.findall(content))

            for key_src in (raw_path, rel_path):
                if key_src:
                    trusted_map[normalize_path_key(key_src)] = detected | set(DEFAULT_TRUSTED_ROUTERS)

        return trusted_map

    def extract_endpoints(
        self,
        functions: List[FunctionInfo],
        framework: str = "PYTHON_FASTAPI",
        trusted_routers_by_file: Optional[Dict[str, Set[str]]] = None,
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
        trusted_map = self._build_trusted_router_map(source_files)
        endpoints = self.extract_endpoints(functions, framework, trusted_routers_by_file=trusted_map)
        if framework == "PYTHON_DJANGO" and source_files:
            endpoints.extend(self.extract_django_endpoints(source_files))
        return endpoints

    def extract_django_endpoints(self, source_files: List[Any]) -> List[APIEndpoint]:
        django_endpoints: List[APIEndpoint] = []
        for sf in source_files:
            if not str(sf.path).endswith("urls.py"):
                continue
            try:
                content = Path(sf.path).read_text(encoding="utf-8-sig", errors="replace").lstrip("\ufeff")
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
            route_path = verb_match.group(3) or "/"
            is_node_file = func.file_path.lower().endswith((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"))
            if framework.startswith("NODE_") or is_node_file:
                target_fw = "NODE_EXPRESS"
            elif framework == "PYTHON_FLASK":
                target_fw = "PYTHON_FLASK"
            else:
                target_fw = "PYTHON_FASTAPI"

            params = self._normalize_parameters(func.parameters, route_path, target_framework=target_fw)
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
                    confidence=0.98 if target_fw == "PYTHON_FASTAPI" else 0.95,
                )
            )
            return endpoints

        # 3. Flask .route("/path", methods=["GET", "POST"])
        flask_match = self.FLASK_ROUTE_PATTERN.search(decorator_str)
        if flask_match:
            router_var = flask_match.group(1)
            if router_var not in allowed_routers:
                return endpoints

            route_path = flask_match.group(2) or "/"
            methods_raw = flask_match.group(3)
            methods = ["GET"]
            if methods_raw:
                methods = [m.strip(" \"'") for m in methods_raw.split(",") if m.strip(" \"'")]

            params = self._normalize_parameters(func.parameters, route_path, target_framework="PYTHON_FLASK")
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
                        confidence=0.95,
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
