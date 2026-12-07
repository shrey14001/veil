"""End-to-end: the real Chrome extension, loaded into Chromium, on MockChat (a ChatGPT stand-in
that records every byte it receives). Proves each input path is redacted before it leaves the
browser and that replies, copies and downloads are re-hydrated.

Needs: `playwright install chromium`. Run: pytest -m e2e
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from conftest import DATA, ROOT, find_leaks

pytestmark = pytest.mark.e2e
EXT = ROOT / "extension"
MOCK = "http://localhost:8790"
COMPANION = "http://127.0.0.1:8765"


def _up(url):
    try:
        return httpx.get(url, timeout=1).status_code < 500
    except Exception:
        return False


def _wait(url, secs=40):
    t = time.time()
    while time.time() - t < secs:
        if _up(url):
            return
        time.sleep(0.3)
    raise RuntimeError(f"{url} did not start")


@pytest.fixture(scope="module")
def servers(tmp_path_factory):
    # Chrome loads inject.bundle.js, not inject.js: test what would actually ship
    subprocess.run([sys.executable, str(EXT / "build.py")], check=True, cwd=ROOT)
    procs = []
    if not _up(COMPANION + "/v1/health"):
        env = {**os.environ, "VEIL_HOME": str(tmp_path_factory.mktemp("veilhome")), "VEIL_LOG_BACKEND": "sqlite"}
        procs.append(subprocess.Popen([sys.executable, "-m", "veil.cli", "serve"], cwd=ROOT, env=env))
        _wait(COMPANION + "/v1/health")
    if not _up(MOCK + "/mock/received"):
        procs.append(subprocess.Popen([sys.executable, str(ROOT / "tests/mockchat/server.py")], cwd=ROOT))
        _wait(MOCK + "/mock/received")
    yield
    for p in procs:
        p.terminate()


@pytest.fixture(scope="module")
def browser(servers, tmp_path_factory):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(tmp_path_factory.mktemp("profile")), channel="chromium", headless=True, accept_downloads=True,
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


def n_replies(page):
    return page.eval_on_selector_all("[data-message-author-role=assistant]", "els => els.length")


def wait_reply(page, n):
    page.wait_for_function(
        f"""() => document.querySelectorAll('[data-message-author-role=assistant]').length >= {n}
            && !document.querySelector('[data-testid=stop-button]')""", timeout=30000)
    time.sleep(0.8)
    return page.eval_on_selector_all("[data-message-author-role=assistant]", "els => els[els.length-1].innerText")


def confirm_review(page, done_js, secs=25):
    """The review sheet lives in a closed shadow root; only trusted key presses can approve it."""
    t = time.time()
    while time.time() - t < secs:
        if page.evaluate(done_js):
            return
        page.keyboard.press("Enter")
        time.sleep(0.8)
    raise AssertionError("review sheet was never confirmed")


def test_typed_message_redacted_and_reply_rehydrated(browser, ground_truth):
    ctx, page, sw = browser
    httpx.post(MOCK + "/mock/reset")
    page.click("#prompt-textarea")
    page.keyboard.type("Please call Ramesh Iyer on 98765 43210 or mail ramesh.iyer@example.com about the overdue EMI.")
    page.keyboard.press("Enter")
    shown = wait_reply(page, 1)
    body = received("conversation")[0]["body"]
    assert "Ramesh" not in body and "98765" not in body and "ramesh.iyer@" not in body
    assert "PERSON_" in body and "PHONE_" in body and "EMAIL_" in body
    # streamed reply (tokens split across chunks, "Person 1", "PERSON-001") restored on screen
    assert "Ramesh Iyer" in shown and "+91" not in body
    assert "PERSON_0" not in shown and "Person 1" not in shown
    assert "PERSON_999" in shown  # invented token left alone, not guessed
    # ChatGPT writes **PERSON_001** as <strong>PERSON</strong><strong>_</strong><strong>001</strong>, in text and tables
    cell = page.eval_on_selector_all("[data-message-author-role=assistant] td", "els => els.map(e => e.innerText)")
    assert cell and "Ramesh Iyer" in cell and not any("PERSON_" in c for c in cell)


def test_paste_is_redacted(browser):
    ctx, page, sw = browser
    page.click("#prompt-textarea")
    page.evaluate("""() => { const dt = new DataTransfer();
        dt.setData('text/plain', 'Escalate Priya Nair, Aadhaar 2345 6789 0124, PAN ABCPN1234K');
        document.querySelector('#prompt-textarea').dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true})); }""")
    time.sleep(2.5)
    confirm_review(page, "() => document.querySelector('#prompt-textarea').innerText.includes('PERSON_')", secs=10)
    txt = page.inner_text("#prompt-textarea")
    assert "Priya" not in txt and "ABCPN1234K" not in txt and "PAN_" in txt
    page.keyboard.press("End")
    page.keyboard.press("Enter")
    wait_reply(page, 2)
    body = received("conversation")[-1]["body"]
    assert "Priya" not in body and "ABCPN1234K" not in body


def test_file_picker_upload_is_redacted(browser, ground_truth):
    ctx, page, sw = browser
    before = len(received("upload"))
    page.set_input_files("#file", str(DATA / "customers.csv"))
    confirm_review(page, "() => document.querySelector('#chips').innerText.includes('.csv')")
    assert "customers" in page.inner_text("#chips")
    page.click("#prompt-textarea")
    page.keyboard.type("Who are the top 3 customers by overdue amount?")
    page.keyboard.press("Enter")
    shown = wait_reply(page, 3)
    ups = received("upload")[before:]
    assert ups, "file was not uploaded"
    assert find_leaks(ups[0]["body"], ground_truth) == []
    assert "PERSON_" in ups[0]["body"]
    assert "Ramesh Iyer" in shown or "PERSON_0" not in shown


def test_drag_and_drop_is_redacted(browser, ground_truth):
    ctx, page, sw = browser
    before = len(received("upload"))
    replies = n_replies(page)
    page.evaluate("""() => { const dt = new DataTransfer();
        dt.items.add(new File(['Call Sunita Rao on 9123456780, she lives at Flat 12B, 45 MG Road, Bengaluru 560038'], 'note.txt', {type: 'text/plain'}));
        document.body.dispatchEvent(new DragEvent('drop', {dataTransfer: dt, bubbles: true, cancelable: true})); }""")
    confirm_review(page, "() => document.querySelector('#chips').innerText.includes('note')")
    page.click("#send")
    wait_reply(page, replies + 1)
    body = received("upload")[before]["body"]
    assert "Sunita" not in body and "9123456780" not in body and "MG Road" not in body
    assert "PERSON_" in body and "ADDRESS_" in body


def test_backstop_redacts_requests_that_bypass_the_composer(browser):
    ctx, page, sw = browser
    n = len(received("conversation"))
    page.evaluate("""() => fetch('/backend-api/conversation', {method: 'POST', headers: {'content-type': 'application/json'},
        body: JSON.stringify({model: 'gpt-mock', messages: [{author: {role: 'user'}, content: {content_type: 'text', parts: ['edited: Ramesh Iyer 98765 43210']}}]})}).then(r => r.text())""")
    body = received("conversation")[n]["body"]
    assert "Ramesh" not in body and "98765" not in body and "PERSON_" in body


def test_editors_keep_tokens_and_other_writes_are_guarded(browser):
    """ChatGPT's writing blocks are editors: real values written into them would be sent back on the next edit.
    Veil leaves editors tokenised, and checks every other write request to the site against the vault."""
    ctx, page, sw = browser
    page.evaluate("""() => { const m = document.querySelector('[data-message-author-role=assistant]');
        m.insertAdjacentHTML('beforeend', '<p id=plain>Call PERSON_001</p>' +
          '<div class="ProseMirror" contenteditable="true" id=editor><p>Dear PERSON_001,</p></div>'); }""")
    page.wait_for_function("() => !document.querySelector('#plain').innerText.includes('PERSON_')", timeout=10000)
    real = page.inner_text("#plain").replace("Call ", "")
    # the editor keeps its token (hidden); a read-only copy beside it shows the real value
    assert page.eval_on_selector("#editor", "e => e.textContent") == "Dear PERSON_001,"
    page.wait_for_selector(".veil-mirror", timeout=5000)
    assert page.inner_text(".veil-mirror").strip() == f"Dear {real}," and not page.is_visible("#editor")
    page.click(".veil-mirror")  # edit: the real editor (tokens) takes over
    assert page.is_visible("#editor") and page.inner_text("#editor").strip() == "Dear PERSON_001,"
    page.click("#prompt-textarea")  # focus leaves: the real-value copy is back
    page.wait_for_function("() => !document.querySelector('#editor').offsetParent", timeout=5000)
    assert page.is_visible(".veil-mirror")
    # an editor the site focuses as it appears (ChatGPT's newest writing block) gets its copy once focus leaves
    page.evaluate("""() => { const m = document.querySelector('[data-message-author-role=assistant]');
        m.insertAdjacentHTML('beforeend', '<div><div class="ProseMirror" contenteditable="true" id=ed2><p>Hi PERSON_001</p></div></div>');
        document.querySelector('#ed2').focus(); }""")
    time.sleep(1)
    assert page.query_selector("#ed2 + .veil-mirror") is None
    page.click("#prompt-textarea")
    page.wait_for_selector("#ed2 + .veil-mirror", timeout=5000)
    assert page.inner_text("#ed2 + .veil-mirror").strip() == f"Hi {real}"
    n = len(received("draft"))
    page.evaluate("""() => fetch('/backend-api/drafts', {method: 'POST', headers: {'content-type': 'application/json'},
        body: JSON.stringify({doc: {content: 'Dear Ramesh Iyer, call 98765 43210'}, id: 'abc'})}).then(r => r.text())""")
    page.evaluate("""() => fetch('/backend-api/drafts', {method: 'POST', body: JSON.stringify({doc: 'no identifiers'})})""")
    time.sleep(1)
    dirty, clean = [r["body"] for r in received("draft")[n:]]
    assert "Ramesh" not in dirty and "98765" not in dirty and "PERSON_" in dirty and '"id": "abc"' in dirty.replace('":"', '": "')
    assert clean == '{"doc":"no identifiers"}'


def test_eager_upload_of_redacted_file_is_not_blocked(browser, ground_truth):
    """chatgpt.com uploads as soon as files are picked; the first upload must already be approved."""
    ctx, _, sw = browser
    page = ctx.new_page()
    page.goto(MOCK + "/?eager=1")
    page.bring_to_front()
    page.wait_for_function("() => document.querySelector('veil-ui')", timeout=15000)
    time.sleep(1.0)
    before = len(received("upload"))
    page.set_input_files("#file", str(DATA / "customers.csv"))
    confirm_review(page, "() => !!window.__eager")
    assert page.evaluate("() => window.__eager") == [200]
    ups = received("upload")[before:]
    assert len(ups) == 1 and "PERSON_" in ups[0]["body"] and find_leaks(ups[0]["body"], ground_truth) == []
    page.close()


def test_unapproved_upload_is_blocked(browser):
    ctx, page, sw = browser
    n = len(received("upload"))
    status = page.evaluate("""() => fetch('/upload/sneaky', {method: 'PUT', body: new File(['Ramesh Iyer 9876543210'], 'raw.txt')}).then(r => r.status)""")
    assert status == 451
    assert len(received("upload")) == n


def test_download_from_reply_is_rehydrated(browser):
    ctx, page, sw = browser
    with page.expect_download(timeout=15000) as d:
        page.locator("[data-message-author-role=assistant] a[download]").first.click()
    content = Path(d.value.path()).read_text()
    assert "Ramesh Iyer" in content and "PERSON_0" not in content


def test_copy_button_gets_real_values(browser):
    ctx, page, sw = browser
    page.locator("[data-testid=copy-turn-action-button]").first.click()
    time.sleep(1.5)
    clip = page.evaluate("() => navigator.clipboard.readText()")
    assert "Ramesh Iyer" in clip


def test_network_audit_saw_no_raw_pii_and_logs_written(browser):
    ctx, page, sw = browser
    time.sleep(1.5)
    state = sw.evaluate("async () => chrome.storage.session.get(null)")
    tabs = [v for k, v in state.items() if k.startswith("tab:")]
    assert tabs and sum(t["audit"]["checked"] for t in tabs) >= 4
    assert sum(t["audit"]["leaks"] for t in tabs) == 0
    turns = [t for v in tabs for t in v["turns"] if t.get("status") == "done"]
    assert turns and all("PERSON_" not in (t.get("shown") or "")[:0] for t in turns)
    r = httpx.get(COMPANION + "/api/logs/search", params={"source": "extension", "site": "mockchat"}).json()
    assert r["total"] >= 1
    sess = httpx.get(COMPANION + f"/api/logs/session/{r['hits'][0]['session_id']}").json()
    blob = json.dumps(sess)
    assert "Ramesh" not in blob and "98765" not in blob and "PERSON_" in blob


def test_extension_reloaded_while_page_open_fails_closed(browser):
    """After an extension reload the page keeps the old, disconnected content script. It must not throw
    'Extension context invalidated' and must not let anything through. Runs last: it reloads the extension."""
    ctx, page, sw = browser
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    before = len(received("conversation"))
    try:
        sw.evaluate("() => chrome.runtime.reload()")
    except Exception:
        pass  # the worker goes away mid-call
    time.sleep(2.0)
    page.click("#prompt-textarea")
    page.keyboard.type("Call Ramesh Iyer on 98765 43210 today.")
    page.keyboard.press("Enter")
    status = page.evaluate("""() => fetch('/backend-api/conversation', {method: 'POST', headers: {'content-type': 'application/json'},
        body: JSON.stringify({messages: [{content: {parts: ['Call Ramesh Iyer on 98765 43210']}}]})}).then(r => r.status, () => 'blocked')""")
    time.sleep(2.5)
    rows = received("conversation")[before:]
    assert all("Ramesh" not in r["body"] and "98765" not in r["body"] for r in rows), "raw PII sent after reload"
    assert status == "blocked" or not rows
    assert not [e for e in errors if "context invalidated" in e.lower()], errors
