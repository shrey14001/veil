"""End-to-end on MockClaude: the same unmodified extension, on a claude.ai-shaped site.

claude.ai differs from ChatGPT where it matters for leaks: text files are read in the browser
and sent inline (attachments[].extracted_content), other files go up as multipart FormData, the
user text is a `prompt` field, and the copy button uses clipboard.write(). Each is covered here.

Needs: `playwright install chromium`. Run: pytest -m e2e
"""
import json
import subprocess
import sys
import time

import httpx
import pytest

from conftest import DATA, ROOT, find_leaks
from test_extension_e2e import COMPANION, EXT, _up, _wait, confirm_review

pytestmark = pytest.mark.e2e
MOCK = "http://localhost:8791"


@pytest.fixture(scope="module")
def servers(tmp_path_factory):
    import os

    procs = []
    if not _up(COMPANION + "/v1/health"):
        env = {**os.environ, "VEIL_HOME": str(tmp_path_factory.mktemp("veilhome")), "VEIL_LOG_BACKEND": "sqlite"}
        procs.append(subprocess.Popen([sys.executable, "-m", "veil.cli", "serve"], cwd=ROOT, env=env))
        _wait(COMPANION + "/v1/health")
    if not _up(MOCK + "/mock/received"):
        procs.append(subprocess.Popen([sys.executable, str(ROOT / "tests/mockclaude/server.py")], cwd=ROOT))
        _wait(MOCK + "/mock/received")
    httpx.post(MOCK + "/mock/reset")
    yield
    for p in procs:
        p.terminate()


@pytest.fixture(scope="module")
def browser(servers, tmp_path_factory):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(tmp_path_factory.mktemp("profile")), channel="chromium", headless=True,
            args=[f"--disable-extensions-except={EXT}", f"--load-extension={EXT}"],
        )
        ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=MOCK)
        sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker", timeout=15000)
        page = ctx.new_page()
        page.goto(MOCK)
        page.wait_for_function("() => document.querySelector('veil-ui')", timeout=15000)
        time.sleep(1.0)
        yield ctx, page, sw
        ctx.close()


def received(kind=None):
    rows = httpx.get(MOCK + "/mock/received").json()
    return [r for r in rows if kind is None or r["kind"] == kind]


def wait_reply(page, n):
    page.wait_for_function(
        f"""() => document.querySelectorAll('[data-testid=assistant-message]').length >= {n}
            && !document.querySelector('[data-is-streaming=true]')""", timeout=30000)
    time.sleep(0.8)
    return page.eval_on_selector_all("[data-testid=assistant-message]", "els => els[els.length-1].innerText")


def test_pill_says_claude(browser):
    ctx, page, sw = browser
    assert page.evaluate("() => document.querySelector('veil-ui') !== null")
    state = sw.evaluate("async () => (await fetch('http://127.0.0.1:8765/v1/health')).ok")
    assert state


def test_typed_prompt_redacted_and_reply_rehydrated(browser):
    ctx, page, sw = browser
    page.click("[data-testid=chat-input]")
    page.keyboard.type("Please call Ramesh Iyer on 98765 43210 or mail ramesh.iyer@example.com about the overdue EMI.")
    page.keyboard.press("Enter")
    shown = wait_reply(page, 1)
    body = received("completion")[-1]["body"]
    assert "Ramesh" not in body and "98765" not in body and "ramesh.iyer@" not in body
    assert "PERSON_" in json.loads(body)["prompt"] and "PHONE_" in body and "EMAIL_" in body
    assert "Ramesh Iyer" in shown and "PERSON_0" not in shown and "Person 1" not in shown
    assert "PERSON_999" in shown  # invented token left alone, not guessed


def test_csv_sent_inline_is_redacted(browser, ground_truth):
    """claude.ai reads text files in the page and sends them inside the chat request."""
    ctx, page, sw = browser
    page.set_input_files("[data-testid=file-upload]", str(DATA / "customers.csv"))
    confirm_review(page, "() => window.__uploads.includes('inline')")
    page.click("[data-testid=chat-input]")
    page.keyboard.type("Who are the top 3 customers by overdue amount?")
    page.keyboard.press("Enter")
    shown = wait_reply(page, 2)
    body = json.loads(received("completion")[-1]["body"])
    inline = body["attachments"][0]["extracted_content"]
    assert "PERSON_" in inline and find_leaks(json.dumps(body), ground_truth) == []
    assert "PERSON_0" not in shown


def test_xlsx_formdata_upload_is_redacted_first_time(browser, ground_truth):
    """Other files go up as multipart FormData the moment they are picked; the first try must pass."""
    ctx, page, sw = browser
    before = len(received("upload"))
    page.set_input_files("[data-testid=file-upload]", str(DATA / "customers.xlsx"))
    confirm_review(page, "() => window.__uploads.some(s => typeof s === 'number')")
    assert [s for s in page.evaluate("() => window.__uploads") if s != "inline"] == [200]
    ups = received("upload")[before:]
    assert len(ups) == 1 and "PERSON_" in ups[0]["body"] and find_leaks(ups[0]["body"], ground_truth) == []
    page.click("[data-testid=chat-input]")
    page.keyboard.type("Summarise this sheet.")
    page.keyboard.press("Enter")
    assert "PERSON_0" not in wait_reply(page, 3)


def test_unapproved_formdata_upload_is_blocked(browser):
    ctx, page, sw = browser
    n = len(received("upload"))
    status = page.evaluate("""() => { const fd = new FormData(); fd.append('file', new File(['Ramesh Iyer 9876543210'], 'raw.txt'));
        return fetch('/api/org-1/upload', {method: 'POST', body: fd}).then(r => r.status); }""")
    assert status == 451
    assert len(received("upload")) == n


def test_backstop_redacts_completion_that_bypasses_the_composer(browser):
    ctx, page, sw = browser
    page.evaluate("""() => fetch('/api/organizations/org-1/chat_conversations/conv-1/completion', {method: 'POST',
        headers: {'content-type': 'application/json'},
        body: JSON.stringify({prompt: 'Escalate Priya Nair, PAN ABCPN1234K', attachments: [{file_name: 'n.txt', extracted_content: 'Priya Nair 98201 44321'}], files: []})})
        .then(r => r.text())""")
    body = received("completion")[-1]["body"]
    assert "Priya" not in body and "ABCPN1234K" not in body and "98201" not in body


def test_copy_button_gets_real_values(browser):
    ctx, page, sw = browser
    page.locator("[data-testid=action-bar-copy]").first.click()
    time.sleep(1.5)
    clip = page.evaluate("() => navigator.clipboard.readText()")
    assert "Ramesh Iyer" in clip and "PERSON_0" not in clip


def test_network_audit_saw_no_raw_pii(browser):
    ctx, page, sw = browser
    time.sleep(1.5)
    state = sw.evaluate("async () => chrome.storage.session.get(null)")
    tabs = [v for k, v in state.items() if k.startswith("tab:")]
    assert tabs and sum(t["audit"]["checked"] for t in tabs) >= 4
    assert sum(t["audit"]["leaks"] for t in tabs) == 0
    r = httpx.get(COMPANION + "/api/logs/search", params={"source": "extension", "site": "mockclaude"}).json()
    assert r["total"] >= 1
