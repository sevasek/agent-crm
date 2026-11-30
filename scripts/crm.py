#!/usr/bin/env python3
"""crm: a command line over the CRM's REST API (/api/v1). Stdlib only.

Commands are generated from the server's /openapi.json, so a new endpoint
needs no change here. See docs/CLI.md for the naming rules.

    export CRM_URL=https://crm.example.com CRM_KEY=...
    crm deals list --stage won
    crm leads convert 5
    crm deals update 12 --body '{"value": 500}'

Config: CRM_URL / CRM_KEY env vars, else ~/.config/crm/config.json
({"url": ..., "key": ...}). The key is never a command-line argument.
"""

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CACHE_SECONDS = 3600
API_PREFIX = "/api/v1"
INGEST = ("leads", "ingest")  # POST /api/v1/leads: the lead create path (ARCHITECTURE 5a)


class UsageError(Exception):
    """Bad configuration or arguments: exit 2."""


# --- config -----------------------------------------------------------------

def load_config():
    cfg = {}
    path = Path.home() / ".config" / "crm" / "config.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    url = os.environ.get("CRM_URL") or cfg.get("url") or ""
    key = os.environ.get("CRM_KEY") or cfg.get("key") or ""
    if not url or not key:
        raise UsageError('set CRM_URL and CRM_KEY, or put {"url": ..., "key": ...} in ~/.config/crm/config.json')
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")):
        raise UsageError(f"refusing {url}: the URL must be https (http is allowed only for localhost or 127.0.0.1)")
    return url.rstrip("/"), key


# --- HTTP (tests replace this one function) ---------------------------------

def http(method, url, headers, data=None):
    """Return (status, body bytes). Network failures raise OSError."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise OSError(f"cannot reach {url}: {exc.reason}") from exc


# --- OpenAPI -> commands ----------------------------------------------------

def load_spec(url, refresh):
    cache = Path.home() / ".cache" / "crm" / f"openapi-{hashlib.sha256(url.encode()).hexdigest()[:12]}.json"
    if not refresh:
        try:
            if time.time() - cache.stat().st_mtime < CACHE_SECONDS:
                return json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    status, body = http("GET", url + "/openapi.json", {"Accept": "application/json"})
    if status != 200:
        raise OSError(f"GET /openapi.json returned HTTP {status} (is CRM_URL right? are docs disabled?)")
    spec = json.loads(body)
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(spec), encoding="utf-8")
    except OSError:
        pass
    return spec


def command_name(method, path):
    """(resource, action) for an /api/v1 operation. Rules are in docs/CLI.md."""
    segs = path[len(API_PREFIX):].strip("/").split("/")
    resource, rest = segs[0], segs[1:]
    has_id = bool(rest) and rest[0].startswith("{")
    static = [s for s in rest if not s.startswith("{")]
    if (resource, method) == ("leads", "post") and not rest:
        return INGEST
    if not static:
        base = {"get": "get" if has_id else "list", "post": "create", "patch": "update",
                "put": "set", "delete": "delete"}
        return resource, base[method]
    prefix = {"get": "", "post": "", "put": "set-", "patch": "update-", "delete": "delete-"}[method]
    return resource, prefix + static[0]


def resolve(schema, spec):
    """Follow $ref and take the non-null branch of a nullable anyOf."""
    while True:
        if "$ref" in schema:
            node = spec
            for part in schema["$ref"][2:].split("/"):
                node = node[part]
            schema = node
        elif "anyOf" in schema:
            schema = next((s for s in schema["anyOf"] if s.get("type") != "null"), {})
        else:
            return schema


def operations(spec):
    """One dict per /api/v1 operation: resource, action, method, path, summary, params, body_props."""
    ops = []
    for path, item in spec["paths"].items():
        if not path.startswith(API_PREFIX + "/"):
            continue
        for method, op in item.items():
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            body = None
            content = op.get("requestBody", {}).get("content", {}).get("application/json")
            if content:
                body = resolve(content.get("schema", {}), spec)
            resource, action = command_name(method, path)
            text = (op.get("description") or op.get("summary") or "").strip()
            ops.append({
                "resource": resource, "action": action, "method": method.upper(), "path": path,
                "summary": text.split("\n")[0],
                "params": [p for p in op.get("parameters", []) if p["in"] in ("path", "query")],
                "body_props": {k: dict(resolve(v, spec), _doc=v.get("description", ""))
                               for k, v in (body or {}).get("properties", {}).items()},
                "required": (body or {}).get("required", []),
                "has_body": body is not None or (resource, action) == INGEST,
            })
    return ops


def to_bool(text):
    if text.lower() in ("true", "1", "yes"):
        return True
    if text.lower() in ("false", "0", "no"):
        return False
    raise argparse.ArgumentTypeError("expected true or false")


def to_json(text):
    try:
        return json.loads(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected JSON") from None


ARG_TYPES = {"integer": int, "number": float, "boolean": to_bool, "array": to_json, "object": to_json}


def build_parser(ops):
    parser = argparse.ArgumentParser(
        prog="crm", description="CLI over the CRM REST API. Try: crm <resource> --help, crm <resource> <action> --help")
    parser.add_argument("--refresh", action="store_true", help="refetch /openapi.json instead of using the cache")
    resources = parser.add_subparsers(dest="resource", metavar="<resource>", required=True)
    groups = {}
    for op in ops:
        if op["resource"] not in groups:
            rp = resources.add_parser(op["resource"], help=f"{op['resource']} commands")
            groups[op["resource"]] = rp.add_subparsers(dest="action", metavar="<action>", required=True)
        ap = groups[op["resource"]].add_parser(
            op["action"], help=op["summary"], description=f"{op['method']} {op['path']}\n{op['summary']}",
            formatter_class=argparse.RawDescriptionHelpFormatter)
        ap.set_defaults(op=op)
        ap.add_argument("--json", dest="raw", action="store_true", help="print the raw JSON response")
        ap.add_argument("--refresh", action="store_true", help=argparse.SUPPRESS)
        used = {"--json", "--refresh", "--body"}
        for p in op["params"]:
            if p["in"] == "path":
                ap.add_argument(f"path__{p['name']}", metavar=p["name"], help=p.get("description", ""))
        if (op["resource"], op["action"]) == INGEST:
            ap.add_argument("file", help="JSON file with a top-level 'leads' array (- for stdin)")
        elif op["has_body"]:
            ap.add_argument("--body", metavar="JSON", help="request body: JSON text, @file.json, or - for stdin")
        queries = [("q", p["name"], p["schema"], p.get("description", ""), p.get("required"))
                   for p in op["params"] if p["in"] == "query"]
        fields = [("b", k, v, v["_doc"], k in op["required"]) for k, v in op["body_props"].items()]
        for kind, name, schema, doc, required in queries + fields:
            flag = "--" + name.replace("_", "-")
            if flag in used:
                continue  # clash with another flag: reach the body field with --body
            used.add(flag)
            schema = resolve(schema, {})
            doc = (doc + (" (required)" if required else "")).strip()
            if schema.get("enum"):
                doc += " [" + "|".join(map(str, schema["enum"])) + "]"
            ap.add_argument(flag, dest=f"{kind}__{name}", type=ARG_TYPES.get(schema.get("type"), str), help=doc)
    return parser


# --- running a command ------------------------------------------------------

def read_json_arg(text):
    try:
        if text == "-":
            text = sys.stdin.read()
        elif text.startswith("@"):
            text = Path(text[1:]).read_text(encoding="utf-8")
        return json.loads(text)
    except (OSError, ValueError) as exc:
        raise UsageError(f"cannot read JSON body: {exc}") from exc


def build_request(args, url):
    op = args.op
    path = op["path"]
    query = {}
    body = None
    for key, value in vars(args).items():
        if value is None:
            continue
        if key.startswith("path__"):
            path = path.replace("{" + key[6:] + "}", urllib.parse.quote(str(value), safe=""))
        elif key.startswith("q__"):
            query[key[3:]] = str(value).lower() if isinstance(value, bool) else value
    if getattr(args, "file", None) is not None:
        body = read_json_arg(args.file if args.file == "-" else "@" + args.file)
    if getattr(args, "body", None) is not None:
        body = read_json_arg(args.body)
    fields = {k[3:]: v for k, v in vars(args).items() if k.startswith("b__") and v is not None}
    if fields:
        body = {} if body is None else body
        if not isinstance(body, dict):
            raise UsageError("--body must be a JSON object to combine with field flags")
        body.update(fields)
    if body is None and op["has_body"]:
        body = {}
    return op["method"], url + path + ("?" + urllib.parse.urlencode(query) if query else ""), body


def cell(value, width=40):
    text = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
    text = text.replace("\n", " ")
    return text if len(text) <= width else text[: width - 1] + "…"


def render(data, indent=""):
    """Readable output: lists of records become tables, records become key: value lines."""
    out = []
    for key, value in data.items():
        if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
            cols = [k for k, v in value[0].items() if not isinstance(v, (dict, list))][:8] or list(value[0])[:8]
            rows = [[cell(r.get(c, "")) for c in cols] for r in value]
            widths = [max(len(c), *(len(r[i]) for r in rows)) for i, c in enumerate(cols)]
            out.append(f"{indent}{key} ({len(value)})")
            for line in [cols] + rows:
                out.append(indent + "  " + "  ".join(v.ljust(w) for v, w in zip(line, widths)).rstrip())
        elif isinstance(value, dict):
            out.append(f"{indent}{key}:")
            out.append(render(value, indent + "  "))
        else:
            out.append(f"{indent}{key}: {cell(value, 200)}")
    return "\n".join(out)


def report_error(status, payload, text):
    is_obj = isinstance(payload, dict)
    code = payload.get("error", f"http_{status}") if is_obj else f"http_{status}"
    msg = payload.get("message") if is_obj else text[:200]
    print(f"error: {code} (HTTP {status}){': ' + msg if msg else ''}", file=sys.stderr)
    if is_obj and payload.get("details"):
        print("details: " + json.dumps(payload["details"]), file=sys.stderr)
    if status == 401:
        print("hint: the key is unknown; check CRM_KEY (create one in Account Settings).", file=sys.stderr)
    elif status == 403:
        print("hint: the key's scope is too low (read < write < admin); use a key with a higher scope.", file=sys.stderr)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        url, key = load_config()
        parser = build_parser(operations(load_spec(url, "--refresh" in argv)))
        if not argv or argv[0] == "help":
            parser.print_help()
            return 0
        args = parser.parse_args(argv)
        method, full, body = build_request(args, url)
        headers = {"X-API-Key": key, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, raw = http(method, full, headers, data)
    except UsageError as exc:
        print(f"crm: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except SystemExit as exc:  # argparse: 2 on a usage error, 0 for --help
        return exc.code
    text = raw.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text) if text else {}
    except ValueError:
        payload = None
    if status >= 400:
        report_error(status, payload, text)
        return 1
    if args.raw or not isinstance(payload, dict):
        print(text if payload is None else json.dumps(payload, indent=2))
    else:
        print(render(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
