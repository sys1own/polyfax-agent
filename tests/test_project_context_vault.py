"""Per-project Context Vault isolation, 10-project scaling, opt-in attachment, non-transitivity, and tamper guards."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from support import QUOTA_RUST, body, user_text
from test_web_api_and_sse import (
    WebTransport,
    approval,
    draft,
    make,
    needs,
    new_project,
    planner_replies,
)

from polyfax_agent import cli
from polyfax_agent.control.deepseek_provider import estimate_tokens
from polyfax_agent.planner import workspace_context


def _emitter_design(index: int, *, unit_name: str | None = None, title: str | None = None) -> dict[str, Any]:
    """Zero-model deterministic Python emitter design that certifies at $0.00."""
    uname = unit_name or f"gate_rule_{index}"
    kernel_spec = {
        "numeric": "int",
        "outputs": {
            "total": {
                "op": "min",
                "args": [
                    {"op": "add", "args": [{"var": "used"}, {"var": "amount"}]},
                    {"var": "limit"},
                ],
            }
        },
    }
    return {
        "schema_version": "polyfax.design.v1",
        "mode": "GREENFIELD",
        "title": title or f"Deterministic Gate {index}",
        "summary": f"Deterministic policy kernel #{index} with unique marker MARKER_PROJ_{index}.",
        "types": {
            "KIn": {"used": "int", "amount": "int", "limit": "int"},
            "KOut": {"total": "int"},
        },
        "units": [
            {
                "name": uname,
                "language": "python",
                "signature": f"{uname}(KIn) -> KOut",
                "spec": f"Saturating sum clamped to limit for kernel #{index}.",
                "emitter_kind": "NUMERICAL_MATH_KERNEL",
                "emitter_spec_jcs": json.dumps(kernel_spec),
                "preconditions": [
                    "input.used >= 0",
                    "input.amount >= 0",
                    "input.limit >= 0",
                    "input.used <= 1000000",
                    "input.amount <= 1000000",
                ],
                "postconditions": ["output.total <= input.limit", "output.total >= 0"],
                "invariants": [],
                "callees": [],
            }
        ],
        "assumptions": [],
        "cases": [
            {
                "case_id": f"c_{index}_ok1",
                "unit": uname,
                "kind": "ok",
                "input_jcs": json.dumps({"used": index, "amount": 2, "limit": index + 10}),
                "expect_jcs": json.dumps({"ok": {"total": index + 2}}),
                "authority": "HUMAN_SUPPLIED",
            },
            {
                "case_id": f"c_{index}_ok2",
                "unit": uname,
                "kind": "ok",
                "input_jcs": json.dumps({"used": index + 5, "amount": 10, "limit": index + 8}),
                "expect_jcs": json.dumps({"ok": {"total": index + 8}}),
                "authority": "HUMAN_SUPPLIED",
            },
        ],
    }


def _certify_emitter_project(studio, client, index: int, *, unit_name: str | None = None,
                             title: str | None = None) -> tuple[str, str]:
    pid = client.post("/api/v1/projects", json={"name": title or f"Deterministic Gate {index}"}).json()["project_id"]
    imported = client.post("/api/v1/plan/import", json={
        "project_id": pid,
        "design": _emitter_design(index, unit_name=unit_name, title=title),
        "request": f"Deterministic policy gate {index}",
    })
    assert imported.status_code == 200, imported.text
    card = imported.json()["card"]
    launched = client.post("/api/v1/runs", json=approval(pid, card))
    assert launched.status_code == 200, launched.text
    run_id = launched.json()["run_id"]
    studio.runs.wait(run_id)
    view = client.get(f"/api/v1/projects/{pid}/runs/{run_id}").json()
    assert view["exit_code"] == 0 and view["verdict"] == "BUILD_CERTIFIED", view
    return pid, run_id


def test_ten_project_scaling_isolation_zero_global_leakage(tmp_path):
    """10 certified projects in --projects-dir contribute 0 bytes / 0 tokens to Project #11's Planner prompt."""
    transport = WebTransport(planner=planner_replies())
    studio, client = make(tmp_path, transport)
    try:
        seeded: list[tuple[str, str]] = []
        for idx in range(1, 11):
            seeded.append(_certify_emitter_project(studio, client, idx))

        # Project #11 has an empty Context Vault
        proj_11 = new_project(client)
        vault_11 = client.get(f"/api/v1/projects/{proj_11}/vault").json()
        assert vault_11["attached_projects"] == []
        assert vault_11["repos"] == []
        assert vault_11["files"] == []
        assert vault_11["total_active_tokens"] == 0
        assert len(vault_11["attachable_projects"]) == 10

        before = len(transport.payloads)
        view = draft(client, proj_11, "Check a quota with zero cross-project leakage.")
        assert view["planner_context"]["attached_projects_used"] == 0
        assert view["planner_context"]["attached_project_tokens_injected"] == 0

        planner_prompts = [
            user_text(p) for p in transport.payloads[before:]
            if p["messages"][0]["content"].startswith("You are the Polyfax planner")
        ]
        assert planner_prompts
        for prompt in planner_prompts:
            assert "## ATTACHED PROJECTS" not in prompt
            assert estimate_tokens(prompt) < workspace_context.INPUT_CAP_TOKENS
            for idx, (pid, _) in enumerate(seeded, 1):
                assert pid not in prompt
                assert f"MARKER_PROJ_{idx}" not in prompt
                assert f"gate_rule_{idx}" not in prompt
    finally:
        studio.close()


def test_per_project_vault_isolation_between_projects(tmp_path):
    """Uploaded files and attached projects in Project A never appear in Project B's vault or Planner prompt."""
    transport = WebTransport(planner=planner_replies())
    studio, client = make(tmp_path, transport)
    try:
        src_id, _ = _certify_emitter_project(studio, client, 1, unit_name="alpha_rule", title="Alpha Rule")
        proj_a = new_project(client)
        proj_b = new_project(client)

        # Upload a file and attach src_id into proj_a ONLY
        uploaded = client.post(
            f"/api/v1/projects/{proj_a}/uploads",
            files={"file": ("spec_a.md", b"# Spec A\nUNIQUE_FILE_CANARY_ALPHA 42\n", "text/markdown")},
        )
        assert uploaded.status_code == 200, uploaded.text
        attached = client.post(f"/api/v1/projects/{proj_a}/vault/projects", json={"source_project_id": src_id})
        assert attached.status_code == 200, attached.text

        vault_a = client.get(f"/api/v1/projects/{proj_a}/vault").json()
        assert len(vault_a["files"]) == 1
        assert [p["source_project_id"] for p in vault_a["attached_projects"]] == [src_id]
        assert vault_a["total_active_tokens"] > 0

        # Project B must have a completely empty vault
        vault_b = client.get(f"/api/v1/projects/{proj_b}/vault").json()
        assert vault_b["files"] == []
        assert vault_b["repos"] == []
        assert vault_b["attached_projects"] == []
        assert vault_b["total_active_tokens"] == 0

        before = len(transport.payloads)
        draft(client, proj_b, "Check a quota independently.")
        prompts_b = [
            user_text(p) for p in transport.payloads[before:]
            if p["messages"][0]["content"].startswith("You are the Polyfax planner")
        ]
        assert prompts_b
        for prompt in prompts_b:
            assert "UNIQUE_FILE_CANARY_ALPHA" not in prompt
            assert src_id not in prompt
            assert "alpha_rule" not in prompt
    finally:
        studio.close()


@needs
def test_attached_project_lifecycle_plane2_airgap_mute_preview_and_detach(tmp_path):
    """Attach -> Plane 1 sees summary, Plane 2 sees 0 bytes -> Preview -> Mute -> Restore -> Detach (source intact)."""
    transport = WebTransport(planner=planner_replies(), compile={"check_quota": body(QUOTA_RUST)})
    studio, client = make(tmp_path, transport)
    try:
        src_id, src_run = _certify_emitter_project(studio, client, 2, unit_name="beta_scorer", title="Beta Scorer")
        target_id = new_project(client)

        # Attach src_id into target_id (and test idempotent re-attach)
        r1 = client.post(f"/api/v1/projects/{target_id}/vault/projects", json={"source_project_id": src_id})
        assert r1.status_code == 200, r1.text
        r2 = client.post(f"/api/v1/projects/{target_id}/vault/projects", json={"source_project_id": src_id})
        assert r2.status_code == 200 and len(r2.json()["vault"]["attached_projects"]) == 1

        # Preview returns exact summary + BLAKE3 digest
        preview = client.get(f"/api/v1/projects/{target_id}/vault/projects/{src_id}/preview")
        assert preview.status_code == 200, preview.text
        pdata = preview.json()
        assert pdata["source_project_id"] == src_id
        assert pdata["source_run_id"] == src_run
        assert len(pdata["summary_blake3_digest"]) == 64
        assert "beta_scorer" in pdata["summary"]

        # Draft & build in target_id: Plane 1 sees attached project, Plane 2 sees 0 bytes
        before = len(transport.payloads)
        view = draft(client, target_id, "Check a quota compatible with Beta Scorer.")
        assert view["planner_context"]["attached_projects_used"] == 1
        assert view["planner_context"]["attached_project_ids"] == [src_id]
        run_id = client.post("/api/v1/runs", json=approval(target_id, view["card"])).json()["run_id"]
        studio.runs.wait(run_id)

        new_payloads = transport.payloads[before:]
        planner_payloads = [
            p for p in new_payloads if p["messages"][0]["content"].startswith("You are the Polyfax planner")
        ]
        builder_payloads = [p for p in new_payloads if p["messages"][0]["content"].startswith("POLYFAX COMPILER")]
        assert planner_payloads and builder_payloads
        assert "## ATTACHED PROJECTS" in user_text(planner_payloads[0])
        assert "beta_scorer" in user_text(planner_payloads[0])
        for bp in builder_payloads:
            blob = json.dumps(bp)
            assert "ATTACHED PROJECTS" not in blob
            assert "beta_scorer" not in blob
            assert src_id not in blob

        # Mute (active=False) -> 0 bytes in Planner prompt
        muted = client.patch(f"/api/v1/projects/{target_id}/vault/projects/{src_id}", json={"active": False})
        assert muted.status_code == 200 and muted.json()["vault"]["attached_active_count"] == 0
        before_muted = len(transport.payloads)
        view_muted = draft(client, target_id, "Check a quota while muted.")
        assert view_muted["planner_context"]["attached_projects_used"] == 0
        for p in transport.payloads[before_muted:]:
            assert "beta_scorer" not in user_text(p)

        # Restore (active=True) -> back in Planner prompt
        restored = client.patch(f"/api/v1/projects/{target_id}/vault/projects/{src_id}", json={"active": True})
        assert restored.status_code == 200 and restored.json()["vault"]["attached_active_count"] == 1
        before_restored = len(transport.payloads)
        view_restored = draft(client, target_id, "Check a quota after restore.")
        assert view_restored["planner_context"]["attached_projects_used"] == 1
        assert any("beta_scorer" in user_text(p) for p in transport.payloads[before_restored:])

        # Detach -> removed from target_id's vault, source project untouched & audit passes
        detached = client.delete(f"/api/v1/projects/{target_id}/vault/projects/{src_id}")
        assert detached.status_code == 200 and detached.json()["vault"]["attached_projects"] == []
        assert client.get(f"/api/v1/projects/{src_id}/runs/{src_run}/audit").status_code == 200
    finally:
        studio.close()


def test_attached_projects_are_strictly_non_transitive(tmp_path):
    """Attaching A -> B and B -> C gives C ONLY B's verified summary, never A's."""
    transport = WebTransport(planner=planner_replies())
    studio, client = make(tmp_path, transport)
    try:
        proj_a, _ = _certify_emitter_project(studio, client, 1, unit_name="unit_only_in_a", title="Project A")
        proj_b, _ = _certify_emitter_project(studio, client, 2, unit_name="unit_only_in_b", title="Project B")
        proj_c = new_project(client)

        r_ab = client.post(f"/api/v1/projects/{proj_b}/vault/projects", json={"source_project_id": proj_a})
        r_bc = client.post(f"/api/v1/projects/{proj_c}/vault/projects", json={"source_project_id": proj_b})
        assert r_ab.status_code == 200 and r_bc.status_code == 200

        before = len(transport.payloads)
        draft(client, proj_c, "Check a quota referencing Project B.")
        prompts = [
            user_text(p) for p in transport.payloads[before:]
            if p["messages"][0]["content"].startswith("You are the Polyfax planner")
        ]
        assert prompts
        assert "unit_only_in_b" in prompts[0]
        assert proj_b in prompts[0]
        assert "unit_only_in_a" not in prompts[0]
        assert proj_a not in prompts[0]
    finally:
        studio.close()


def test_fail_closed_self_attach_unverified_trashed_and_tampered_guards(tmp_path):
    """Self-attach (400), unverified (400), trashed (404), and tampered (422 + auto-exclusion from Planner)."""
    transport = WebTransport(planner=planner_replies())
    studio, client = make(tmp_path, transport)
    try:
        cert_id, cert_run = _certify_emitter_project(studio, client, 3, unit_name="gamma_gate", title="Gamma Gate")
        draft_id = new_project(client)
        target_id = new_project(client)

        # Self-attachment -> 400
        self_att = client.post(f"/api/v1/projects/{cert_id}/vault/projects", json={"source_project_id": cert_id})
        assert self_att.status_code == 400 and self_att.json()["error"]["code"] == "SELF_ATTACH_REFUSED"

        # Unverified / draft project -> 400
        unverified = client.post(f"/api/v1/projects/{target_id}/vault/projects", json={"source_project_id": draft_id})
        assert unverified.status_code == 400 and unverified.json()["error"]["code"] == "PROJECT_NOT_CERTIFIED"

        # Trashed project -> 404
        trashed_id, _ = _certify_emitter_project(studio, client, 4, unit_name="delta_gate", title="Delta Gate")
        assert client.delete(f"/api/v1/projects/{trashed_id}").status_code == 200
        trashed_att = client.post(
            f"/api/v1/projects/{target_id}/vault/projects", json={"source_project_id": trashed_id}
        )
        assert trashed_att.status_code == 404

        # Attach cert_id cleanly first, then tamper 1 byte in cert_id's BUILD_DOSSIER.md
        att_ok = client.post(f"/api/v1/projects/{target_id}/vault/projects", json={"source_project_id": cert_id})
        assert att_ok.status_code == 200
        dossier = tmp_path / "projects" / cert_id / ".polyfax" / "runs" / cert_run / "BUILD_DOSSIER.md"
        dossier.write_bytes(dossier.read_bytes() + b"X")

        # New attachment of tampered source -> HTTP 422
        other_target = new_project(client)
        tampered_att = client.post(
            f"/api/v1/projects/{other_target}/vault/projects", json={"source_project_id": cert_id}
        )
        assert tampered_att.status_code == 422

        # Already-attached entry in target_id is flagged as tampered/unavailable AND excluded from Planner prompts
        vault_view = client.get(f"/api/v1/projects/{target_id}/vault").json()
        entry = vault_view["attached_projects"][0]
        assert entry["source_unavailable"] is True and entry["source_tampered"] is True
        assert entry["effective_active"] is False

        before = len(transport.payloads)
        view = draft(client, target_id, "Check a quota after source tamper.")
        assert view["planner_context"]["attached_projects_used"] == 0
        for p in transport.payloads[before:]:
            assert "gamma_gate" not in user_text(p)
    finally:
        studio.close()


def test_cli_attach_project_parity_and_fail_closed_exit_codes(tmp_path):
    """CLI --attach-project injects certified project into Plane 1, exits 5 on unverified and 6 on tampered."""
    transport = WebTransport(planner=planner_replies())
    studio, client = make(tmp_path, transport)
    try:
        cert_id, cert_run = _certify_emitter_project(studio, client, 5, unit_name="cli_gate_fn", title="CLI Gate")
        unverified_id = new_project(client)
    finally:
        studio.close()

    cert_dir = tmp_path / "projects" / cert_id
    unverified_dir = tmp_path / "projects" / unverified_id
    cli_target = tmp_path / "cli_target"
    cli_target.mkdir()

    runner = CliRunner()
    # Unverified project -> exit 5
    res_unverified = runner.invoke(
        cli.cli,
        ["--project", str(cli_target), "plan", "--attach-project", str(unverified_dir), "Check a quota."],
        obj=WebTransport(planner=planner_replies()),
    )
    assert res_unverified.exit_code != 0
    assert isinstance(res_unverified.exception, Exception) or res_unverified.exit_code == 5

    # Certified project -> attaches and injects into Planner prompt
    cli_transport = WebTransport(planner=planner_replies())
    res_ok = runner.invoke(
        cli.cli,
        ["--project", str(cli_target), "plan", "--attach-project", str(cert_dir), "Check a quota."],
        obj=cli_transport,
    )
    assert res_ok.exit_code == 0, res_ok.output
    prompts = [
        user_text(p) for p in cli_transport.payloads
        if p["messages"][0]["content"].startswith("You are the Polyfax planner")
    ]
    assert prompts and "## ATTACHED PROJECTS" in prompts[0] and "cli_gate_fn" in prompts[0]

    # Tamper source project -> IntegrityError (exit 6 via main())
    dossier = Path(cert_dir) / ".polyfax" / "runs" / cert_run / "BUILD_DOSSIER.md"
    dossier.write_bytes(dossier.read_bytes() + b"!")
    with pytest.raises(SystemExit) as exited:
        cli.main(
            ["--project", str(cli_target), "plan", "--attach-project", str(cert_dir), "Check a quota."],
            transport=WebTransport(planner=planner_replies()),
        )
    assert exited.value.code == 6
