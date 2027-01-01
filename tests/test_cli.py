"""scripts/crm.py run against the real app: its HTTP call is routed to a TestClient."""
import importlib.util
import io
import json
import re
from pathlib import Path

import pytest

from app.services import api_keys
from app.services.auth import create_user
from app.services.catalog import create_service
from app.services.deals import create_deal
from app.services.partners import create_partner

REPO = Path(__file__).resolve().parents[1]
BASE = "http://localhost"


def load_script(name):
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


crm = load_script("crm")


@pytest.fixture()
def keys(db):
    user_id = create_user("cli@example.com", "Cli User", "password123")
    return {s: api_keys.create_api_key(user_id, s, s)[1] for s in api_keys.SCOPES}


@pytest.fixture()
def run(client, keys, tmp_path, monkeypatch, capsys):
    """run(*argv, key="write") -> (exit code, stdout, stderr)."""
    sent = []

    def fake_http(method, url, headers, data=None):
        sent.append((method, url, headers))
        resp = client.request(method, url[len(BASE):], headers=headers, content=data)
        return resp.status_code, resp.content, {k.lower(): v for k, v in resp.headers.items()}

    monkeypatch.setattr(crm, "http", fake_http)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CRM_URL", BASE)
    monkeypatch.chdir(tmp_path)

    def go(*argv, key="write"):
        monkeypatch.setenv("CRM_KEY", keys.get(key, key))
        code = crm.main(list(argv))
        out = capsys.readouterr()
        return code, out.out, out.err

    go.sent = sent
    return go


def test_every_openapi_operation_gets_one_command(client):
    spec = client.get("/openapi.json").json()
    ops = crm.operations(spec)
    expected = sum(1 for p, item in spec["paths"].items() if p.startswith("/api/v1/")
                   for m in item if m in ("get", "post", "put", "patch", "delete"))
    assert len(ops) == expected > 50
    assert not any("openapi" in o["resource"] for o in ops)
    names = [(o["resource"], o["action"]) for o in ops]
    assert len(set(names)) == len(names), "two operations share a command name"
    assert crm.build_parser(ops)


@pytest.mark.parametrize("method,path,name", [
    ("get", "/api/v1/deals", ("deals", "list")),
    ("get", "/api/v1/deals/{deal_id}", ("deals", "get")),
    ("post", "/api/v1/partners", ("partners", "create")),
    ("patch", "/api/v1/partners/{partner_id}", ("partners", "update")),
    ("delete", "/api/v1/deals/{deal_id}", ("deals", "delete")),
    ("put", "/api/v1/deals/{deal_id}/stage", ("deals", "set-stage")),
    ("post", "/api/v1/leads/{lead_id}/convert", ("leads", "convert")),
    ("patch", "/api/v1/partners/{partner_id}/tags", ("partners", "update-tags")),
    ("get", "/api/v1/calls/queue", ("calls", "queue")),
    ("post", "/api/v1/deals/bulk-update", ("deals", "bulk-update")),
    ("post", "/api/v1/leads", ("leads", "ingest")),
])
def test_command_naming(method, path, name):
    assert crm.command_name(method, path) == name


def test_path_query_and_body_mapping(run):
    code, out, err = run("partners", "create", "--name", "Acme Co")
    assert code == 0, err
    assert "name: Acme Co" in out
    code, out, _ = run("partners", "list", "--q", "acme", "--limit", "5")
    assert code == 0 and "Acme Co" in out
    assert "q=acme" in run.sent[-1][1] and "limit=5" in run.sent[-1][1]
    pid = json.loads(run("partners", "list", "--json")[1])["partners"][0]["id"]
    code, out, _ = run("partners", "get", str(pid))
    assert code == 0 and f"id: {pid}" in out
    assert run.sent[-1][1].endswith(f"/api/v1/partners/{pid}")


def test_json_body_from_arg_file_and_stdin(run, tmp_path, monkeypatch):
    assert run("partners", "create", "--data", '{"name": "A"}')[0] == 0
    f = tmp_path / "b.json"
    f.write_text('{"name": "B"}')
    assert run("partners", "create", "--data", f"@{f}")[0] == 0
    monkeypatch.setattr("sys.stdin", io.StringIO('{"name": "C"}'))
    assert run("partners", "create", "--data", "-")[0] == 0
    code, out, _ = run("partners", "create", "--data", '{"name": "D"}', "--name", "E")  # flag wins
    assert code == 0 and "name: E" in out
    names = {p["name"] for p in json.loads(run("partners", "list", "--json")[1])["partners"]}
    assert {"A", "B", "C", "E"} <= names


def test_bad_body_json_is_usage_error(run):
    code, _, err = run("partners", "create", "--data", "{nope")
    assert code == 2 and "JSON" in err


def test_readable_table_and_raw_json(run):
    create_partner("Zed Ltd")
    code, out, _ = run("partners", "list")
    assert code == 0 and out.startswith("partners (1)") and "Zed Ltd" in out and "has_more: false" in out
    code, out, _ = run("partners", "list", "--json")
    assert json.loads(out)["partners"][0]["name"] == "Zed Ltd"


def test_set_stage(run):
    did = create_deal(create_partner("P"), create_service("Consulting", "consulting"))
    code, out, err = run("deals", "set-stage", str(did), "--stage", "won")
    assert code == 0, err
    assert json.loads(run("deals", "get", str(did), "--json")[1])["deal"]["stage"] == "won"


def test_leads_ingest_posts_legacy_route(run, tmp_path):
    f = tmp_path / "leads.json"
    f.write_text(json.dumps({"leads": [{"email": "a@example.com", "name": "A", "source": "t"}]}))
    code, out, err = run("leads", "ingest", str(f))
    assert code == 0, err
    assert run.sent[-1][0] == "POST" and run.sent[-1][1].endswith("/api/v1/leads")
    assert "created" in out


def test_api_error_exits_one_with_code(run):
    code, out, err = run("partners", "get", "99999")
    assert (code, out) == (1, "") and "not_found" in err and "404" in err
    code, _, err = run("partners", "create", "--data", '{"name": 5}')
    assert code == 1 and "validation_error" in err


def test_scope_and_key_errors_are_clear(run):
    code, _, err = run("partners", "create", "--name", "X", key="read")
    assert code == 1 and "insufficient_scope" in err and "403" in err and "scope" in err.lower()
    assert run("partners", "list", key="read")[0] == 0
    code, _, err = run("partners", "list", key="not-a-key")
    assert code == 1 and "invalid_api_key" in err and "401" in err and "CRM_KEY" in err


def test_usage_errors_exit_two(run):
    assert run("nonsense")[0] == 2
    assert run("deals", "nonsense")[0] == 2
    assert run("deals", "get")[0] == 2  # missing positional id
    assert run("deals", "list", "--bogus", "1")[0] == 2
    assert run("deals", "list", "--limit", "abc")[0] == 2
    assert run("deals")[0] == 2  # no action


def test_help_comes_from_openapi(run):
    assert run("help")[0] == 0
    code, out, _ = run("deals", "list", "--help")
    assert code == 0 and "GET /api/v1/deals" in out and "--stage" in out and "--json" in out
    code, out, _ = run("deals", "--help")
    assert code == 0 and "set-stage" in out


def test_non_local_http_url_refused(monkeypatch, capsys):
    monkeypatch.setenv("CRM_KEY", "k")
    for url in ("http://crm.example.com", "http://localhost.evil.com", "ftp://localhost"):
        monkeypatch.setenv("CRM_URL", url)
        assert crm.main(["deals", "list"]) == 2
        assert "https" in capsys.readouterr().err
    for url in ("https://crm.example.com", "http://localhost:8000", "http://127.0.0.1:8000"):
        monkeypatch.setenv("CRM_URL", url)
        assert crm.load_config()[0] == url


def write_config(home, mode=0o600, **cfg):
    d = home / ".config" / "crm"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "config.json"
    f.write_text(json.dumps(cfg))
    f.chmod(mode)


def test_config_comes_from_one_source_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CRM_URL", raising=False)
    monkeypatch.delenv("CRM_KEY", raising=False)
    write_config(tmp_path, url="https://a.example.com/", key="filekey")
    assert crm.load_config() == ("https://a.example.com", "filekey")
    monkeypatch.setenv("CRM_URL", "https://env.example.com")
    with pytest.raises(crm.UsageError, match="both CRM_URL and CRM_KEY"):
        crm.load_config()  # the file's key is never sent to an env URL
    assert crm.main(["deals", "list"]) == 2
    monkeypatch.setenv("CRM_KEY", "envkey")
    assert crm.load_config() == ("https://env.example.com", "envkey")
    monkeypatch.delenv("CRM_URL")
    with pytest.raises(crm.UsageError):
        crm.load_config()  # env key with the file's URL is a mix too


def test_loose_config_file_warns(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CRM_URL", raising=False)
    monkeypatch.delenv("CRM_KEY", raising=False)
    write_config(tmp_path, mode=0o644, url="https://a.example.com", key="k")
    crm.load_config()
    assert "chmod 600" in capsys.readouterr().err
    write_config(tmp_path, mode=0o600, url="https://a.example.com", key="k")
    crm.load_config()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("url", ["https://x.example.com?a=1", "https://x.example.com/#frag", "https:///nohost"])
def test_url_with_query_or_fragment_refused(url, monkeypatch):
    monkeypatch.setenv("CRM_URL", url)
    monkeypatch.setenv("CRM_KEY", "k")
    with pytest.raises(crm.UsageError):
        crm.load_config()


def test_ipv6_loopback_allowed(monkeypatch):
    monkeypatch.setenv("CRM_URL", "http://[::1]:8000")
    monkeypatch.setenv("CRM_KEY", "k")
    assert crm.load_config()[0] == "http://[::1]:8000"


def test_missing_config_exits_two(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CRM_URL", raising=False)
    monkeypatch.delenv("CRM_KEY", raising=False)
    assert crm.main(["deals", "list"]) == 2
    assert "CRM_URL" in capsys.readouterr().err


def test_key_is_never_taken_from_argv(run, keys):
    assert run("partners", "list", "--key", keys["write"])[0] == 2
    assert run("partners", "list", "--api-key", keys["write"])[0] == 2
    run("partners", "list")
    _, url, headers = run.sent[-1]
    assert headers["X-API-Key"] == keys["write"] and keys["write"] not in url


def test_spec_cached_until_refresh(run):
    fetches = lambda: sum(1 for _, u, _ in run.sent if u.endswith("/api/v1/openapi.json"))
    run("partners", "list")
    run("partners", "list")
    assert fetches() == 1
    run("partners", "list", "--refresh")
    assert fetches() == 2


def test_inject_leads_http_uses_crm_key(monkeypatch, capsys):
    mod = load_script("inject_leads")
    monkeypatch.delenv("CRM_KEY", raising=False)
    assert mod.http_key() == ""
    monkeypatch.setenv("CRM_API_KEY", "old")
    assert mod.http_key() == ""
    monkeypatch.setenv("CRM_KEY", "new")
    assert mod.http_key() == "new"


# --- review fixes: redirects, arrays, stale schema, output safety -----------

import shlex
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer


class _Recorder(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.command, self.path, dict(self.headers)))
        self.send_response(200)
        self.end_headers()

    do_POST = do_GET

    def log_message(self, *args):
        pass


class _Redirector(_Recorder):
    """Serves the schema, answers every other request with a redirect to the other server."""

    def do_GET(self):
        self.server.seen.append((self.command, self.path, dict(self.headers)))
        if self.path == "/api/v1/openapi.json" and self.server.schema_ok:
            body = self.server.spec
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(self.server.status)
        self.send_header("Location", self.server.target + self.path)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_GET


@pytest.fixture()
def redirecting(client, keys, tmp_path, monkeypatch):
    """(redirector, target servers). The real crm.http runs; nothing is stubbed."""
    spec = client.get("/api/v1/openapi.json", headers={"X-API-Key": keys["read"]}).content
    target = HTTPServer(("127.0.0.1", 0), _Recorder)
    target.seen = []
    redirector = HTTPServer(("127.0.0.1", 0), _Redirector)
    redirector.seen, redirector.spec, redirector.schema_ok = [], spec, True
    redirector.target = f"http://127.0.0.1:{target.server_port}"
    for s in (target, redirector):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CRM_URL", f"http://127.0.0.1:{redirector.server_port}")
    monkeypatch.setenv("CRM_KEY", keys["write"])
    yield redirector, target
    for s in (target, redirector):
        s.shutdown()
        s.server_close()


@pytest.mark.parametrize("status", [302, 307])
@pytest.mark.parametrize("argv", [["deals", "list"], ["partners", "create", "--name", "x"]])
def test_redirect_is_an_error_and_the_key_goes_nowhere_else(redirecting, status, argv, capsys, keys):
    redirector, target = redirecting
    redirector.status = status
    assert crm.main(argv) == 1
    err = capsys.readouterr().err
    assert "redirect" in err and str(status) in err and f":{target.server_port}" in err
    assert target.seen == []
    assert keys["write"] not in err


def test_redirected_schema_fetch_fails_too(redirecting, capsys):
    redirector, target = redirecting
    redirector.status, redirector.schema_ok = 302, False
    assert crm.main(["deals", "list"]) == 1
    assert target.seen == []


@pytest.mark.parametrize("status", [301, 302, 307])
def test_inject_leads_http_refuses_redirects(redirecting, capsys, monkeypatch, status):
    redirector, target = redirecting
    redirector.status = status
    mod = load_script("inject_leads")
    monkeypatch.setenv("CRM_KEY", "secret")
    fixture = REPO / "tests" / "fixtures" / "leads" / "example.json"
    assert mod.run(["--http", f"http://127.0.0.1:{redirector.server_port}", str(fixture)]) == 1
    assert "redirect" in capsys.readouterr().err
    assert target.seen == [], "the other host must receive nothing"


def test_inject_leads_http_refuses_remote_http(redirecting, capsys, monkeypatch):
    redirector, target = redirecting
    redirector.status = 307
    mod = load_script("inject_leads")
    monkeypatch.setenv("CRM_KEY", "secret")
    fixture = REPO / "tests" / "fixtures" / "leads" / "example.json"
    assert mod.run(["--http", f"http://127.0.0.1:{redirector.server_port}", str(fixture)]) == 1
    assert "redirect" in capsys.readouterr().err and target.seen == []
    assert mod.run(["--http", "http://crm.example.com", str(fixture)]) == 1
    assert "refusing" in capsys.readouterr().err


def test_non_2xx_is_never_success(run, monkeypatch):
    run("partners", "list")  # prime the schema cache
    monkeypatch.setattr(crm, "http", lambda *a, **k: (304, b"", {}))
    assert crm.main(["partners", "list"]) == 1


def test_array_query_flag_repeats(run):
    assert run("partners", "list", "--tag", "hot", "--tag", "cold")[0] == 0
    assert run.sent[-1][1].endswith("?tag=hot&tag=cold")
    assert run("deals", "list", "--tag", "hot")[0] == 0 and run.sent[-1][1].endswith("?tag=hot")


def test_array_body_flag_repeats_or_takes_json(run):
    from app.services.partner_tags import tags_for_partner
    pid = create_partner("Tagged")
    assert run("partners", "update-tags", str(pid), "--add-tags", "hot", "--add-tags", "east")[0] == 0
    assert run("partners", "update-tags", str(pid), "--add-tags", '["cold"]')[0] == 0
    assert {"hot", "east", "cold"} <= set(tags_for_partner(pid))


def test_control_characters_are_cleaned_in_table_keys_and_error_lines(capsys):
    out = crm.render({"k\x1b[31m": [{"na\x1bme": "v"}], "plain\x1b": "x"})
    assert "\x1b" not in out and "na me" in out
    crm.report_error(400, {"error": "bad\x1b[31mcode", "message": "m\x1b]0;t\x07"}, "", {})
    err = capsys.readouterr().err
    assert "\x1b" not in err and "\x07" not in err
    crm.report_error(500, None, "text\x1b[2J", {})
    assert "\x1b" not in capsys.readouterr().err


def test_bidi_and_zero_width_characters_are_cleaned():
    assert crm.clean("a‮b⁦c⁩d​e‏f") == "a b c d e f"


def test_inject_leads_cleans_the_redirect_location():
    mod = load_script("inject_leads")
    assert mod._CONTROL.sub(" ", "http://x/\x1b[31m‮") == "http://x/ [31m "


def test_unexpected_3xx_is_not_called_a_redirect(capsys):
    crm.report_error(304, None, "", {"location": "http://other"})
    err = capsys.readouterr().err
    assert "unexpected" in err and "redirect" not in err
    crm.report_error(302, None, "", {"location": "http://other"})
    assert "redirect to http://other" in capsys.readouterr().err
    crm.report_error(404, {"error": "not_found"}, "", {})
    assert "added or removed recently" in capsys.readouterr().err


def test_body_field_named_help_is_reachable_only_with_data():
    props = {"help": {"type": "string"}, "json": {"type": "string"}, "name": {"type": "string"}}
    spec = {"paths": {"/api/v1/things": {"post": {
        "summary": "Make a thing",
        "requestBody": {"content": {"application/json": {"schema": {"type": "object", "properties": props}}}},
    }}}, "components": {}}
    parser = crm.build_parser(crm.operations(spec))  # does not raise on the clash
    args = parser.parse_args(["things", "create", "--name", "n", "--data", '{"help": "me"}'])
    assert crm.build_request(args, BASE)[2] == {"help": "me", "name": "n"}
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["things", "create", "--help"])
    assert exc.value.code == 0


def test_body_field_named_body_keeps_its_flag(run):
    did = create_deal(create_partner("P"), create_service("Consulting", "consulting"))
    code, _, err = run("activities", "create", "--deal-id", str(did), "--type", "note", "--body", "Asked for a quote")
    assert code == 0, err


def test_unknown_command_refreshes_the_schema_once(run, tmp_path):
    fetches = lambda: sum(1 for _, u, _ in run.sent if u.endswith("/api/v1/openapi.json"))
    run("partners", "list")
    cache = next((tmp_path / ".cache" / "crm").glob("openapi-*.json"))
    spec = json.loads(cache.read_text())
    spec["paths"] = {p: v for p, v in spec["paths"].items() if not p.startswith("/api/v1/calls")}
    cache.write_text(json.dumps(spec))
    assert run("calls", "queue")[0] == 0
    assert fetches() == 2
    assert run("calls", "nonsense")[0] == 2
    assert fetches() == 3  # one refresh, then argparse reports the bad command


def test_404_hints_at_refresh(run):
    code, _, err = run("partners", "get", "99999")
    assert code == 1 and "--refresh" in err


def test_429_prints_retry_after(capsys):
    crm.report_error(429, {"error": "rate_limited"}, "", {"retry-after": "7"})
    assert "retry after 7 s" in capsys.readouterr().err


def test_control_characters_never_reach_the_terminal(run):
    create_partner("Evil\r\x1b[31mRED\x1b[0m\tTab\x9b")
    code, out, _ = run("partners", "list")
    assert code == 0 and "RED" in out
    assert not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", out) and "\t" not in out
    pid = json.loads(run("partners", "list", "--json")[1])["partners"][0]["id"]
    out = run("partners", "get", str(pid))[1]
    assert "\x1b" not in out and "\t" not in out and "\r" not in out
    assert crm.clean("a\x00b\x7fc\x85d\ne") == "a b c d e"


def test_validation_details_are_printed(run):
    code, _, err = run("partners", "create", "--data", '{"name": 5}')
    assert code == 1 and "details:" in err and "name" in err


def test_nullable_int_flag_is_checked_and_resolve_picks_the_real_type(run):
    assert run("deals", "list", "--partner-id", "abc")[0] == 2
    assert crm.resolve({"anyOf": [{"type": "null"}, {"type": "integer"}]}, {}) == {"type": "integer"}


def test_path_params_are_fully_quoted(run):
    run("tags", "delete", "a/b c")
    assert run.sent[-1][1].endswith("/api/v1/tags/a%2Fb%20c")


def test_booleans_are_sent_lowercase(run):
    assert run("deals", "list", "--due-only", "true")[0] == 0
    assert run.sent[-1][1].endswith("?due_only=true")
    run("deals", "list", "--include-lost", "false")
    assert run.sent[-1][1].endswith("?include_lost=false")


def test_a_command_with_a_body_sends_an_empty_object_by_default(client):
    parser = crm.build_parser(crm.operations(client.get("/openapi.json").json()))
    args = parser.parse_args(["leads", "convert", "5"])
    assert crm.build_request(args, BASE)[2] == {}
    args = parser.parse_args(["deals", "get", "5"])
    assert crm.build_request(args, BASE)[2] is None


def test_help_and_usage_names(run, capsys, monkeypatch, tmp_path):
    code, out, _ = run("help", "deals")
    assert code == 0 and "set-stage" in out and "list" in out
    code, out, _ = run("deals", "list", "--help")
    assert "--stage STAGE" in out and "Q__" not in out and "B__" not in out
    code, out, _ = run("partners", "update-tags", "--help")
    assert "--add-tags ADD_TAGS" in out and "repeat" in out
    # no config at all: static usage, exit 0
    monkeypatch.setenv("HOME", str(tmp_path / "empty"))
    monkeypatch.delenv("CRM_URL", raising=False)
    monkeypatch.delenv("CRM_KEY", raising=False)
    assert crm.main(["help"]) == 0
    out = capsys.readouterr().out
    assert "CRM_URL" in out and "chmod 600" in out
    assert crm.main([]) == 0


def test_documented_workflows_run(run, tmp_path, monkeypatch):
    """Every `crm ...` line in docs/CLI.md's workflows block runs against the app and succeeds."""
    from app.services.catalog import create_service
    from app.services.leads import ingest_lead
    service_id = create_service("Web design", "web-design")
    for i in range(8):
        create_partner(f"Partner {i}")
    for _ in range(4):
        create_deal(1, service_id)
    assert ingest_lead({"email": "lead@example.com", "name": "Lead", "source": "t", "service_slug": "web-design"})["status"] == "created"
    for _ in range(7):
        create_deal(1, service_id)
    (tmp_path / "leads.json").write_text(json.dumps({"leads": [{"email": "n@example.com", "name": "N", "source": "t"}]}))
    (tmp_path / "changes.json").write_text(json.dumps({"deal_ids": [1], "next_action": "Call"}))
    doc = (REPO / "docs" / "CLI.md").read_text()
    block = doc.split("## Common workflows")[1].split("```bash")[1].split("```")[0]
    ran = 0
    for line in block.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        stdin = None
        if line.startswith("echo "):
            echo, line = line.split(" | ", 1)
            stdin = shlex.split(echo)[1]
        argv = shlex.split(line, comments=True)
        assert argv[0] == "crm", line
        if stdin is not None:
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code, out, err = run(*argv[1:])
        assert code == 0, f"{line}\n{err}"
        ran += 1
    assert ran >= 12
