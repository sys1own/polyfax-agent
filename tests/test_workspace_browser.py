"""The workspace page in a real browser: proof clause statements, project-tag routing and short tags (PFX2-05, PFX2-06).

Runs the real server with a scripted model. Needs node with Playwright and its Chromium; skips without them.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from support import TAKE_RUST, ScriptedTransport, body, quota_design, take_replies, user_text
from test_planner_airgap import planner_replies
from test_web_api_and_sse import WebTransport, quota_transport

from polyfax_agent.service import project_service
from polyfax_agent.service.studio import Studio
from polyfax_agent.web.app import create_app

TOKEN = "test-token"
BOUNDS = [("C1", ">=", "80", "Minimum frame payload"), ("C2", "<=", "64", "Buffer ceiling"),
          ("C3", ">=", "90", "Retry floor"), ("C4", "<=", "30", "Retry ceiling")]
REQUEST = "frame_bytes must be >= 80 and <= 64; retry_count must be >= 90 and <= 30."

SCRIPT = r"""
const { chromium } = require('playwright');
const { base, token, proof, other, message } = JSON.parse(process.argv[1]);
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const sent = [], errors = [], foreign = [];
  page.on('pageerror', (e) => errors.push(String(e)));
  page.on('request', (r) => {
    const url = new URL(r.url());
    if (url.origin !== base) foreign.push(r.url());
    if (url.pathname.startsWith('/api/')) sent.push({ method: r.method(), path: url.pathname, body: r.postData() });
  });
  const planned = () => sent.filter((r) => r.path.startsWith('/api/v1/plan/'));
  const created = () => sent.filter((r) => r.method === 'POST' && r.path === '/api/v1/projects');
  const say = async (text) => { await page.fill('#prompt', text); await page.press('#prompt', 'Enter'); };
  const stream = () => page.locator('#stream').innerText();
  const out = {};

  await page.goto(`${base}/?token=${token}#${proof}`);
  await page.waitForSelector('#infeasible-card');
  out.card = await page.locator('#infeasible-card li').allInnerTexts();
  await page.click('[data-tab="primal"]');
  await page.waitForSelector('#primal-body .card.proof li');
  out.primal = await page.locator('#primal-body .card.proof li').allInnerTexts();
  out.primalText = await page.locator('#primal-body').innerText();

  sent.length = 0;
  const missing = page.waitForResponse((r) => r.url().endsWith('/api/v1/projects/nonexistent'));
  await say('@project:nonexistent what is the status?');
  out.missingStatus = (await missing).status();
  await page.waitForFunction(() => document.querySelector('#stream').innerText.includes('404: unknown project'));
  out.missingPlanned = planned().length;
  out.missingKept = await page.inputValue('#prompt');

  sent.length = 0;
  await say(`@project:${other} what is the status?`);  // Auto: open only
  await page.waitForFunction(() => document.querySelector('#stream').innerText.includes('lookup only'));
  out.autoPlanned = planned().length;
  out.autoComposer = await page.inputValue('#prompt');
  out.autoHash = await page.evaluate(() => location.hash);

  sent.length = 0;
  await page.fill('#prompt', '');
  await page.click('[data-link="Ask"]');
  await say(`@project:${proof} and then rebuild it`);
  await page.waitForFunction(() => document.querySelector('#stream').innerText.includes('from disk, no model call'));
  out.askPlanned = planned().length;
  out.askText = await stream();

  sent.length = 0;
  await page.click('[data-link="Iterate"]');
  const drafted = page.waitForResponse((r) => r.url().endsWith('/api/v1/plan/chat'));
  await say(`@project:${proof} ${message}`);
  await drafted;
  out.iterateCreated = created().map((r) => JSON.parse(r.body));
  out.iteratePlanned = planned().filter((r) => r.method === 'POST').map((r) => JSON.parse(r.body).message);
  await page.waitForSelector('#action-card');

  out.errors = errors;
  out.foreign = foreign;
  console.log(JSON.stringify(out));
  await browser.close();
})().catch((error) => { console.error(error); process.exit(1); });
"""


SHORT_TAGS = r"""
const { chromium } = require('playwright');
const { base, token, ids } = JSON.parse(process.argv[1]);
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const planned = [], errors = [];
  page.on('pageerror', (e) => errors.push(String(e)));
  page.on('request', (r) => { if (new URL(r.url()).pathname.startsWith('/api/v1/plan/')) planned.push(r.url()); });
  const say = async (text) => { await page.fill('#prompt', text); await page.press('#prompt', 'Enter'); };
  const says = (part) => page.waitForFunction((p) => document.querySelector('#stream').innerText.includes(p), part);
  const opens = (id) => page.waitForFunction((i) => location.hash === `#${i}`, id);
  const out = { shown: {}, opened: [] };

  await page.goto(`${base}/?token=${token}`);
  await page.waitForSelector('#projects-list .project');
  for (const row of await page.locator('#projects-list .project-open').all()) {
    out.shown[(await row.getAttribute('title')).slice('@project:'.length)] = await row.locator('.mono').innerText();
  }
  for (const id of ids) {  // every tag, typed exactly as shown
    await say(out.shown[id]);
    await opens(id);
    out.opened.push(id);
  }
  await say(`@project:p_${ids[0].slice(2, 9)}`);  // the same prefix, written with p_
  await opens(ids[0]);

  await say('@project:aaaaaa what is the status?');
  await says('matches 2 projects');
  out.ambiguousKept = await page.inputValue('#prompt');
  out.ambiguousHash = await page.evaluate(() => location.hash);
  await say('@project:cccccc');
  await says('404: unknown project @project:cccccc');

  await page.click('[data-link="Ask"]');
  await say(out.shown[ids[2]]);
  await says('from disk, no model call');
  out.text = await page.locator('#stream').innerText();
  out.planned = planned;
  out.errors = errors;
  console.log(JSON.stringify(out));
  await browser.close();
})().catch((error) => { console.error(error); process.exit(1); });
"""


def _playwright() -> bool:
    node = shutil.which("node")
    return bool(node) and subprocess.run([node, "-e", "require('playwright').chromium"],
                                         capture_output=True).returncode == 0


@pytest.fixture
def served(tmp_path):
    uvicorn = pytest.importorskip("uvicorn")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    studio = Studio(tmp_path / "projects", transport=ScriptedTransport(planner=planner_replies()))
    server = uvicorn.Server(uvicorn.Config(create_app(studio, token=TOKEN), host="127.0.0.1", port=port,
                                           log_level="warning", timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not server.started:
        assert time.time() < deadline, "the server did not start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(10)
    studio.close()


@pytest.mark.skipif(not _playwright(), reason="needs node with playwright")
def test_the_proof_tab_and_project_tags(served):
    design = quota_design("python").model_dump(mode="json")
    design["constraints"] = [
        {"id": name, "lhs": [{"var": "frame_bytes" if name < "C3" else "retry_count", "coeff": "1"}], "op": op,
         "rhs": rhs, "source": "USER_EXPLICIT", "statement": statement} for name, op, rhs, statement in BOUNDS]
    with httpx.Client(base_url=served, headers={"x-polyfax-token": TOKEN}, timeout=60) as client:
        proof = client.post("/api/v1/projects", json={}).json()["project_id"]
        other = client.post("/api/v1/projects", json={}).json()["project_id"]
        view = client.post("/api/v1/plan/import", json={"project_id": proof, "design": design, "request": REQUEST,
                                                        "direct": True}).json()
        assert view["card"]["card_state"] == "INFEASIBLE", view["card"]["autospec_audit"]
    given = {"base": served, "token": TOKEN, "proof": proof, "other": other, "message": "Check a quota."}
    done = subprocess.run([shutil.which("node"), "-e", SCRIPT, json.dumps(given)], capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout)

    expected = {f"{name}: {'frame_bytes' if name < 'C3' else 'retry_count'} {op} {rhs} ({statement})"
                for name, op, rhs, statement in BOUNDS}
    assert set(out["primal"]) == expected and set(out["card"]) == expected
    assert "undefined" not in out["primalText"]

    assert out["missingStatus"] == 404 and out["missingPlanned"] == 0
    assert out["missingKept"] == "@project:nonexistent what is the status?"
    assert out["autoPlanned"] == 0 and out["autoComposer"] == "what is the status?" and out["autoHash"] == f"#{other}"
    assert out["askPlanned"] == 0 and "not sent to the planner" in out["askText"]

    assert [body["parent_id"] for body in out["iterateCreated"]] == [proof]
    assert len(out["iteratePlanned"]) == 1 and "Check a quota." in out["iteratePlanned"][0]
    assert "@project:" not in out["iteratePlanned"][0]
    assert not out["errors"] and not out["foreign"]


@pytest.mark.skipif(not _playwright(), reason="needs node with playwright")
def test_the_tag_the_rail_shows_can_be_typed(served, monkeypatch):
    # Two ids share their first six characters; the third shares none.
    ids = ["p_aaaaaa1111", "p_aaaaaa2222", "p_bbbbbb3333"]
    hexes = iter(project_id[2:] for project_id in ids)
    monkeypatch.setattr(project_service, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=next(hexes))))
    with httpx.Client(base_url=served, headers={"x-polyfax-token": TOKEN}, timeout=60) as client:
        assert [client.post("/api/v1/projects", json={}).json()["project_id"] for _ in ids] == ids
    given = {"base": served, "token": TOKEN, "ids": ids}
    done = subprocess.run([shutil.which("node"), "-e", SHORT_TAGS, json.dumps(given)], capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout)

    assert out["shown"] == {ids[0]: "@project:aaaaaa1", ids[1]: "@project:aaaaaa2", ids[2]: "@project:bbbbbb"}
    assert out["opened"] == ids
    assert out["ambiguousKept"] == "@project:aaaaaa what is the status?" and out["ambiguousHash"] == f"#{ids[0]}"
    assert all(f"@project:{project_id}" in out["text"] for project_id in ids[:2])
    assert not out["planned"] and not out["errors"]


# A proxy that cuts the event stream and then answers the reconnect with 502, which an EventSource never retries.
LOST_STREAM = r"""
const { chromium } = require('playwright');
const fs = require('fs');
const { base, token, projects, release } = JSON.parse(process.argv[1]);
(async () => {
  const browser = await chromium.launch();
  const EVENTS = /\/events(\?|$)/, STATUS = /\/runs\/run_[0-9a-f]+$/;
  const out = { errors: [], afterAsked: [] };

  const logged = (page, part, timeout) => page.waitForFunction(
    (p) => document.querySelector('#log').innerText.includes(p), part, { timeout });
  const shown = async (page) => ({ phase: await page.locator('#phase-badge').innerText(),
    stop: await page.locator('#run-stop').isVisible(), pause: await page.locator('#run-pause').isVisible() });

  async function start(project) {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.on('pageerror', (e) => out.errors.push(String(e)));
    let broken = false;
    await page.route(EVENTS, async (route) => {
      const url = new URL(route.request().url());
      if (url.searchParams.get('after')) out.afterAsked.push(url.searchParams.get('after'));
      if (broken) return route.fulfill({ status: 502, contentType: 'text/html', body: 'Bad gateway' });
      url.searchParams.set('follow', 'false');
      // Each retry is answered with the whole history: interception does not show the Last-Event-ID the browser
      // sends, and rows delivered twice are exactly what the page has to fold away.
      const reply = await page.request.get(url.toString());
      const text = await reply.text();
      if (text.includes('Still working')) broken = true;  // cut in the middle of the silent model call
      const body = text.replace('retry: 1500', 'retry: 200');
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body });
    });
    await page.goto(`${base}/?token=${token}#${project}`);
    await page.waitForSelector('#approve-run');
    await page.click('#approve-run');
    await logged(page, 'Still working', 60000);
    await page.waitForTimeout(1500);
    return page;
  }
  const rows = (page) => page.evaluate(() => [...document.querySelectorAll('#log li')]
    .map((li) => ({ key: li.dataset.key, beat: Boolean(li.dataset.beat) })));
  const serverDone = async (page, project) => {
    for (;;) {
      const view = await (await page.request.get(`${base}/api/v1/projects/${project}`)).json();
      if (view.run && !view.run.active) return view.run.verdict;
      await page.waitForTimeout(200);
    }
  };

  // 1. The stream is gone for good: the status check alone has to notice the end.
  let page = await start(projects[0]);
  out.stuck = await shown(page);
  fs.writeFileSync(`${release}-first`, '1');
  await page.waitForSelector('#run-card', { timeout: 30000 });
  out.polled = await shown(page);
  // The proxy recovers: the page reconnects by itself and fills in the rows it missed.
  await page.unroute(EVENTS);
  await logged(page, 'Sealed BUILD_DOSSIER.md', 45000);
  out.log = await rows(page);
  await page.close();

  // 2. Stop is pressed on a page that has not heard that the run ended.
  page = await start(projects[1]);
  await page.route(STATUS, (route) => route.fulfill({ status: 502, body: 'Bad gateway' }));
  fs.writeFileSync(`${release}-second`, '1');
  await serverDone(page, projects[1]);
  out.before = await shown(page);
  await page.click('#run-stop');
  await page.waitForSelector('#run-card', { timeout: 30000 });
  await page.waitForFunction(() => document.querySelector('#stream').innerText.includes('had already ended'));
  out.after = { ...await shown(page), chat: await page.locator('#stream').innerText() };
  console.log(JSON.stringify(out));
  await browser.close();
})().catch((error) => { console.error(error); process.exit(1); });
"""


@pytest.mark.skipif(not _playwright() or not shutil.which("cargo"), reason="needs node with playwright, and cargo")
def test_a_lost_event_stream_cannot_leave_a_finished_run_looking_alive(tmp_path):
    uvicorn = pytest.importorskip("uvicorn")
    release = tmp_path / "release"
    transports = [quota_transport(), quota_transport()]

    class OneEach:
        """The first project's build is held by one gate, the second's by another."""

        def complete(self, payload):
            user = user_text(payload)
            if "MODE: COMPILE" not in user:
                return transports[0].complete(payload)
            name = "first" if not (tmp_path / "used").exists() else "second"
            (tmp_path / "used").touch()
            deadline = time.time() + 90
            while not Path(f"{release}-{name}").exists() and time.time() < deadline:
                time.sleep(0.05)
            return transports[name == "second"].complete(payload)

    studio = Studio(tmp_path / "projects", transport=OneEach())
    studio.runs.heartbeat_seconds = 0.5
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(studio, token=TOKEN), host="127.0.0.1", port=port,
                                           log_level="warning", timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 20
        while not server.started:
            assert time.time() < deadline, "the server did not start"
            time.sleep(0.05)
        projects = []
        with httpx.Client(base_url=base, headers={"x-polyfax-token": TOKEN}, timeout=60, trust_env=False) as client:
            for _ in range(2):
                projects.append(client.post("/api/v1/projects", json={}).json()["project_id"])
                client.post("/api/v1/plan/chat",
                            json={"project_id": projects[-1], "message": "Check a quota."}).raise_for_status()
        given = {"base": base, "token": TOKEN, "projects": projects, "release": str(release)}
        done = subprocess.run([shutil.which("node"), "-e", LOST_STREAM, json.dumps(given)], capture_output=True,
                              text=True, timeout=240)
        assert done.returncode == 0, done.stderr[-3000:]
        out = json.loads(done.stdout)
    finally:
        server.should_exit = True
        thread.join(10)
        studio.close()

    assert out["stuck"]["stop"] and out["before"]["stop"], "both pages were showing a live run"
    assert not out["polled"]["stop"] and out["polled"]["phase"] == "CERTIFIED"
    keys = [row["key"] for row in out["log"]]
    assert len(keys) == len(set(keys)), "no row is shown twice"
    beats = [row["beat"] for row in out["log"]]
    assert any(beats) and not any(a and b for a, b in zip(beats, beats[1:], strict=False)), "one row per silence"
    assert out["afterAsked"], "the page's reconnect asks for what follows the last row"

    assert out["after"]["phase"] == "CERTIFIED" and not out["after"]["stop"] and not out["after"]["pause"]
    assert "had already ended: BUILD_CERTIFIED" in out["after"]["chat"]
    assert "not active" not in out["after"]["chat"] and "ServiceError" not in out["after"]["chat"]
    assert not out["errors"]


# A proxy that holds the event stream back: the request stays open and nothing ever arrives on it, so nothing
# errors either. Requests that end still get through.
HELD_STREAM = r"""
const { chromium } = require('playwright');
const fs = require('fs');
const { base, token, project, release } = JSON.parse(process.argv[1]);
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const out = { errors: [] };
  page.on('pageerror', (e) => out.errors.push(String(e)));
  let held = false;
  await page.route(/\/events(\?|$)/, async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('follow') === 'false') return route.continue();
    if (held) return;  // never answered
    url.searchParams.set('follow', 'false');
    const text = await (await page.request.get(url.toString())).text();
    if (text.includes('Still working')) held = true;
    const body = text.replace('retry: 1500', 'retry: 200');
    await route.fulfill({ status: 200, contentType: 'text/event-stream', body });
  });
  const logged = (part, timeout) => page.waitForFunction(
    (p) => document.querySelector('#log').innerText.includes(p), part, { timeout });
  await page.goto(`${base}/?token=${token}#${project}`);
  await page.waitForSelector('#approve-run');
  await page.click('#approve-run');
  await logged('Still working', 60000);
  await page.waitForTimeout(1500);
  fs.writeFileSync(`${release}-go`, '1');
  await page.waitForSelector('#run-card', { timeout: 30000 });
  await logged('Sealed BUILD_DOSSIER.md', 20000);
  await page.waitForTimeout(500);
  out.keys = await page.evaluate(() => [...document.querySelectorAll('#log li')].map((li) => li.dataset.key));
  out.text = await page.locator('#log').innerText();
  console.log(JSON.stringify(out));
  await browser.close();
})().catch((error) => { console.error(error); process.exit(1); });
"""

# A run whose locked cases were too weak: what is offered, what enriching shows, and approving it.
ENRICH = r"""
const { chromium } = require('playwright');
const { base, token, project } = JSON.parse(process.argv[1]);
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const out = { errors: [] };
  page.on('pageerror', (e) => out.errors.push(String(e)));
  const offered = async () => ({
    buttons: await page.locator('#run-card button').allInnerTexts(),
    primary: await page.locator('#run-card button.primary-btn').allInnerTexts(),
    text: await page.locator('#run-card').innerText(),
    deck: (await page.locator('#run-resume').isVisible()) ? page.locator('#run-resume').innerText() : null });
  const read = async () => { const o = await offered(); o.deck = await o.deck; return o; };
  await page.goto(`${base}/?token=${token}#${project}`);
  await page.waitForSelector('#approve-run');
  await page.click('#approve-run');
  await page.waitForSelector('#run-card', { timeout: 120000 });
  out.weak = await read();
  await page.locator('#run-card button', { hasText: 'Enrich Oracles' }).click();
  const approve = page.locator('#approve-run', { hasText: 'Approve & Re-Verify' });
  await approve.waitFor({ timeout: 60000 });
  await page.waitForFunction(() => document.querySelector('#run-card').innerText.includes('Check the new cases'));
  out.enriched = await read();
  out.chat = await page.locator('#stream').innerText();
  await approve.click();
  await page.waitForFunction(() => document.querySelector('#phase-badge').innerText === 'CERTIFIED', null,
    { timeout: 120000 });
  await page.waitForFunction(() => document.querySelector('#log').innerText.includes('Sealed BUILD_DOSSIER.md'));
  out.done = await read();
  console.log(JSON.stringify(out));
  await browser.close();
})().catch((error) => { console.error(error); process.exit(1); });
"""


@contextlib.contextmanager
def _listening(studio):
    uvicorn = pytest.importorskip("uvicorn")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(studio, token=TOKEN), host="127.0.0.1", port=port,
                                           log_level="warning", timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.time() + 20
        while not server.started:
            assert time.time() < deadline, "the server did not start"
            time.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(10)
        studio.close()


def _planned(base: str, message: str) -> str:
    with httpx.Client(base_url=base, headers={"x-polyfax-token": TOKEN}, timeout=60, trust_env=False) as client:
        project = client.post("/api/v1/projects", json={}).json()["project_id"]
        client.post("/api/v1/plan/chat", json={"project_id": project, "message": message}).raise_for_status()
    return project


def _browse(script: str, given: dict) -> dict:
    done = subprocess.run([shutil.which("node"), "-e", script, json.dumps(given)], capture_output=True, text=True,
                          timeout=300)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout)


@pytest.mark.skipif(not _playwright() or not shutil.which("cargo"), reason="needs node with playwright, and cargo")
def test_a_held_back_stream_does_not_cut_the_log_short(tmp_path):
    release = tmp_path / "release"
    inner = quota_transport()

    class Gated:
        def complete(self, payload):
            if "MODE: COMPILE" in user_text(payload):
                deadline = time.time() + 90
                while not Path(f"{release}-go").exists() and time.time() < deadline:
                    time.sleep(0.05)
            return inner.complete(payload)

    studio = Studio(tmp_path / "projects", transport=Gated())
    studio.runs.heartbeat_seconds = 0.5
    with _listening(studio) as base:
        out = _browse(HELD_STREAM, {"base": base, "token": TOKEN, "project": _planned(base, "Check a quota."),
                                    "release": str(release)})
    assert len(out["keys"]) == len(set(out["keys"])), "no row is shown twice"
    for wanted in ("call started", "call finished", "Builder finished", "Sealed BUILD_DOSSIER.md"):
        assert wanted in out["text"], out["text"]
    assert not out["errors"]


@pytest.mark.skipif(not _playwright() or not shutil.which("cargo"), reason="needs node with playwright, and cargo")
def test_a_weak_pack_offers_enrichment_and_no_resume(tmp_path):
    transport = WebTransport(planner=take_replies(), compile={"take": body(TAKE_RUST)})
    studio = Studio(tmp_path / "projects", transport=transport)
    with _listening(studio) as base:
        out = _browse(ENRICH, {"base": base, "token": TOKEN, "project": _planned(base, "Take from a count.")})
    weak = out["weak"]
    assert weak["primary"] == ["Enrich Oracles"], weak
    # Resuming would buy the same verdict against the same cases, so neither the card nor the deck offers it.
    assert weak["buttons"] == ["Open code", "Open dossier", "Enrich Oracles"] and weak["deck"] is None, weak
    assert "did not cover enough boundary/branch conditions for mutation gating" in weak["text"]
    enriched = out["enriched"]
    assert enriched["buttons"] == ["Open code", "Open dossier"] and enriched["deck"] is None, enriched
    assert "Oracle enrichment:" in out["chat"] and "new" in out["chat"]
    assert "Enrich Oracles" not in out["done"]["buttons"]
    assert not out["errors"]


# The planner's log rows, fed frames the way a reconnect, a replay and parallel calls deliver them, and a case too
# long to read in one line.
PLANNER_LOG = r"""
const { chromium } = require('playwright');
const { base, token, project, long } = JSON.parse(process.argv[1]);
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  const out = { errors: [] };
  page.on('pageerror', (e) => out.errors.push(String(e)));
  const now = Date.now() / 1000;
  const frame = (id, type, data) => {
    const body = { run_id: 'plan_000000000001', type, ts: now, data };
    if (id !== null) body.event_id = id;
    return `event: polyfax\ndata: ${JSON.stringify(body)}\n\n`;
  };
  const call = (id, name, n, phase, text) => frame(id, phase === 'beat' ? 'heartbeat' : 'planner_call',
    { text, call_id: name, ...(phase === 'beat' ? {} : { phase }), label: 'plan:review', about: `[${n}/2]` });
  const frames = [
    call(9001, 'aa', 1, 'start', 'started [1/2: append]'), call(9002, 'bb', 2, 'start', 'started [2/2: verify]'),
    call(9003, 'aa', 1, 'beat', 'reading [1/2] 5s'), call(9004, 'bb', 2, 'beat', 'reading [2/2] 5s'),
    call(9005, 'aa', 1, 'beat', 'reading [1/2] 10s'), call(9006, 'bb', 2, 'beat', 'reading [2/2] 10s'),
    frame(null, 'planner_stage', { text: 'an unnumbered line' }),
    call(9007, 'aa', 1, 'done', 'finished [1/2: append]'),
  ];
  let served = 0;
  await page.route(/\/events(\?|$)/, async (route) => {
    served += 1;  // every reconnect is answered with the same frames again
    await route.fulfill({ status: 200, contentType: 'text/event-stream', body: `retry: 100\n\n${frames.join('')}` });
  });
  await page.route(/\/api\/v1\/projects\/[^/]+$/, async (route) => {
    const response = await route.fetch();
    const view = await response.json();
    const visit = (node) => {
      if (!node || typeof node !== 'object') return;
      if (node.oracle_preview) {
        const [first] = Object.values(node.oracle_preview);
        first.scenarios.unshift({ case_id: 'long-1', kind: 'nok', input: long, expect: '{"err":"E_FULL"}', sizes: '' });
      }
      Object.values(node).forEach(visit);
    };
    visit(view);
    await route.fulfill({ response, json: view });
  });
  await page.goto(`${base}/?token=${token}#${project}`);
  await page.waitForSelector('#action-card');
  const until = Date.now() + 20000;
  while (served < 3 && Date.now() < until) await page.waitForTimeout(100);
  await page.waitForTimeout(300);
  out.served = served;
  out.rows = await page.evaluate(() => [...document.querySelectorAll('#log li')]
    .map((li) => li.querySelector('span').textContent));
  out.count = await page.locator('#log-count').textContent();

  const row = page.locator('#action-card .scenario', { hasText: 'Show full' });
  await page.evaluate(() => document.querySelectorAll('#action-card details').forEach((d) => { d.open = true; }));
  out.toggles = await row.count();
  const text = row.first().locator('.case-text');
  out.short = (await text.textContent()).length;
  await page.locator('#action-card .scenario button', { hasText: 'Show full' }).first().click();
  const opened = page.locator('#action-card .scenario', { hasText: 'Collapse' }).first().locator('.case-text');
  out.full = await opened.textContent();
  await page.locator('#action-card .scenario button', { hasText: 'Collapse' }).first().click();
  out.again = (await text.textContent()).length;
  out.badge = await page.evaluate(() => {
    const node = document.querySelector('#phase-badge');
    const box = node.getBoundingClientRect();
    return { text: node.innerText, clipped: node.scrollWidth > node.clientWidth + 1, left: box.left,
      shown: document.elementFromPoint(box.left + 2, box.top + box.height / 2) === node };
  });
  console.log(JSON.stringify(out));
  await browser.close();
})().catch((error) => { console.error(error); process.exit(1); });
"""


@pytest.mark.skipif(not _playwright(), reason="needs node with playwright")
def test_planner_log_rows_are_never_repeated_and_a_long_case_folds(tmp_path):
    studio = Studio(tmp_path / "projects", transport=quota_transport())
    long = json.dumps({"ledger": [{"seq": n, "data": "entry"} for n in range(100)]}, separators=(",", ":"))
    with _listening(studio) as base:
        given = {"base": base, "token": TOKEN, "project": _planned(base, "Check a quota."), "long": long}
        out = _browse(PLANNER_LOG, given)
    assert out["served"] >= 3, "the page reconnected and was sent the same frames again"
    assert out["rows"] == ["started [1/2: append]", "started [2/2: verify]", "reading [2/2] 10s",
                           "an unnumbered line", "finished [1/2: append]"], "one row each, one per running call"
    assert out["count"] == f"{len(out['rows'])} entries"
    assert out["toggles"] == 1 and out["short"] < 400 < len(out["full"])
    assert long in out["full"] and out["again"] == out["short"]
    assert out["badge"]["text"] == "IDLE" and not out["badge"]["clipped"] and out["badge"]["left"] >= 0
    assert out["badge"]["shown"] and not out["errors"]
