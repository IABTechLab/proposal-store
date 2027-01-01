"""The API description at /openapi.json and /docs.

FastAPI works out each endpoint's parameters and request body from the code. What each endpoint is
for, its section, and which key it needs come from docs/operations.json.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse

OPERATIONS = Path(__file__).parent / "docs" / "operations.json"
METHODS = ("get", "post", "put", "patch", "delete")
SWAGGER_UI = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.17.14"
# Content other than JSON.
PRODUCES = {"GET /admin/v1/reports.csv": "text/csv"}

# The one error shape every endpoint returns (errors.py), in place of FastAPI's validation error.
PROBLEM = {
    "type": "object",
    "required": ["error", "message"],
    "properties": {
        "error": {"type": "string", "description": "A short code, e.g. `invalid`, `not_found`, `forbidden`"},
        "message": {"type": "string"},
        "details": {"type": "object", "additionalProperties": True},
    },
}


def meta() -> dict[str, Any]:
    return json.loads(OPERATIONS.read_text())


def key(method: str, path: str) -> str:
    """`POST /op/v1/proposals/{proposal_id}/accept`: the operation's key in operations.json."""
    return f"{method.upper()} {path}"


def operation_id(method: str, path: str) -> str:
    """A stable id for the operation, e.g. post_op_v1_proposals_proposal_id_accept."""
    return re.sub(r"[^a-z0-9]+", "_", f"{method} {path}".lower()).strip("_")


def describe(doc: dict[str, Any], m: dict[str, Any]) -> dict[str, Any]:
    """Put operations.json's words, sections and keys on a generated document."""
    doc["info"] = {k: m["info"][k] for k in ("title", "version", "summary", "description")}
    doc["tags"] = m["tags"]
    components = doc.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    for unused in ("HTTPValidationError", "ValidationError"):
        schemas.pop(unused, None)
    schemas["Problem"] = PROBLEM
    components["securitySchemes"] = {
        "bearer": {"type": "http", "scheme": "bearer", "description": "A route or operator key"}
    }
    problem = {
        "description": "Error",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }
    for path, item in doc["paths"].items():
        for method in METHODS:
            op = item.get(method)
            if op is None:
                continue
            d = m["operations"][key(method, path)]
            op["tags"] = [d["tag"]]
            op["summary"] = d["summary"]
            op["operationId"] = operation_id(method, path)
            if "description" in d:
                op["description"] = d["description"]
            else:
                op.pop("description", None)
            op["security"] = [] if d["auth"] == "none" else [{"bearer": []}]
            for p in op.get("parameters", []):
                if p["name"] in d.get("params", {}):
                    p["description"] = d["params"][p["name"]]
            op["responses"].pop("422", None)
            if key(method, path) in PRODUCES:
                for response in op["responses"].values():
                    response["content"] = {PRODUCES[key(method, path)]: {"schema": {"type": "string"}}}
            op["responses"]["4XX"] = problem
    return doc


def install(app: FastAPI) -> None:
    """Serve the described document at /openapi.json and Swagger UI at /docs."""

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            doc = get_openapi(title=app.title, version=app.version, routes=app.routes)
            app.openapi_schema = describe(doc, meta())
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]

    @app.get("/docs", include_in_schema=False)
    def docs() -> HTMLResponse:
        return get_swagger_ui_html(
            openapi_url="/openapi.json",
            title="Proposal Store API",
            swagger_js_url=f"{SWAGGER_UI}/swagger-ui-bundle.js",
            swagger_css_url=f"{SWAGGER_UI}/swagger-ui.css",
        )
