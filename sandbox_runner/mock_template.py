"""
ASTRA Sandbox Runner - Immutable Fixed Mock Server Template

Reads structured endpoint JSON configuration from ASTRA_MOCK_CONFIG environment
variable and serves FastAPI mock endpoints without runtime code generation or eval.
"""

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse


TEMPLATE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9 _.-]{1,80}$")


def _load_config() -> Dict[str, Any]:
    raw = os.environ.get("ASTRA_MOCK_CONFIG", "{}")
    try:
        cfg = json.loads(raw)
        if not isinstance(cfg, dict):
            return {"project_name": "Project", "endpoints": [], "mode": "HYBRID"}
    except Exception:
        return {"project_name": "Project", "endpoints": [], "mode": "HYBRID"}

    project_name = str(cfg.get("project_name") or "Project").strip()
    if not _SAFE_NAME_RE.match(project_name):
        project_name = "Project"

    endpoints = cfg.get("endpoints")
    if not isinstance(endpoints, list):
        endpoints = []

    return {
        "project_name": project_name,
        "endpoints": [ep for ep in endpoints if isinstance(ep, dict)],
        "mode": str(cfg.get("mode") or "HYBRID"),
    }


_CONFIG = _load_config()
PROJECT_NAME: str = _CONFIG["project_name"]
REGISTERED_ENDPOINTS: List[Dict[str, Any]] = _CONFIG["endpoints"]

app = FastAPI(
    title=f"Astra Dynamic Sandbox - {PROJECT_NAME}",
    version="1.0.0",
    docs_url="/docs",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
async def health_check():
    return {
        "status": "healthy",
        "service": PROJECT_NAME,
        "mock": True,
        "registered_routes": len(REGISTERED_ENDPOINTS),
        "template_sha256": TEMPLATE_SHA256,
    }


@app.get("/")
async def root_index():
    return {
        "message": f"Welcome to {PROJECT_NAME} Sandbox API",
        "status": "operational",
    }


@app.api_route(
    "/{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def handle_dynamic_route(request: Request, path: str):
    norm_path = "/" + path.strip("/")
    method = request.method.upper()

    if norm_path == "/health":
        return {
            "status": "healthy",
            "uptime": "active",
            "mock": True,
            "template_sha256": TEMPLATE_SHA256,
        }

    matched = None
    for ep in REGISTERED_ENDPOINTS:
        ep_path = str(ep.get("path", "")).strip("/")
        ep_method = str(ep.get("method", "GET")).upper()
        if ep_method == method and (norm_path == "/" + ep_path or (ep_path and path.startswith(ep_path))):
            matched = ep
            break

    if matched and matched.get("auth_required"):
        if not request.headers.get("authorization"):
            return JSONResponse(
                status_code=401,
                content={"detail": "Authentication credentials were not provided."},
            )

    return JSONResponse(
        status_code=200,
        content={
            "status": "success",
            "endpoint": norm_path,
            "method": method,
            "data": {
                "id": "test_sandbox_123",
                "simulated": True,
                "project": PROJECT_NAME,
            },
        },
    )


if __name__ == "__main__":
    port_val = int(sys.argv[1]) if len(sys.argv) > 1 else 5000
    uvicorn.run(app, host="0.0.0.0", port=port_val, log_level="warning")
