"""Real-browser layout check for button-like controls on every page.

test_button_sizing.py only greps style.css, so it can't see a rule being
overridden by a more specific one (e.g. .btn-secondary's anchor margin
winning over Pico's <button> margin on Settings). This renders each
parameter-less, logged-in GET page in Chromium and measures.

Skipped when Playwright or Chromium isn't installed (`pip install -r
requirements-dev.txt && playwright install chromium`; a system `chromium`
also works). In CI a browser that won't start is a failure, not a skip.
"""
import os
import shutil
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from app.services.stage_automations import create_automation

playwright_sync = pytest.importorskip("playwright.sync_api")

# Intentionally different: oversized call tap target.
OPT_OUT = ".btn-tel-big"

MEASURE_JS = """(optOut) => {
  const out = [];
  for (const e of document.querySelectorAll('main button, main .btn, main .btn-secondary')) {
    if (e.matches(optOut)) continue;
    const r = e.getBoundingClientRect();
    if (!r.width || !r.height) continue;            // hidden
    out.push({
      label: (e.textContent || e.getAttribute('aria-label') || '').trim().slice(0, 40),
      height: r.height,
      // last control of a form sitting directly in <main> or in a card there
      standalone: e.matches(':is(main, main > article) > form > button:last-child'),
      marginBottom: parseFloat(getComputedStyle(e).marginBottom),
    });
  }
  return out;
}"""


@pytest.fixture()
def base_url(logged_in_client):
    """The test's app on a real port, since a browser can't use TestClient."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    # lifespan off: logged_in_client's TestClient already ran it.
    server = uvicorn.Server(uvicorn.Config(
        logged_in_client.app, log_level="error", lifespan="off"))
    thread = threading.Thread(target=server.run, args=([sock],), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "test server did not start"
    yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    server.should_exit = True
    thread.join(timeout=5)
    sock.close()


@pytest.fixture()
def page(base_url, logged_in_client):
    """A logged-in Chromium page; relative URLs resolve to the test server."""
    with playwright_sync.sync_playwright() as p:
        bundled = Path(p.chromium.executable_path).exists()
        try:
            browser = p.chromium.launch(
                executable_path=None if bundled else shutil.which("chromium"))
        except playwright_sync.Error as exc:
            if os.getenv("CI"):
                raise
            pytest.skip(f"Chromium unavailable: {exc}")
        ctx = browser.new_context(
            base_url=base_url, viewport={"width": 1000, "height": 900})
        ctx.add_cookies([{
            "name": "session",
            "value": logged_in_client.cookies["session"],
            "url": base_url,
        }])
        yield ctx.new_page()
        browser.close()


def _static_get_paths(app):
    """Parameter-less GET pages, from the OpenAPI schema (FastAPI's
    app.routes no longer lists included routers' routes directly)."""
    return sorted(
        path for path, ops in app.openapi()["paths"].items()
        if "get" in ops and "{" not in path
        and not path.startswith(("/api/", "/health"))
        and "logout" not in path
    )


def test_buttons_are_uniform_on_every_page(page, logged_in_client):
    # A saved automation is a card with its own Save, Disable and Delete forms.
    _, error = create_automation("Follow up", "won", actions=[
        {"type": "delegated_task", "title": "Call", "owner": "agent"}])
    assert error is None
    measured = set()
    problems = []
    for path in _static_get_paths(logged_in_client.app):
        resp = page.goto(path)
        assert resp.status == 200, f"{path}: {resp.status}"
        ctrls = page.evaluate(MEASURE_JS, OPT_OUT)
        if not ctrls:
            continue
        measured.add(path)
        for key, group in (
            ("height", ctrls),
            ("marginBottom", [c for c in ctrls if c["standalone"]]),
        ):
            for c in group:
                if abs(c[key] - group[0][key]) > 0.5:
                    problems.append(
                        f'{path}: "{c["label"]}" {key} {c[key]:.1f} != '
                        f'{group[0][key]:.1f} of "{group[0]["label"]}"')
    # Guards against passing because nothing was rendered or logged in.
    assert {"/settings", "/definitions/stages", "/definitions/automations"} <= measured
    assert not problems, "\n".join(problems)


def test_menus_fit_a_phone(page):
    """At 390px the bar and the Settings menu line up in columns, with nothing
    cut off and every target big enough to tap."""
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/definitions/icp")
    menus = page.evaluate("""() => [...document.querySelectorAll('nav')].map(nav => ({
      overflow: nav.scrollWidth - nav.clientWidth,
      items: [...nav.querySelectorAll('a, button')].map(e => {
        const r = e.getBoundingClientRect();
        return {top: Math.round(r.top), right: r.right, height: r.height, cut: e.scrollWidth > e.clientWidth};
      }),
    }))""")
    assert len(menus) == 2
    for menu, rows in zip(menus, (2, 3)):
        assert menu["overflow"] <= 0
        assert len({item["top"] for item in menu["items"]}) == rows
        assert all(i["right"] <= 390 and i["height"] >= 24 and not i["cut"] for i in menu["items"])
