"""
Browser tests for the web GUI: click through the real frontend in headless Chromium.
Skipped when Playwright's Chromium is not installed (python -m playwright install chromium).
"""

import json
import socket
import threading
import time
import urllib.request

import pytest

from src import settings as settings_mod
from src.web.app import create_app

sync_api = pytest.importorskip("playwright.sync_api")


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch):
    """Ignore the developer's real .env."""
    monkeypatch.setattr(settings_mod, "load_dotenv", lambda *a, **k: None)
    import src.store as store_mod
    monkeypatch.setattr(store_mod, "load_dotenv", lambda *a, **k: None)
    for f in settings_mod.FIELDS:
        if f.env:
            monkeypatch.delenv(f.env, raising=False)
    monkeypatch.delenv("INSTAGRAM_SESSION_ID", raising=False)


@pytest.fixture
def gui(tmp_path):
    """A live GUI server on a free port, with its own data dir and the tour already seen."""
    import uvicorn

    (tmp_path / "ui.json").write_text(json.dumps({"tour_seen": True}))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(str(tmp_path)), host="127.0.0.1", port=port,
                                           log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(f"{base}/api/meta")
            break
        except OSError:
            time.sleep(0.05)
    yield base
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def page(gui):
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except sync_api.Error as e:
            pytest.skip(f"Chromium for Playwright not available: {str(e).splitlines()[0]}")
        pg = browser.new_page()
        pg.writes = []
        pg.on("request", lambda r: "/api/" in r.url and r.method != "GET"
              and pg.writes.append(f"{r.method} {r.url.split('/api', 1)[1]}"))
        yield pg
        browser.close()


def api(base, path, method="GET", body=None):
    req = urllib.request.Request(f"{base}/api{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "X-Requested-With": "crawler-gui"})
    return json.load(urllib.request.urlopen(req))


def visit(pg, base, hash_):
    """Navigate inside the single-page app (same document, like clicking the sidebar)."""
    if not pg.url.startswith(base):
        pg.goto(f"{base}/{hash_}")
    else:
        pg.evaluate(f"location.hash = {json.dumps(hash_)}")
    pg.wait_for_selector("#view > *")
    pg.wait_for_timeout(300)


def test_add_account_after_visiting_settings(gui, page):
    visit(page, gui, "#/settings")
    visit(page, gui, "#/accounts")
    page.writes.clear()

    page.click('[data-act="add"]')
    assert page.is_visible("[data-add-form]"), "the 'new account' form closed by itself"
    page.fill("#acc-label", "secondo")
    page.fill("#acc-session", "sessione-di-prova")
    page.click("[data-add-form] button[type=submit]")
    page.wait_for_selector('tr[data-id] .name:text("secondo")')

    assert page.writes == ["POST /accounts"], "a click on the accounts page triggered other views' actions"
    assert [a["label"] for a in api(gui, "/accounts")] == ["secondo"]


def test_deleting_an_account_does_not_touch_the_job_seen_before(gui, page):
    job = api(gui, "/jobs", "POST", {"name": "job di prova", "usernames": "someone"})
    account = api(gui, "/accounts", "POST", {"label": "primo", "session_id": "sessione-di-prova"})
    visit(page, gui, f"#/jobs/{job['id']}")
    visit(page, gui, "#/accounts")
    page.writes.clear()

    page.click(f'tr[data-id="{account["id"]}"] [data-act="delete"]')
    page.click("#dialog button[value=ok]")
    page.wait_for_selector("tr[data-id]", state="detached")

    assert page.writes == [f"DELETE /accounts/{account['id']}"]
    assert [j["id"] for j in api(gui, "/jobs")] == [job["id"]]
