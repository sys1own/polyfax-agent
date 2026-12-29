"""The workspace page in a real browser: proof clause statements, project-tag routing and short tags (PFX2-05, PFX2-06).

Runs the real server with a scripted model. Needs node with Playwright and its Chromium; skips without them.
"""

from __future__ import annotations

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
from support import ScriptedTransport, quota_design
from test_planner_airgap import planner_replies
from test_web_api_and_sse import quota_transport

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
            user = payload["messages"][1]["content"]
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
