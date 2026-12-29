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
from types import SimpleNamespace

import httpx
import pytest
from support import ScriptedTransport, quota_design
from test_planner_airgap import planner_replies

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
