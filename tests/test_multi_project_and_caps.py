"""Offline regression tests for auto-new project sequencing, Plane 1 Workspace Projects Context + Plane 2 air-gap,
phase-separated live timer, Active Project Indicator, pre-lock Block A token gate, and batched plan:review."""

from __future__ import annotations

import contextlib
import json
import shutil
import socket
import threading
import time

import httpx
import pytest
from support import QUOTA_RUST, ScriptedTransport, body, quota_design, user_text
from test_planner_airgap import planner_replies
from test_web_api_and_sse import TOKEN, WebTransport, approval, draft, make, new_project

from polyfax_agent.control.context_compiler import BLOCK_A_MAX, SoftwareEpochContextCompiler, block_a_token_count
from polyfax_agent.control.deepseek_provider import Completion, estimate_tokens
from polyfax_agent.planner import action_card_service, workspace_context
from polyfax_agent.planner.action_card_service import PlannerService
from polyfax_agent.planner.protocol import PLANNER_PROTOCOL
from polyfax_agent.schemas.design import BuildSpec, OracleCase, UnitDesign
from polyfax_agent.service.studio import Studio
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.web.app import create_app

needs = pytest.mark.skipif(not all(shutil.which(t) for t in ("cargo", "python3")), reason="needs cargo and python3")


@contextlib.contextmanager
def _running_server(studio: Studio, token: str = TOKEN):
    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    config = uvicorn.Config(create_app(studio, token=token), host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            if httpx.get(f"{base}/", timeout=1.0).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    try:
        yield base
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        studio.close()


class _SlowPlanTransport(WebTransport):
    """Adds a short deterministic delay to CONTRACT calls so Plan MM:SS visibly ticks > 00:00."""

    def __init__(self, *args, plan_delay: float = 1.25, **kwargs):
        super().__init__(*args, **kwargs)
        self.plan_delay = plan_delay

    def complete(self, payload):
        user = user_text(payload)
        if "MODE: CONTRACT" in user and self.plan_delay > 0:
            time.sleep(self.plan_delay)
        return super().complete(payload)


def test_prelock_block_a_gate_rejects_oversized_contract_at_stage1(tmp_path):
    """An oversized contract MUST fail Stage 1 (CONTRACT_TOO_LARGE_FOR_BLOCK_A) and never reach READY_FOR_APPROVAL."""
    base = quota_design()
    huge_spec = base.units[0].spec + " " + ("Detailed invariant clause for every edge case. " * 450)
    oversized = base.model_copy(update={"units": (base.units[0].model_copy(update={"spec": huge_spec}),)})
    uids = {u.name: f"u_{u.name}" for u in oversized.units}
    assert block_a_token_count(oversized, uids) > BLOCK_A_MAX

    outcome = action_card_service.audit(oversized, "Check a quota.")
    assert not outcome.passed
    assert outcome.receipt.stage1_structural == "FAIL"
    assert any(f.stage == 1 and f.code == "CONTRACT_TOO_LARGE_FOR_BLOCK_A" for f in outcome.findings)

    planner = PlannerService(tmp_path, StateDB(tmp_path / "planner.sqlite"))
    card = planner.import_design(oversized, "Check a quota.")
    assert card.card_state == "NEEDS_CLARIFICATION"
    assert any("CONTRACT_TOO_LARGE_FOR_BLOCK_A" in f for f in card.autospec_audit["findings"])


def test_block_a_budget_accommodates_5300_token_multi_unit_contract():
    """A realistic 3-unit Rust+Python C-ABI contract weighing ~5300 Block A tokens fits Stage 1 and Cycle 0."""
    base = quota_design()
    medium_spec = base.units[0].spec + " " + ("Price-time priority invariant detail. " * 210)
    sized = base.model_copy(update={"units": (base.units[0].model_copy(update={"spec": medium_spec}),)})
    uids = {u.name: f"u_{u.name}" for u in sized.units}
    tokens = block_a_token_count(sized, uids)
    assert 5200 < tokens <= BLOCK_A_MAX

    outcome = action_card_service.audit(sized, "Check a quota.")
    assert not any(f.code == "CONTRACT_TOO_LARGE_FOR_BLOCK_A" for f in outcome.findings)
    compiler = SoftwareEpochContextCompiler(sized, uids)
    assert compiler.prefix_digest


def test_batched_plan_review_handles_25_cases_across_three_units(tmp_path):
    """A 25-case multi-unit contract runs plan:review in <=10-case batches without hitting the planner input cap."""
    units = []
    cases = []
    for idx, name in enumerate(("match_order", "validate_book", "format_audit")):
        units.append(UnitDesign(
            name=name, language="rust" if idx < 2 else "python",
            signature=f"{name}(Req) -> Res ! E_BAD",
            spec=f"Return ok=true when input.amount > 0 for {name}, else E_BAD.",
            preconditions=("input.amount >= -100", "input.amount <= 1000"),
            postconditions=("output.ok == (input.amount > 0)",),
        ))
        count = 9 if idx == 0 else 8
        for n in range(count):
            amt = n + 1 if n < count - 2 else -(n + 1)
            kind = "ok" if amt > 0 else "nok"
            expect = {"ok": {"ok": True}} if amt > 0 else {"err": "E_BAD"}
            cases.append(OracleCase(
                case_id=f"{name}-{n + 1}", unit=name, kind=kind,
                input_jcs=json.dumps({"amount": amt}, separators=(",", ":")),
                expect_jcs=json.dumps(expect, separators=(",", ":")),
            ))
    design = BuildSpec(
        title="Order book three-unit suite",
        types={"Req": {"amount": "int"}, "Res": {"ok": "bool"}},
        units=tuple(units), cases=tuple(cases),
    )

    review_calls: list[dict] = []

    class ReviewTransport(ScriptedTransport):
        def complete(self, payload):
            user = user_text(payload)
            assert "MODE: REVIEW" in user
            # Extract INPUTS section JSON
            marker = "## INPUTS\n"
            after = user.split(marker, 1)[1]
            inputs_json = after.split("\n\n", 1)[0].split("\n## ", 1)[0].strip()
            questions = json.loads(inputs_json)
            review_calls.append({"count": len(questions), "has_list_parts": "## LIST PARTS\nyes" in user})
            assert len(questions) <= action_card_service._REVIEW_BATCH_CASES
            assert estimate_tokens(PLANNER_PROTOCOL + user) <= workspace_context.INPUT_CAP_TOKENS
            answers = []
            for q in questions:
                amt = q["input"]["amount"]
                answers.append({
                    "id": q["id"],
                    "kind": "ok" if amt > 0 else "nok",
                    "expect": {"ok": {"ok": True}} if amt > 0 else {"err": "E_BAD"},
                })
            return Completion(json.dumps({"answers": answers, "parts": []}), 500, 300, 120)

    db = StateDB(tmp_path / "planner.sqlite")
    from polyfax_agent.control.deepseek_provider import Provider
    from polyfax_agent.governance.budget import BudgetGovernor

    transport = ReviewTransport()
    planner = PlannerService(
        tmp_path, db,
        provider_for=lambda sid: Provider(BudgetGovernor(db, sid, "planner", 1.50), transport),
        review=True,
    )
    payload = {"session_id": "plan_000000000001", "request": "Build three-unit order book suite."}
    outcome = action_card_service.audit(design, payload["request"], coverage=False)
    assert outcome.passed, outcome.findings
    planned_ids = [c.case_id for c in design.cases]
    readings = planner._second_reading(payload, design, outcome, planned_ids)

    assert len(review_calls) == 3  # 10 + 10 + 5 = 25
    # The first batch goes alone; the other two run side by side and may arrive in either order.
    assert review_calls[0] == {"count": 10, "has_list_parts": True}
    assert sorted((c["count"], c["has_list_parts"]) for c in review_calls[1:]) == [(5, False), (10, False)]
    assert len(readings) == 3
    assert payload["review"].get("status") == "done"
    assert payload["review"].get("failed") == ""
    assert len(payload["review"].get("checked", [])) == 25


@needs
def test_workspace_projects_context_in_plane1_only_and_excludes_trashed_tampered_and_secrets(tmp_path):
    """Plane 1 receives bounded Workspace Projects Context (prioritizing parent, excluding trashed/tampered/secrets);
    Plane 2 Builder payloads receive ZERO bytes of Workspace Projects Context or parent chat."""
    transport = WebTransport(planner=planner_replies(), compile={"check_quota": body(QUOTA_RUST)})
    studio, client = make(tmp_path, transport)
    try:
        # Project A: certified parent with a chat canary
        proj_a = new_project(client)
        chat_canary = "PARENT_RAW_CHAT_CANARY_9911"
        card_a = draft(client, proj_a, f"Check a quota. {chat_canary}")["card"]
        launched = client.post("/api/v1/runs", json=approval(proj_a, card_a))
        assert launched.status_code == 200
        run_a = launched.json()["run_id"]
        studio.runs.wait(run_a)

        # Project T: trashed project (must never leak into Plane 1)
        proj_t = client.post("/api/v1/projects", json={"name": "Trashed Secret Plan"}).json()["project_id"]
        assert client.delete(f"/api/v1/projects/{proj_t}").status_code == 200

        # Project X: tampered project (must never leak into Plane 1)
        proj_x = new_project(client)
        card_x = draft(client, proj_x, "Check a quota for tampered project.")["card"]
        run_x = client.post("/api/v1/runs", json=approval(proj_x, card_x)).json()["run_id"]
        studio.runs.wait(run_x)
        dossier_x = tmp_path / "projects" / proj_x / ".polyfax" / "runs" / run_x / "BUILD_DOSSIER.md"
        dossier_x.write_bytes(dossier_x.read_bytes() + b"\nTAMPERED")

        # Secret-bearing summary omission unit check
        secret_packed = workspace_context.pack_attached_projects([
            ("p_secret1234",
             "### Attached Project: Leaky (p_secret1234)\ntoken sk-1234567890abcdefghijklmnopqrstuvwxyz1234"),
            ("p_clean12345", "### Attached Project: CleanProj (p_clean12345)\nUnits:\n- clean_fn (rust)"),
        ])
        assert "p_secret1234" not in secret_packed
        assert "CleanProj" in secret_packed
        assert estimate_tokens(secret_packed) <= workspace_context.ATTACHED_PROJECTS_POOL_TOKENS

        # Project B: follow-up spawned from Project A (Iterate explicitly attaches certified parent A into B's vault)
        before_count = len(transport.payloads)
        proj_b = client.post("/api/v1/projects", json={
            "name": "Provisional prompt name", "parent_id": proj_a, "provisional_name": True,
        }).json()["project_id"]
        vault_b = client.get(f"/api/v1/projects/{proj_b}/vault").json()
        assert [p["source_project_id"] for p in vault_b["attached_projects"]] == [proj_a]
        card_b = draft(client, proj_b, "Build an improved quota check.")["card"]
        # Provisional name must auto-upgrade to drafted blueprint title
        meta_b = client.get(f"/api/v1/projects/{proj_b}").json()["project"]
        assert meta_b["name"] == card_b["architecture_summary"]["title"]
        assert meta_b["parent_id"] == proj_a
        assert meta_b["parent_name"] == card_a["architecture_summary"]["title"]

        run_b = client.post("/api/v1/runs", json=approval(proj_b, card_b)).json()["run_id"]
        studio.runs.wait(run_b)

        new_payloads = transport.payloads[before_count:]
        planner_payloads = [
            p for p in new_payloads if p["messages"][0]["content"].startswith("You are the Polyfax planner")
        ]
        builder_payloads = [p for p in new_payloads if p["messages"][0]["content"].startswith("POLYFAX COMPILER")]
        assert planner_payloads and builder_payloads

        # Plane 1 received bounded ATTACHED PROJECTS with parent A, excluding chat canary, trashed T, tampered X
        first_planner_user = user_text(planner_payloads[0])
        assert "## ATTACHED PROJECTS" in first_planner_user
        assert "### Attached Project:" in first_planner_user
        assert proj_a in first_planner_user
        assert "check_quota" in first_planner_user
        assert chat_canary not in first_planner_user
        assert proj_t not in first_planner_user
        assert "Trashed Secret Plan" not in first_planner_user
        assert proj_x not in first_planner_user

        # Plane 2 Builder received ZERO bytes of Attached Projects Context or parent metadata/chat
        for payload in builder_payloads:
            blob = json.dumps(payload)
            assert "ATTACHED PROJECTS" not in blob
            assert "Attached Project:" not in blob
            assert proj_a not in blob
            assert chat_canary not in blob
    finally:
        studio.close()


@needs
def test_browser_auto_new_project_active_indicator_and_phase_timer(tmp_path):
    """End-to-end browser verification of auto-new project, Active Project Indicator, and Plan vs Build timer."""
    pw = pytest.importorskip("playwright.sync_api")

    transport = _SlowPlanTransport(
        planner=planner_replies(), compile={"check_quota": body(QUOTA_RUST)}, plan_delay=1.25
    )
    studio = Studio(tmp_path / "projects", transport=transport)

    with _running_server(studio) as base, pw.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.goto(f"{base}/?token={TOKEN}")
        page.wait_for_selector("#active-project-name")
        assert page.locator("#active-project-name").inner_text() == "No project open"
        assert page.locator("#hud-clock").inner_text() == "Idle 00:00"

        # Prompt 1: starts with no project open -> auto-creates Project 1, Plan timer ticks > 00:00
        page.fill("#prompt", "Check a quota for project one.")
        page.press("#prompt", "Enter")

        # During planning, Plan timer must tick > 00:00 and never show Build
        page.wait_for_function(
            """() => {
                const el = document.getElementById('hud-clock');
                return el && el.dataset.phase === 'plan' && /^Plan 00:0[1-9]/.test(el.textContent);
            }""",
            timeout=10000,
        )
        plan1_clock = page.locator("#hud-clock").inner_text()
        assert plan1_clock.startswith("Plan ") and plan1_clock != "Plan 00:00"

        page.wait_for_selector("#approve-run", timeout=15000)
        proj1_id = page.locator("#active-project-id").inner_text().strip()
        assert proj1_id.startswith("p_")
        assert page.locator("#active-project-name").inner_text() == "quota"

        # Approve -> Build timer starts and completes BUILD_CERTIFIED
        page.click("#approve-run")
        page.wait_for_function(
            "() => document.getElementById('hud-clock')?.dataset.phase === 'build'",
            timeout=10000,
        )
        page.wait_for_selector("#run-card", timeout=60000)
        assert "BUILD_CERTIFIED" in page.locator("#run-card").inner_text()
        assert page.locator("#hud-clock").get_attribute("data-phase") == "build"
        assert page.locator("#hud-clock").inner_text().startswith("Build ")

        # A certified project grows in place by default; "New Project" sends Prompt 2 to Project 2, whose parent
        # is Project 1
        page.wait_for_selector("#grow-extend.active")
        assert page.locator("#grow-extend").inner_text() == "Extend Build (v1 \u2192 v2)"
        page.click("#grow-new")
        page.fill("#prompt", "Check a quota for project two.")
        page.press("#prompt", "Enter")

        # Immediately switches to Project 2 and ticks Plan timer (NEVER Build timer!)
        page.wait_for_function(
            """(p1) => {
                const id = document.getElementById('active-project-id')?.textContent?.trim();
                const clock = document.getElementById('hud-clock');
                return id && id !== p1 && clock?.dataset.phase === 'plan' && /^Plan 00:0[1-9]/.test(clock.textContent);
            }""",
            arg=proj1_id,
            timeout=10000,
        )
        page.wait_for_selector("#approve-run", timeout=15000)
        proj2_id = page.locator("#active-project-id").inner_text().strip()
        assert proj2_id != proj1_id
        assert "Follow-up of: quota" in page.locator("#active-project-parent").inner_text()

        # Project 1 remains completely untouched in the rail and on disk
        proj1_view = httpx.get(f"{base}/api/v1/projects/{proj1_id}", headers={"x-polyfax-token": TOKEN}).json()
        assert len([m for m in proj1_view["chat"] if m["role"] == "user"]) == 1
        assert proj1_view["run"]["exit_code"] == 0

        # Active Project Indicator remains visible when Left Rail is collapsed
        page.click("#rail-toggle")
        assert page.locator("#active-project-name").is_visible()
        assert page.locator("#active-project-id").is_visible()

        # Unbuilt draft reply stays inside the SAME project (Project 2 is READY_FOR_APPROVAL, unlaunched)
        page.fill("#prompt", "Clarification: keep the limit inclusive.")
        page.press("#prompt", "Enter")
        page.wait_for_selector("#approve-run", timeout=15000)
        assert page.locator("#active-project-id").inner_text().strip() == proj2_id

        assert not page_errors, page_errors
        browser.close()
