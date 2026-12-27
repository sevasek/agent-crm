"""Real-browser checks: button layout on every page, menus on a phone, and
the contrast of controls whose colours come from vendor CSS.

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

from app.services.partners import create_partner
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
    # Its edit page has Save, Cancel, Disable and Delete.
    saved, error = create_automation("Follow up", "won", actions=[
        {"type": "delegated_task", "title": "Call", "owner": "agent"}])
    assert error is None
    measured = set()
    problems = []
    edit = f"/definitions/automations/{saved['id']}/edit"
    for path in [*_static_get_paths(logged_in_client.app), edit]:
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
    assert {"/settings", "/definitions/stages", edit} <= measured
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
    for menu, rows in zip(menus, (2, 4)):
        assert menu["overflow"] <= 0
        assert len({item["top"] for item in menu["items"]}) == rows
        assert all(i["right"] <= 390 and i["height"] >= 24 and not i["cut"] for i in menu["items"])


# WCAG contrast of an element's text and border against the nearest opaque
# background, read back through a canvas so any colour syntax works.
CONTRAST_JS = """(els) => {
  const cv = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
  const px = c => { cv.clearRect(0, 0, 1, 1); cv.fillStyle = c; cv.fillRect(0, 0, 1, 1);
                    return [...cv.getImageData(0, 0, 1, 1).data]; };
  const lin = v => (v /= 255) <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  const lum = c => 0.2126 * lin(c[0]) + 0.7152 * lin(c[1]) + 0.0722 * lin(c[2]);
  const ratio = (a, b) => (Math.max(lum(a), lum(b)) + 0.05) / (Math.min(lum(a), lum(b)) + 0.05);
  const bg = e => { for (; e; e = e.parentElement) {
    const c = px(getComputedStyle(e).backgroundColor); if (c[3] === 255) return c; }
    return px('Canvas'); };
  return els.map(e => { const s = getComputedStyle(e); return {
    what: `${e.tagName} ${e.className} ${e.name || ''} ${e.textContent.trim().slice(0, 20)}`,
    text: ratio(px(s.color), bg(e)),
    border: parseFloat(s.borderTopWidth) ? ratio(px(s.borderTopColor), bg(e.parentElement)) : 0,
    inner: ratio(px(s.borderTopColor), bg(e)),
    edge: px(s.borderTopColor).slice(0, 3),
    tick: ratio(px('#fff'), bg(e)),
    bg: bg(e).slice(0, 3),
  }; });
}"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_open_partner_picker_is_readable(page, scheme):
    create_partner("Jane Doe")
    create_partner("John Smith")
    page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
    page.goto("/crm/deals/new")

    def measure(selector):
        found = page.eval_on_selector_all(selector, CONTRAST_JS)
        assert found, selector
        return found

    closed_bg = measure(".ts-control")[0]["bg"]
    page.click(".ts-control")
    page.wait_for_selector(".ts-wrapper.input-active.dropdown-active")
    page.wait_for_timeout(300)  # Pico fades colours in
    control = measure(".ts-control")[0]
    assert control["bg"] == closed_bg
    page.fill(".dropdown-input", "J")
    page.wait_for_selector(".ts-dropdown .highlight")
    for item in [control, *measure(".ts-dropdown, .ts-dropdown .option, .dropdown-input")]:
        assert item["text"] >= 4.5, item
    for item in [control, *measure(".ts-dropdown, .dropdown-input")]:
        assert item["border"] >= 3, item


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_a_field_with_an_error_stands_out(page, scheme):
    """A plain field and the partner picker, at rest and in use: outlined in
    the error colour, visible against the page and against the field."""
    create_partner("Jane Doe")
    page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
    page.goto("/crm/deals/new")
    # Nothing chosen, past the browser's own check: the server rejects it.
    with page.expect_navigation():
        page.eval_on_selector("#partner_id", "e => { e.form.noValidate = true; e.form.requestSubmit(); }")
    page.wait_for_selector('.ts-control[aria-invalid="true"]')  # built by app.js

    def check(selector):
        page.wait_for_timeout(300)  # Pico fades colours in
        found = page.eval_on_selector_all(f'{selector}[aria-invalid="true"]', CONTRAST_JS)
        assert found, selector
        error = page.evaluate("""() => { const p = document.createElement('p');
            p.style.cssText = 'color: var(--error); border: 1px solid'; document.body.append(p);
            const [shown] = (%s)([p]); p.remove(); return shown.edge; }""" % CONTRAST_JS)
        for item in found:
            assert item["edge"] == error, item
            assert item["border"] >= 3 and item["inner"] >= 3, item

    check("#service_id")
    page.focus("#service_id")
    check("#service_id")
    check(".ts-control")
    page.click(".ts-control")
    page.wait_for_selector(".ts-wrapper.dropdown-active")
    check(".ts-control")
    check(".dropdown-input")
    # Pico's error icon would be tiled behind the text.
    assert page.eval_on_selector(".dropdown-input", "e => getComputedStyle(e).backgroundImage") == "none"


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_ticked_boxes_are_visible(page, scheme):
    page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
    page.goto("/definitions/icp/new")
    box = page.locator("input[type=checkbox]:checked").last
    for invalid in (False, True):
        if invalid:
            box.evaluate("e => { e.blur(); e.setAttribute('aria-invalid', 'true'); }")
        for focused in (False, True):
            if focused:
                box.focus()
            page.wait_for_timeout(300)
            shown = box.evaluate(f"e => ({CONTRAST_JS})([e])")[0]
            assert shown["tick"] >= 3 and shown["border"] >= 3, (invalid, focused, shown)


def test_a_browser_without_light_dark_stays_readable_in_dark_mode(page):
    """Serves the stylesheet as such a browser reads it: the function is
    unknown and the @supports block applies."""
    def old_browser(route):
        css = route.fetch().text()
        css = css.replace("@supports not (color: light-dark(#000, #fff))", "@supports (color: red)")
        route.fulfill(body=css.replace("light-dark(", "unknown("), content_type="text/css")

    page.route("**/static/style.css", old_browser)
    page.emulate_media(color_scheme="dark", reduced_motion="reduce")
    for path in ("/crm/deals/new", "/definitions/icp/new", "/crm/pipeline"):
        page.goto(path)
        for item in page.eval_on_selector_all(
                "h1, p, th, label, main a, nav a, button, input:not([type=hidden], [type=checkbox]), select", CONTRAST_JS):
            assert item["text"] >= 4.5, (path, item)
        for item in page.eval_on_selector_all("main input:not([type=hidden]), main select", CONTRAST_JS):
            assert item["border"] == 0 or item["border"] >= 3, (path, item)
    page.goto("/definitions/icp")
    page.keyboard.press("Tab")
    page.keyboard.press("Tab")
    ring = page.evaluate("getComputedStyle(document.activeElement).outline")
    assert "2px" in ring and "solid" in ring
