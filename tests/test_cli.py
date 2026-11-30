"""scripts/crm.py run against the real app: its HTTP call is routed to a TestClient."""
import importlib.util
import io
import json
from pathlib import Path

import pytest

from app.services import api_keys
from app.services.auth import create_user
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
        return resp.status_code, resp.content

    monkeypatch.setattr(crm, "http", fake_http)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CRM_URL", BASE)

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
    assert run("partners", "create", "--body", '{"name": "A"}')[0] == 0
    f = tmp_path / "b.json"
    f.write_text('{"name": "B"}')
    assert run("partners", "create", "--body", f"@{f}")[0] == 0
    monkeypatch.setattr("sys.stdin", io.StringIO('{"name": "C"}'))
    assert run("partners", "create", "--body", "-")[0] == 0
    code, out, _ = run("partners", "create", "--body", '{"name": "D"}', "--name", "E")  # flag wins
    assert code == 0 and "name: E" in out
    names = {p["name"] for p in json.loads(run("partners", "list", "--json")[1])["partners"]}
    assert {"A", "B", "C", "E"} <= names


def test_bad_body_json_is_usage_error(run):
    code, _, err = run("partners", "create", "--body", "{nope")
    assert code == 2 and "JSON" in err


def test_readable_table_and_raw_json(run):
    create_partner("Zed Ltd")
    code, out, _ = run("partners", "list")
    assert code == 0 and out.startswith("partners (1)") and "Zed Ltd" in out and "has_more: false" in out
    code, out, _ = run("partners", "list", "--json")
    assert json.loads(out)["partners"][0]["name"] == "Zed Ltd"


def test_set_stage(run):
    did = create_deal(create_partner("P"), "D")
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
    code, _, err = run("partners", "create", "--body", '{"name": 5}')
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


def test_config_file_and_env_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CRM_URL", raising=False)
    monkeypatch.delenv("CRM_KEY", raising=False)
    cfg = tmp_path / ".config" / "crm"
    cfg.mkdir(parents=True)
    (cfg / "config.json").write_text('{"url": "https://a.example.com/", "key": "filekey"}')
    assert crm.load_config() == ("https://a.example.com", "filekey")
    monkeypatch.setenv("CRM_KEY", "envkey")
    assert crm.load_config()[1] == "envkey"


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
    fetches = lambda: sum(1 for _, u, _ in run.sent if u.endswith("/openapi.json"))
    run("partners", "list")
    run("partners", "list")
    assert fetches() == 1
    run("partners", "list", "--refresh")
    assert fetches() == 2


def test_inject_leads_http_uses_crm_key(monkeypatch, capsys):
    mod = load_script("inject_leads")
    monkeypatch.delenv("CRM_KEY", raising=False)
    monkeypatch.delenv("CRM_API_KEY", raising=False)
    assert mod.http_key() == ""
    monkeypatch.setenv("CRM_API_KEY", "old")
    assert mod.http_key() == "old" and "deprecated" in capsys.readouterr().err
    monkeypatch.setenv("CRM_KEY", "new")
    assert mod.http_key() == "new" and capsys.readouterr().err == ""
