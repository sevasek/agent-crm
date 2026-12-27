"""GET /api/v1/openapi.json: the REST schema for the `crm` CLI, behind a `read` key.

`/openapi.json` is hidden on production instances (`_docs_disabled`), so the CLI
fetches this one instead. It is not itself listed in the schema.
"""

from fastapi import Request

from app.routers.api_common import api_router

router = api_router()


def _refs(node, found):
    """Collect every '#/components/<kind>/<name>' referenced anywhere in node."""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/"):
            found.add(tuple(ref[len("#/components/"):].split("/")))
        for value in node.values():
            _refs(value, found)
    elif isinstance(node, list):
        for value in node:
            _refs(value, found)


def api_schema(full: dict) -> dict:
    """`full` reduced to the /api/v1 paths and the components they reference."""
    paths = {p: v for p, v in full["paths"].items() if p.startswith("/api/v1/")}
    components = full.get("components", {})
    needed, todo = set(), set()
    _refs(paths, todo)
    while todo:
        ref = todo.pop()
        if ref in needed or len(ref) != 2:
            continue
        needed.add(ref)
        _refs(components.get(ref[0], {}).get(ref[1], {}), todo)
    kept = {}
    for kind, name in needed:
        kept.setdefault(kind, {})[name] = components[kind][name]
    if "securitySchemes" in components:
        kept["securitySchemes"] = components["securitySchemes"]
    return {"openapi": full["openapi"], "info": full["info"], "paths": paths, "components": kept}


@router.get("/openapi.json", include_in_schema=False)
def api_openapi(request: Request):
    return api_schema(request.app.openapi())
