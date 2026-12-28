"""Budget ledger, progress functional, Rung-0 filter, prompt-prefix invariance and reply decoding."""

from __future__ import annotations

import pytest
from support import APPROVAL, quota_design

from polyfax_agent.consistency.blueprint_builder import unit_uid
from polyfax_agent.control.context_compiler import SoftwareEpochContextCompiler
from polyfax_agent.control.deepseek_provider import FLASH, PRO, Completion, Provider, parse_usage
from polyfax_agent.control.json_recovery import JsonRecoveryError, decode_json_4tier
from polyfax_agent.control.protocol import POLYFAX_IMMUTABLE_COMPILER_PROTOCOL
from polyfax_agent.governance.budget import BudgetGovernor, Pricing, closing_reserve, verify_chain
from polyfax_agent.governance.progress import ProgressTracker
from polyfax_agent.governance.refutation_ledger import RefutationLedger, normalized_ast_hash
from polyfax_agent.planner.action_card_service import checkable
from polyfax_agent.schemas.errors import BudgetExhausted, IntegrityError, PreflightError
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.verify_core import schema_prover


def governor(tmp_path, cap=1.0, plane="builder", run="r1"):
    return BudgetGovernor(StateDB(tmp_path / "s.sqlite"), run, plane, cap)


def test_reservation_refuses_before_spending_and_protects_the_closing_reserve(tmp_path):
    gov = governor(tmp_path, cap=0.05)
    assert closing_reserve(0.05) == 0.04 and closing_reserve(2.0) == 0.2
    with pytest.raises(BudgetExhausted):
        gov.reserve("role3_compiler", FLASH, 9000, 8000)
    assert gov.spent() == 0.0
    hold = gov.reserve("role4_dual_critic", FLASH, 9000, 8000)  # closing roles may use the reserve
    gov.settle(hold, 1000, 800, 100)
    assert 0 < gov.spent() < hold.usd


def test_planner_allowance_is_separate_from_build_budgets(tmp_path):
    builder = governor(tmp_path, cap=1.0)
    planner = governor(tmp_path, cap=0.50, plane="planner", run="plan_1")
    builder.settle(builder.reserve("role3_compiler", FLASH, 1000, 1000), 1000, 0, 1000)
    assert planner.available("planner") == pytest.approx(0.50)
    with pytest.raises(BudgetExhausted):
        planner.reserve("planner", PRO, 400_000, 100_000)


def test_billing_chain_detects_edits(tmp_path):
    gov = governor(tmp_path)
    gov.settle(gov.reserve("role3_compiler", FLASH, 100, 100), 100, 50, 20)
    assert verify_chain(gov.db) == 2
    gov.db.execute("UPDATE billing_hash_chain SET usd = 0 WHERE kind = 'SETTLE'")
    with pytest.raises(IntegrityError):
        verify_chain(gov.db)


def test_packaged_pricing_and_override(tmp_path):
    assert Pricing.load().cost(FLASH, 1_000_000, 0, 0) == pytest.approx(0.30)
    assert Pricing.load().cost(FLASH, 1_000_000, 1_000_000, 0) == pytest.approx(0.006)
    override = tmp_path / "p.json"
    override.write_text('{"providers": {"deepseek": {"base_url": "x", "models": {}}}}')
    with pytest.raises(PreflightError):
        Pricing.load(override).cost(FLASH, 1, 0, 0)


class Recorder:
    def __init__(self):
        self.payloads = []

    def complete(self, payload):
        self.payloads.append(payload)
        return Completion('{"ok": true}', 100, 0, 5)


def test_flash_and_pro_request_shapes(tmp_path):
    recorder = Recorder()
    provider = Provider(governor(tmp_path), recorder)
    provider.call("role3_compiler", "s", "u")
    provider.call("role1_architect", "s", "u")
    flash, pro = recorder.payloads
    assert flash["model"] == FLASH and flash["thinking"] == {"type": "disabled"} and flash["temperature"] == 0.0
    assert flash["max_tokens"] == 4096 and flash["response_format"] == {"type": "json_object"}
    assert pro["model"] == PRO and pro["reasoning_effort"] == "low" and pro["max_tokens"] >= 6144
    assert "thinking" not in pro


def test_cached_tokens_are_read_from_either_field():
    assert parse_usage({"usage": {"prompt_tokens": 9, "prompt_cache_hit_tokens": 4}}) == (9, 4, 0)
    assert parse_usage({"usage": {"prompt_tokens": 9, "prompt_tokens_details": {"cached_tokens": 6}}}) == (9, 6, 0)


def test_json_recovery_ladder():
    assert decode_json_4tier('{"a":1}') == ({"a": 1}, 1)
    assert decode_json_4tier('```json\n{"a":1}\n```')[1] == 2
    assert decode_json_4tier('sure: {"a":"}"} done')[1] == 3
    assert decode_json_4tier('{"body_code":"x\n\ty"}') == ({"body_code": "x\n\ty"}, 4)
    for bad in ('{"a":NaN}', "[1]", "{", "nothing"):
        with pytest.raises(JsonRecoveryError):
            decode_json_4tier(bad)


def test_progress_gives_nothing_for_oscillation_or_noise():
    tracker = ProgressTracker()
    tracker.observe("WAVE_COMMITTED", waves=(1, 4), gates=(6, 6), suites=(1, 4))
    peak = tracker.value
    for _ in range(10):
        tracker.observe("GATE_BREAK", waves=(1, 4), gates=(2, 6), suites=(0, 4))
        tracker.observe("GATE_PASS", waves=(1, 4), gates=(6, 6), suites=(1, 4))
    assert tracker.value == peak and tracker.window_delta(20) == 0.0
    for event in ("SYNTAX_ERROR", "JSON_PARSE_ERROR", "TOOLCHAIN_ENV_FAULT", "VACUOUS_EDIT", "RUNG0_DUPLICATE"):
        assert tracker.observe(event, waves=(4, 4), gates=(6, 6), suites=(4, 4), mep_id=event).delta == 0.0


def test_refutation_credit_is_capped():
    tracker = ProgressTracker()
    for number in range(50):
        tracker.observe("REFUTATION_STAGE_4", waves=(0, 4), gates=(0, 6), suites=(0, 4), mep_id=f"m{number}")
    assert 0 < tracker.value <= 0.40


def test_rung_zero_blocks_repeats_but_not_new_repairs(tmp_path):
    ledger = RefutationLedger(StateDB(tmp_path / "s.sqlite"), "r1")
    uid = unit_uid("f", "python", "f(In) -> Out")
    first = "total = input.a + 1\nreturn Out(x=total)"
    renamed = "acc = input.a + 1\nreturn Out(x=acc)"
    repaired = "total = input.a + 2\nreturn Out(x=total)"
    ledger.record(uid, normalized_ast_hash("python", first), "dep", "Do not repeat.")
    assert ledger.blocks(uid, normalized_ast_hash("python", first), "dep")
    assert ledger.blocks(uid, normalized_ast_hash("python", renamed), "dep")
    assert not ledger.blocks(uid, normalized_ast_hash("python", repaired), "dep")
    assert not ledger.blocks("u_other", normalized_ast_hash("python", first), "dep")


def test_prompt_prefix_is_byte_stable_across_thirty_six_calls():
    design = quota_design()
    uids = {u.name: unit_uid(u.name, u.language, u.signature) for u in design.units}
    compiler = SoftwareEpochContextCompiler(design, uids)
    digests, prefixes = set(), set()
    for number in range(36):
        task = compiler.task("MODE: COMPILE\nTARGET uid=u name=check_quota",
                             {"PREVIOUS FAILURE": f"failure {number} " * number})
        assert len(task.encode()) / 3.5 <= 1800
        digests.add(compiler.prefix_digest)
        prefixes.add(compiler.prefix)
    assert len(digests) == len(prefixes) == 1
    assert compiler.prefix.startswith(POLYFAX_IMMUTABLE_COMPILER_PROTOCOL)
    assert SoftwareEpochContextCompiler(design, uids).prefix_digest in digests
    assert APPROVAL not in compiler.prefix
    before = compiler.block_a
    compiler.new_epoch([f"lesson {i}" for i in range(20)])
    assert compiler.block_a == before and compiler.prefix_digest not in digests
    assert compiler.block_b.count("\n- ") == 6


def test_open_schemas_compare_without_recursing_forever():
    open_object = {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"}}}
    assert schema_prover.inclusion_counterexample(open_object, open_object) == (False, None)
    listed = {"type": "array"}
    assert schema_prover.inclusion_counterexample(listed, listed) == (False, None)


def test_unenforceable_planner_predicates_are_listed_not_obeyed():
    kept, notes = checkable("f", ["input.a > 0", "input.a is an integer", "g(input) == 1"])
    assert kept == ["input.a > 0"]
    assert [n["statement"].split(": ", 1)[1] for n in notes] == ["input.a is an integer", "g(input) == 1"]
