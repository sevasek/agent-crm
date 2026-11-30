#!/usr/bin/env python3
"""crm: a command line over the CRM's REST API (/api/v1). Stdlib only.

Commands are generated from the server's /api/v1/openapi.json, so a new endpoint
needs no change here. See docs/CLI.md for the naming rules.

    export CRM_URL=https://crm.example.com CRM_KEY=...
    crm deals list --stage won
    crm leads convert 5
    crm deals update 12 --data '{"next_action": null}'

Config: CRM_URL and CRM_KEY env vars (both), else ~/.config/crm/config.json
({"url": ..., "key": ...}); the two are never taken from different places.
The key is never a command-line argument.
"""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CACHE_SECONDS = 3600
API_PREFIX = "/api/v1"
SCHEMA_PATH = API_PREFIX + "/openapi.json"
INGEST = ("leads", "ingest")  # POST /api/v1/leads: the lead create path (ARCHITECTURE 5a)
REDIRECTS = (301, 302, 303, 307, 308)
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")

STATIC_HELP = """usage: crm <resource> <action> [ID...] [--flags]

Command line over the CRM REST API. Commands come from the server's schema, so
`crm help` and `crm <resource> --help` need a configured URL and key:

  export CRM_URL=https://crm.example.com CRM_KEY=<key from Account Settings>
  or put {"url": "...", "key": "..."} in ~/.config/crm/config.json (chmod 600)

Examples:
  crm calls queue
  crm deals list --stage won
  crm deals set-stage 12 --stage won
  crm leads convert 5
  crm leads ingest leads.json

Flags on every command: --json (raw output), --refresh (refetch the schema),
--data JSON|@file|- (request body). Exit codes: 0 ok, 1 API error, 2 usage.
Full guide: docs/CLI.md
"""


class UsageError(Exception):
    """Bad configuration or arguments: exit 2."""


# --- config -----------------------------------------------------------------

def load_config():
    """(url, key). Both from the environment or both from the config file, never one of each,
    so a key is never sent to a URL it was not saved with."""
    env_url, env_key = os.environ.get("CRM_URL", ""), os.environ.get("CRM_KEY", "")
    if env_url or env_key:
        if not (env_url and env_key):
            raise UsageError("set both CRM_URL and CRM_KEY in the environment (a half-set pair is not mixed with the config file)")
        url, key = env_url, env_key
    else:
        path = Path.home() / ".config" / "crm" / "config.json"
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
            if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                print(f"warning: {path} is readable by others; run: chmod 600 {path}", file=sys.stderr)
        except (OSError, ValueError):
            cfg = {}
        url, key = cfg.get("url") or "", cfg.get("key") or ""
    if not url or not key:
        raise UsageError('set CRM_URL and CRM_KEY, or put {"url": ..., "key": ...} in ~/.config/crm/config.json (see docs/CLI.md)')
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOCAL_HOSTS):
        raise UsageError(f"refusing {url}: the URL must be https (http is allowed only for localhost, 127.0.0.1 or ::1)")
    if parts.query or parts.fragment or not parts.hostname:
        raise UsageError(f"refusing {url}: the URL must be just a scheme, host and optional path")
    return url.rstrip("/"), key


# --- HTTP (tests replace this one function) ---------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it would carry X-API-Key to another host."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http(method, url, headers, data=None):
    """Return (status, body bytes, response headers with lower-case names). Network failures raise OSError."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _OPENER.open(req, timeout=60) as resp:
            return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:  # includes a 3xx that was not followed
        return exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()}
    except urllib.error.URLError as exc:
        raise OSError(f"cannot reach {url}: {exc.reason}") from exc


# --- OpenAPI -> commands ----------------------------------------------------

def load_spec(url, key, refresh):
    cache = Path.home() / ".cache" / "crm" / f"openapi-{hashlib.sha256(url.encode()).hexdigest()[:12]}.json"
    if not refresh:
        try:
            if time.time() - cache.stat().st_mtime < CACHE_SECONDS:
                return json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    status, body, _ = http("GET", url + SCHEMA_PATH, {"X-API-Key": key, "Accept": "application/json"})
    if status != 200:
        raise OSError(f"GET {SCHEMA_PATH} returned HTTP {status}: check CRM_URL and CRM_KEY "
                      "(a read-scope key is enough); a server older than this CLI has no such endpoint")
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
        if not path.startswith(API_PREFIX + "/") or path == SCHEMA_PATH:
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
                "params": [dict(p, schema=resolve(p.get("schema", {}), spec))
                           for p in op.get("parameters", []) if p["in"] in ("path", "query")],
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


ARG_TYPES = {"integer": int, "number": float, "boolean": to_bool, "string": str}
SCALARS = ("string", "integer", "number", "boolean")


def add_flag(ap, kind, name, schema, doc, required):
    """One --flag for a query param (kind q) or body field (kind b). Arrays of scalars repeat the flag."""
    flag = "--" + name.replace("_", "-")
    kwargs = {"dest": f"{kind}__{name}", "metavar": name.upper()}
    kind_of = schema.get("type")
    items = schema.get("items", {}).get("type") if kind_of == "array" else None
    if kind_of == "array" and items in SCALARS:
        kwargs.update(action="append", type=ARG_TYPES[items])
        doc += " (repeat the flag for more than one value)"
    elif kind_of in ("array", "object"):
        kwargs.update(type=to_json, metavar="JSON")
    else:
        kwargs.update(type=ARG_TYPES.get(kind_of, str))
    doc = (doc + (" (required)" if required else "")).strip()
    if schema.get("enum"):
        doc += " [" + "|".join(map(str, schema["enum"])) + "]"
    ap.add_argument(flag, help=doc, **kwargs)
    return flag


def build_parser(ops):
    parser = argparse.ArgumentParser(
        prog="crm", description="CLI over the CRM REST API. Try: crm help <resource>, crm <resource> <action> --help",
        epilog="Full guide: docs/CLI.md")
    parser.add_argument("--refresh", action="store_true", help="refetch the schema instead of using the cache")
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
        ap.add_argument("--json", dest="raw", action="store_true",
                        help="print the raw JSON response, with full values (the readable view cuts long text)")
        ap.add_argument("--refresh", action="store_true", help=argparse.SUPPRESS)
        used = {"--json", "--refresh", "--data", "--help"}
        for p in op["params"]:
            if p["in"] == "path":
                ap.add_argument(f"path__{p['name']}", metavar=p["name"], help=p.get("description", ""))
        if (op["resource"], op["action"]) == INGEST:
            ap.add_argument("file", help="JSON file with a top-level 'leads' array (- for stdin)")
        elif op["has_body"]:
            ap.add_argument("--data", metavar="JSON", help="request body: JSON text, @file.json, or - for stdin")
        queries = [("q", p["name"], p["schema"], p.get("description", ""), p.get("required"))
                   for p in op["params"] if p["in"] == "query"]
        fields = [("b", k, v, v["_doc"], k in op["required"]) for k, v in op["body_props"].items()]
        for kind, name, schema, doc, required in queries + fields:
            if "--" + name.replace("_", "-") in used:
                continue  # clash with another flag: reach the body field with --data
            used.add(add_flag(ap, kind, name, schema, doc, required))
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


def body_value(value):
    """A repeated body flag arrives as a list; a single JSON array (--tags '["a","b"]') is accepted too."""
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], str) and value[0].lstrip().startswith("["):
        try:
            return json.loads(value[0])
        except ValueError:
            pass
    return value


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
    if getattr(args, "data", None) is not None:
        body = read_json_arg(args.data)
    fields = {k[3:]: body_value(v) for k, v in vars(args).items() if k.startswith("b__") and v is not None}
    if fields:
        body = {} if body is None else body
        if not isinstance(body, dict):
            raise UsageError("--data must be a JSON object to combine with field flags")
        body.update(fields)
    if body is None and op["has_body"]:
        body = {}
    return op["method"], url + path + ("?" + urllib.parse.urlencode(query, doseq=True) if query else ""), body


# C0/C1 controls, zero-width marks and bidi overrides (which can reorder text on screen)
CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")


def clean(text):
    """Server text with control characters (newlines, ESC, ...) replaced, safe to print to a terminal."""
    return CONTROL.sub(" ", str(text))


def cell(value, width=40):
    text = clean(value if isinstance(value, str) else json.dumps(value, separators=(",", ":")))
    return text if len(text) <= width else text[: width - 1] + "…"


def render(data, indent=""):
    """Readable output: lists of records become tables, records become key: value lines."""
    out = []
    for key, value in data.items():
        key = clean(key)
        if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
            cols = [k for k, v in value[0].items() if not isinstance(v, (dict, list))][:8] or list(value[0])[:8]
            rows = [[cell(r.get(c, "")) for c in cols] for r in value]
            widths = [max(len(c), *(len(r[i]) for r in rows)) for i, c in enumerate(cols)]
            out.append(f"{indent}{key} ({len(value)})")
            for line in [[clean(c) for c in cols]] + rows:
                out.append(indent + "  " + "  ".join(v.ljust(w) for v, w in zip(line, widths)).rstrip())
        elif isinstance(value, dict):
            out.append(f"{indent}{key}:")
            out.append(render(value, indent + "  "))
        else:
            out.append(f"{indent}{key}: {cell(value, 200)}")
    return "\n".join(out)


def report_error(status, payload, text, headers):
    is_obj = isinstance(payload, dict)
    code = payload.get("error", f"http_{status}") if is_obj else f"http_{status}"
    msg = payload.get("message") if is_obj else text[:200]
    if status in REDIRECTS:
        code, msg = "redirect", f"refusing to follow a redirect to {headers.get('location', '(no Location)')}"
    elif 300 <= status < 400:
        code, msg = "unexpected_status", f"unexpected HTTP status {status}"
    if status == 429 and headers.get("retry-after"):
        msg = f"retry after {headers['retry-after']} s" + (f" ({msg})" if msg else "")
    print(clean(f"error: {code} (HTTP {status}){': ' + str(msg) if msg else ''}"), file=sys.stderr)
    if is_obj and payload.get("details"):
        print(clean("details: " + json.dumps(payload["details"])), file=sys.stderr)
    if status == 401:
        print("hint: the key is unknown; check CRM_KEY (create one in Account Settings).", file=sys.stderr)
    elif status == 403:
        print("hint: the key's scope is too low (read < write < admin); use a key with a higher scope.", file=sys.stderr)
    elif status in (404, 405):
        print("hint: if this command was added or removed recently, run with --refresh.",
              file=sys.stderr)


def unknown_command(argv, ops):
    """True if argv starts with a resource/action the schema does not have."""
    words = []
    for a in argv[:2]:
        if a.startswith("-"):
            break
        words.append(a)
    if not words or words[0] == "help":
        return False
    names = {(o["resource"], o["action"]) for o in ops}
    if len(words) == 1:
        return words[0] not in {r for r, _ in names}
    return tuple(words) not in names


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if not argv or (argv[0] == "help" and len(argv) == 1):
            try:
                url, key = load_config()
                parser = build_parser(operations(load_spec(url, key, "--refresh" in argv)))
                parser.print_help()
            except (UsageError, OSError) as exc:
                print(STATIC_HELP + f"\n({exc})")
            return 0
        url, key = load_config()
        ops = operations(load_spec(url, key, "--refresh" in argv))
        if unknown_command(argv if argv[0] != "help" else argv[1:], ops) and "--refresh" not in argv:
            ops = operations(load_spec(url, key, True))  # the schema may be stale: refetch once
        parser = build_parser(ops)
        if argv[0] == "help":
            argv = argv[1:] + ["--help"]
        args = parser.parse_args(argv)
        method, full, body = build_request(args, url)
        headers = {"X-API-Key": key, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, raw, resp_headers = http(method, full, headers, data)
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
    if not 200 <= status < 300:
        report_error(status, payload, text, resp_headers)
        return 1
    if args.raw or not isinstance(payload, dict):
        print(text if payload is None else json.dumps(payload, indent=2))
    else:
        print(render(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
