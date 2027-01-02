"""DeepSeek chat provider with pre-reservation and reconciliation around every call."""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Protocol

import httpx

from polyfax_agent.control import credentials
from polyfax_agent.control.degeneration import EXPLAINED, DegenerationGuard
from polyfax_agent.control.json_recovery import JsonRecoveryError, decode_json_4tier
from polyfax_agent.governance.budget import BudgetGovernor, Pricing
from polyfax_agent.schemas.errors import BudgetExhausted, CallCancelled, PreflightError, ProviderError
from polyfax_agent.verify_core.leak_scanner import scan_text

FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"
# "planner" is Plane 1 and can be chosen (see `planner_model`). The architecture note is read by a person, not
# locked into a card, so it stays on the fast model.
ROLE_MODEL = {
    "planner": PRO, "planner_cases": FLASH, "planner_note": FLASH, "planner_repair": FLASH,
    "planner_reconcile": FLASH, "role1_architect": PRO,
    "role2_translator": FLASH, "role3_compiler": FLASH, "role4_dual_critic": FLASH,
}
PLANNER_MODEL_ENV = "POLYFAX_PLANNER_MODEL"
CASES_MODEL_ENV = "POLYFAX_CASES_MODEL"
# A reply cut off at its output ceiling is asked for once more, with this much room if the budget covers it.
TRUNCATION_RETRY_TOKENS = 8192
# The fast model at temperature 0 can fall into writing one thing over and over. DeepSeek ignores the two repetition
# penalties, so what breaks a loop is a little temperature and, failing that, thought.
RECOVERY_TEMPERATURE = 0.2
CASES_RETRY_TOKENS = 4096
# Thought comes out of the same ceiling as the reply: at 4096 a hard case spent all of it thinking and wrote nothing.
CASES_REASONING_TOKENS = 8192
CASES_REASONING_FLOOR = 4096
# The provider's name for why a reply ended, plus ours for a reply the host stopped.
LOOPED = "degenerate_loop"
PREFIX_TOKENS = 16  # the output ceiling of a call made only to fill the prefix cache
# A reasoning planner spends output tokens on thought before it writes, so it gets far more room. It is given
# less when the budget left cannot reserve that much, but never less than the floor: below it the call is refused.
PLANNER_PRO_TOKENS = 16384
PLANNER_PRO_RETRY_TOKENS = 24576
TRUNCATION_RETRY_STEP = 8192  # a reply cut off at that ceiling or above is asked for again with this much more
PLANNER_PRO_FLOOR_TOKENS = 6144
# Recomputing the check values of disputed cases takes thought. The fast model with thinking on does it in seconds;
# the planner model needs most of a minute and several times the price for the same answers.
RECONCILE_TOKENS = 16384
RECONCILE_FLOOR_TOKENS = 4096
# The provider's default effort is "high", at which one call can reason past its whole output ceiling and a
# multi-call plan outruns both its allowance and the person waiting. "low" still reasons.
PLANNER_EFFORT_ENV = "POLYFAX_PLANNER_REASONING_EFFORT"
PLANNER_EFFORTS = ("low", "high", "max")
# How often a caller that asked for it hears that a model call is still running (wall-clock cadence).
PULSE_SECONDS = 6.0
UNPARSED_NOTE = "\nThe previous reply was not one complete JSON object. Be more concise."
TRUNCATED_NOTE = ("\nThe previous reply was cut off at the output token limit. Reply again with one complete JSON "
                  "object and be compact: keep every unit and requirement, keep text short and case inputs small, "
                  "and give only the distinct cases "
                  "required, never a series that only steps one number.")
RECOVERY_NOTE = ("\nThe previous reply did not finish: it ran to its limit or repeated itself and was stopped. Do not "
                 "search by trial. Write each case once, on one line, write no long list or string out (use a $repeat "
                 "marker), and name any error that no input can cause in \"unreachable_errors\".")
# Every request is streamed, so the idle limit is between chunks, not for the whole reply. DeepSeek's keep-alive
# comments reset it while a request is queued, hence the separate limit on one whole attempt.
CONNECT_TIMEOUT_SECONDS = 15.0
IDLE_READ_TIMEOUT_SECONDS = 120.0
ATTEMPT_DEADLINE_SECONDS = 900.0
ATTEMPTS = 3
# A reply whose only fault is its JSON syntax is put right by the fast model: writing it out again with the planner
# model costs another full round of reasoning.
REPAIR_SYSTEM = "You repair the syntax of a JSON document. You never change what it says."
REPAIR_NOTE = ("MODE: REPAIR\nThe text under BROKEN was meant to be one JSON object and does not decode. Reply "
               "with that object as valid JSON. Fix only quotes, commas, brackets and escapes: keep every key, name, "
               "number and sentence exactly, and add nothing.\n\n## BROKEN\n")
REPAIR_MAX_TOKENS = 16384
log = logging.getLogger(__name__)


def planner_model(explicit: str | None = None) -> str:
    """The Plane 1 contract/architecture model: an explicit choice, else POLYFAX_PLANNER_MODEL, else Pro."""
    return (explicit or os.environ.get(PLANNER_MODEL_ENV) or "").strip() or ROLE_MODEL["planner"]


def cases_model(explicit: str | None = None) -> str:
    """The Plane 1 oracle-case drafting model: an explicit choice, else POLYFAX_CASES_MODEL, else Flash."""
    return (explicit or os.environ.get(CASES_MODEL_ENV) or "").strip() or ROLE_MODEL["planner_cases"]


def planner_effort() -> str:
    """How hard a Pro planner call reasons: POLYFAX_PLANNER_REASONING_EFFORT, else "low"."""
    effort = (os.environ.get(PLANNER_EFFORT_ENV) or "").strip().lower() or PLANNER_EFFORTS[0]
    if effort not in PLANNER_EFFORTS:
        raise PreflightError(f"{PLANNER_EFFORT_ENV} must be one of {', '.join(PLANNER_EFFORTS)}, not {effort!r}")
    return effort


def call_tag(label: str, about: str = "") -> str:
    """A call as the log names it: its label, and which units or which batch it is for, so that calls running side
    by side can be told apart."""
    if not about:
        return label
    return f"{label} {about}" if about.startswith("[") else f"{label}: {about}"


def pulse_text(label: str, stage: str, seconds: float, *, reasoning_tokens: int = 0, output_tokens: int = 0,
               about: str = "") -> str:
    """The line shown while a planner call is still running."""
    what = "drafting locked oracles" if label in ("plan:cases", "plan:enrich") else stage
    parts = [f"{seconds:.0f}s"]
    if reasoning_tokens > 0:
        parts.append(f"~{reasoning_tokens} reasoning tok")
    if output_tokens > 0:
        parts.append(f"~{output_tokens} output tok")
    return f"Planner {what} ({call_tag(label, about)}, {', '.join(parts)})..."


def estimate_tokens(text: str) -> int:
    """Deterministic over-estimate used for budgets and block limits (no tokenizer dependency)."""
    return math.ceil(len(text.encode()) / 3.5)


@dataclass(frozen=True)
class Completion:
    text: str
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    finish_reason: str = "stop"
    reasoning_tokens: int = 0  # part of completion_tokens
    loop: str = ""  # why the host stopped the reply: a key of degeneration.EXPLAINED


class Transport(Protocol):
    def complete(self, payload: dict[str, Any]) -> Completion: ...


def parse_usage(body: dict[str, Any]) -> tuple[int, int, int]:
    usage = body.get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    cached = usage.get("prompt_cache_hit_tokens")
    if cached is None:
        cached = details.get("cached_tokens") or 0
    return int(usage.get("prompt_tokens") or 0), int(cached), int(usage.get("completion_tokens") or 0)


class DeepSeekTransport:
    def __init__(self, base_url: str, api_key: str | None = None, *, idle_timeout: float = IDLE_READ_TIMEOUT_SECONDS,
                 connect_timeout: float = CONNECT_TIMEOUT_SECONDS, deadline: float = ATTEMPT_DEADLINE_SECONDS):
        key = api_key or credentials.process_key()[0]
        if not key:
            raise PreflightError("set DEEPSEEK_API_KEY (or DEEPSEEK_API) to call the model: in the shell, in a "
                                 ".env file, or with the Key pill in the workspace")
        if not credentials.usable(key):
            raise PreflightError("the DeepSeek API key holds spaces or characters an HTTP header cannot carry")
        self._key = credentials.usable(key)
        self.deadline = deadline
        self._client = httpx.Client(base_url=base_url, timeout=httpx.Timeout(idle_timeout, connect=connect_timeout),
                                    headers={"Authorization": f"Bearer {self._key}"})

    supports_cancel = True
    supports_progress = True
    supports_guard = True  # a reply that loops is stopped while it streams
    supports_prefix_cache = True  # a request that ends at shared context is served back to the calls that follow

    def complete(self, payload: dict[str, Any], cancel_event: threading.Event | None = None,
                 progress: Callable[[str], None] | None = None,
                 counters: dict[str, int] | None = None,
                 guard: Callable[[], DegenerationGuard] | None = None) -> Completion:
        """A streamed call, so a cancel closes the connection mid-generation and silence is noticed. Timeouts,
        disconnects, unreadable replies, 429 and 5xx are tried `ATTEMPTS` times; then it is a ProviderError."""
        cancel = cancel_event or threading.Event()
        streamed = {**payload, "stream": True, "stream_options": {"include_usage": True}}
        problem = "no attempt"
        for attempt in range(ATTEMPTS):
            if attempt:
                log.warning("DeepSeek attempt %d of %d failed (%s); retrying", attempt, ATTEMPTS, problem)
                if counters is not None:  # the caller's thread reports it
                    counters["retry"] = f"DeepSeek attempt {attempt} of {ATTEMPTS} failed ({problem}); trying again"
                cancel.wait(2.0 * attempt)
            _raise_if_cancelled(cancel)
            deadline = time.monotonic() + self.deadline
            try:
                with self._client.stream("POST", "/chat/completions", json=streamed) as response:
                    if response.status_code == 200:
                        done = _streamed_completion(response, cancel, deadline, progress, counters,
                                                    guard() if guard else None)
                        if done is not None:
                            return done
                        problem = "incomplete stream" if time.monotonic() < deadline else \
                            f"no complete reply within {self.deadline:.0f} seconds"
                        continue
                    response.read()
                    status, text = response.status_code, response.text
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
                problem = type(exc).__name__
                continue
            if status == 429 or status >= 500:
                problem = f"HTTP {status}"
                continue
            if status in (401, 403):  # the body of a refusal quotes part of the key
                raise ProviderError(f"DeepSeek HTTP {status}: the API key was refused")
            raise ProviderError(f"DeepSeek HTTP {status}: {credentials.redact(text, self._key)[:300]}")
        raise ProviderError(f"DeepSeek unreachable after retries: {problem}")


def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CallCancelled("the operator stopped the run during a model call")


def _streamed_completion(response: httpx.Response, cancel_event: threading.Event, deadline: float,
                         progress: Callable[[str], None] | None = None,
                         counters: dict[str, int] | None = None,
                         guard: DegenerationGuard | None = None) -> Completion | None:
    """Assemble server-sent chunks. None when the stream ended, or ran past `deadline`, before the reply and its
    usage arrived.

    Only `content` is the reply. A reasoning model streams `reasoning_content` first; it is never parsed, kept or
    shown, and only tells the caller which of the two is under way."""
    parts: list[str] = []
    usage, finish = None, ""
    thought_chars = 0
    for line in response.iter_lines():
        _raise_if_cancelled(cancel_event)
        if time.monotonic() > deadline:
            return None
        if not line.startswith("data:"):
            continue  # keep-alive comments
        data = line[5:].strip()
        if data == "[DONE]":
            break
        chunk = json.loads(data)
        usage = chunk if chunk.get("usage") else usage
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            content = delta.get("content") or ""
            reasoning = delta.get("reasoning_content") or ""
            parts.append(content)
            thought_chars += len(reasoning)
            if guard and content and guard.feed(content):
                # Leaving closes the connection, which stops the generation. No usage arrives after that, so the
                # output is counted here; the caller counts the prompt.
                text = "".join(parts)
                thought = math.ceil(thought_chars / 3.5)
                spent = max(len(parts), estimate_tokens(text)) + thought
                return Completion(text, 0, 0, spent, LOOPED, thought, guard.reason)
            if counters is not None:
                if reasoning:
                    counters["reasoning_chars"] = counters.get("reasoning_chars", 0) + len(reasoning)
                if content:
                    counters["content_chars"] = counters.get("content_chars", 0) + len(content)
            if progress and (content or reasoning):
                progress("writing" if content else "reasoning")
            finish = choice.get("finish_reason") or finish
    if usage is None or not finish:
        return None
    prompt, cached, completion = parse_usage(usage)
    thought = (usage["usage"].get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
    return Completion("".join(parts), prompt, cached, completion, finish, int(thought))


@dataclass(frozen=True)
class CallRecord:
    role: str
    model: str
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    usd: float
    parsed: bool
    label: str
    prefix_digest: str = ""
    finish_reason: str = "stop"
    max_tokens: int = 0
    diagnostic: str = ""  # TRUNCATED_JSON: cut off at max_tokens. DEGENERATE_LOOP: stopped while looping
    reasoning_tokens: int = 0
    detail: str = ""  # for a loop, what kind and how the reply ended


def _safe_tail(text: str) -> str:
    """The end of a looping reply, for the log. A tail that looks like it holds a secret is not kept."""
    # A backslash is written as a look-alike: repr() doubles a real one, and the sealed run record would then hold
    # what reads as a network path, which stops a certified run from being exported.
    tail = credentials.redact(text[-120:]).replace("\\", "\u29f5")
    return "[withheld: it matched a secret or path pattern]" if scan_text(tail) else tail


def _loop_detail(done: Completion) -> str:
    return f"{done.loop or 'loop'}: {EXPLAINED.get(done.loop, 'the reply looped')}; ended {_safe_tail(done.text)!r}"


class Provider:
    """Budgeted JSON calls. The transport is the only part that touches the network."""

    def __init__(self, governor: BudgetGovernor, transport: Transport | None = None, *,
                 planner: str | None = None, cases: str | None = None):
        self.governor = governor
        self.planner = planner_model(planner)
        self.cases = cases_model(cases)
        self.effort = planner_effort()
        self.transport = transport or DeepSeekTransport(Pricing.load().base_url if governor.pricing is None
                                                        else governor.pricing.base_url)
        self.calls: list[CallRecord] = []
        self.observer: Callable[[str, dict[str, Any]], None] | None = None
        self.cancel_event: threading.Event | None = None
        # Called every `pulse_seconds` of a running call with (its label, "reasoning" | "writing", seconds so far).
        self.pulse: Callable[[str, str, float], None] | None = None
        self.pulse_seconds = PULSE_SECONDS
        # Told (label, why) before anything is asked a second time, so that no repeated call goes unexplained.
        self.on_retry: Callable[[str, str], None] | None = None
        self.about = ""  # the units or batch the next calls are for, as the log says it
        self._unparsed = ""  # the text of the last reply that did not decode

    def model(self, role: str) -> str:
        if role == "planner":
            return self.planner
        if role == "planner_cases":
            return self.cases
        return ROLE_MODEL[role]

    def _complete(self, payload: dict[str, Any], label: str = "",
                  guard: Callable[[], DegenerationGuard] | None = None, call_id: str = "") -> Completion:
        """The transport call, abandoned within a few milliseconds of `cancel_event` whatever it is blocked on."""
        cancel = self.cancel_event
        emit_heartbeats = self.pulse is not None or self.observer is not None
        guarded = {"guard": guard} if guard and getattr(self.transport, "supports_guard", False) else {}
        if cancel is None and not emit_heartbeats and self.on_retry is None:
            return self.transport.complete(payload, **guarded)
        outcome: list[tuple[bool, Any]] = []
        finished = threading.Event()
        stage = ["reasoning" if payload["model"] == PRO else "writing"]
        counters = {"reasoning_chars": 0, "content_chars": 0}

        def work() -> None:
            try:
                if getattr(self.transport, "supports_progress", False):
                    done = self.transport.complete(payload, cancel, progress=lambda now: stage.__setitem__(0, now),
                                                   counters=counters, **guarded)
                elif cancel is not None and getattr(self.transport, "supports_cancel", False):
                    done = self.transport.complete(payload, cancel, **guarded)
                else:
                    done = self.transport.complete(payload, **guarded)
                outcome.append((True, done))
            except BaseException as exc:  # handed to the calling thread
                outcome.append((False, exc))
            finally:
                finished.set()

        started = time.monotonic()
        due = started + self.pulse_seconds
        told = ""

        def report_retry() -> None:
            nonlocal told
            said = counters.get("retry", "")
            if said != told:
                told = said
                self._retrying(label, said)

        threading.Thread(target=work, name="polyfax-model-call", daemon=True).start()
        while not finished.wait(0.05):
            _raise_if_cancelled(cancel)
            report_retry()
            if emit_heartbeats and time.monotonic() >= due:
                elapsed = time.monotonic() - started
                due += self.pulse_seconds
                reasoning_tok = math.ceil(counters["reasoning_chars"] / 3.5) if counters["reasoning_chars"] else 0
                output_tok = math.ceil(counters["content_chars"] / 3.5) if counters["content_chars"] else 0
                if self.pulse:
                    try:
                        self.pulse(label, stage[0], elapsed)
                    except Exception:  # a progress line that cannot be written must not lose a paid call
                        log.exception("could not report that a model call is still running")
                try:
                    self._observe("heartbeat", label=label, model=payload["model"], stage=stage[0], call_id=call_id,
                                  seconds=round(elapsed, 1), reasoning_tokens=reasoning_tok,
                                  output_tokens=output_tok)
                except Exception:
                    log.exception("could not observe heartbeat for running model call")
        report_retry()
        ok, value = outcome[0]
        if not ok:
            raise value
        return value

    def call(self, role: str, system: str, user: str, *, label: str = "", max_tokens: int = 4096,
             prefix_digest: str = "", temperature: float = 0.0, reasoning: bool = False,
             shared: str = "", effort: str = "",
             case_ceilings: tuple[int, int] | None = None) -> dict[str, Any] | None:
        """One JSON call. Returns None when the reply does not decode (costed, no credit).

        `shared` is context that several calls hold in common. It goes as a message of its own, ahead of `user`:
        DeepSeek caches whole messages, so a second call hits it, where one long message is only hit by a third."""
        model = self.model(role)
        messages = [{"role": "system", "content": system},
                    *([{"role": "user", "content": shared}] if shared else []), {"role": "user", "content": user}]
        payload: dict[str, Any] = {
            "model": model, "messages": messages, "response_format": {"type": "json_object"}}
        estimated = estimate_tokens(system + shared + user) + 64
        if model == PRO and role in ("planner", "planner_cases"):
            # The endpoint ignores a temperature while it thinks, so none is sent.
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = effort or ("low" if role == "planner_cases" else self.effort)
            wanted = max(max_tokens, PLANNER_PRO_TOKENS)
            room = self.governor.affordable_output(role, model, estimated, wanted)
            max_tokens = room if room >= PLANNER_PRO_FLOOR_TOKENS else wanted  # reserve() then refuses it
        elif reasoning and model != PRO:
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = "low"
            if role == "planner_cases":  # every case call that thinks gets the one ceiling, whoever asks
                max_tokens = max(max_tokens, CASES_REASONING_TOKENS)
            room = self.governor.affordable_output(role, model, estimated, max_tokens)
            max_tokens = room if room >= CASES_REASONING_FLOOR else max_tokens  # reserve() then refuses it
        elif role == "planner_reconcile":
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = "low"
            room = self.governor.affordable_output(role, model, estimated, RECONCILE_TOKENS)
            max_tokens = room if room >= RECONCILE_FLOOR_TOKENS else RECONCILE_TOKENS
        elif model == PRO and effort == "medium":
            # The endpoint runs "medium" as "high", which can think past 6144 tokens before it writes a word.
            payload["reasoning_effort"] = effort
            room = self.governor.affordable_output(role, model, estimated, PLANNER_PRO_TOKENS)
            max_tokens = room if room >= PLANNER_PRO_FLOOR_TOKENS else PLANNER_PRO_TOKENS
        elif model == PRO:
            max_tokens = max(max_tokens, 6144)
            payload["reasoning_effort"] = effort or "low"
        else:
            payload["thinking"] = {"type": "disabled"}
            payload["temperature"] = temperature
        payload["max_tokens"] = max_tokens
        _raise_if_cancelled(self.cancel_event)
        hold = self.governor.reserve(role, model, estimated, max_tokens)
        call_id = uuid.uuid4().hex[:12]  # one per request, so its progress lines are one row however many run
        try:
            self._observe("reserve", role=role, model=model, label=label, hold_usd=hold.usd, call_id=call_id)
            self._observe("start", role=role, model=model, label=label, call_id=call_id)
            guard = None if model == PRO else \
                (lambda: DegenerationGuard(cases=role == "planner_cases", ceilings=case_ceilings))
            done = self._complete(payload, label, guard, call_id)
        except BaseException:
            self.governor.release(hold)
            self._observe("release", role=role, model=model, label=label, hold_usd=hold.usd, call_id=call_id)
            raise
        # A stopped stream reports no usage: the prompt is then charged as estimated, with nothing cached.
        looped = done.finish_reason == LOOPED
        prompt_tokens = done.prompt_tokens or (estimated if looped else 0)
        usd = self.governor.settle(hold, prompt_tokens, done.cached_tokens, done.completion_tokens)
        try:
            value = decode_json_4tier(done.text)[0]
        except JsonRecoveryError:
            value = None
        self._unparsed = "" if value is not None else done.text
        diagnostic = "" if value is not None else \
            {"length": "TRUNCATED_JSON", LOOPED: "DEGENERATE_LOOP"}.get(done.finish_reason, "")
        detail = _loop_detail(done) if looped else ""
        if detail:
            log.warning("%s stopped after about %d output tokens: %s", label or role, done.completion_tokens, detail)
        self.calls.append(CallRecord(role, model, prompt_tokens, done.cached_tokens, done.completion_tokens,
                                     usd, value is not None, label, prefix_digest, done.finish_reason, max_tokens,
                                     diagnostic, done.reasoning_tokens, detail))
        self._observe("done", **asdict(self.calls[-1]), call_id=call_id)
        return value

    def warm(self, role: str, system: str, shared: str, *, label: str, effort: str = "") -> bool:
        """Send the context that the next calls of `role` share, so that the first of them already finds it in the
        provider's cache. The reply is not wanted; a failure only means those calls pay full price. True when
        the context was sent, so that those calls need not wait for one another."""
        if not getattr(self.transport, "supports_prefix_cache", False):
            return False
        model = self.model(role)
        payload: dict[str, Any] = {
            "model": model, "response_format": {"type": "json_object"}, "max_tokens": PREFIX_TOKENS,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": shared}]}
        # The cache is kept apart for each way of thinking, so this thinks the way the calls after it will.
        if model == PRO and role in ("planner", "planner_cases"):
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = effort or ("low" if role == "planner_cases" else self.effort)
        else:
            payload["thinking"] = {"type": "disabled"}
            payload["temperature"] = 0.0
        estimated = estimate_tokens(system + shared) + 64
        _raise_if_cancelled(self.cancel_event)
        try:
            hold = self.governor.reserve(role, model, estimated, PREFIX_TOKENS)
        except BudgetExhausted:
            return False
        call_id = uuid.uuid4().hex[:12]
        try:
            self._observe("start", role=role, model=model, label=label, call_id=call_id)
            done = self._complete(payload, label, call_id=call_id)
        except ProviderError as exc:
            self.governor.release(hold)
            log.warning("%s failed: %s", label, exc)
            return False
        except BaseException:
            self.governor.release(hold)
            raise
        usd = self.governor.settle(hold, done.prompt_tokens, done.cached_tokens, done.completion_tokens)
        self.calls.append(CallRecord(role, model, done.prompt_tokens, done.cached_tokens, done.completion_tokens,
                                     usd, True, label, "", done.finish_reason, PREFIX_TOKENS, "",
                                     done.reasoning_tokens))
        self._observe("done", **asdict(self.calls[-1]), call_id=call_id)
        return True

    @property
    def unparsed_reply(self) -> str:
        """The text of the last reply that did not decode, or ""."""
        return self._unparsed

    def call_json(self, role: str, system: str, user: str, *, label: str = "",
                  max_tokens: int = 4096, shared: str = "", salvage: Any = None, about: str = "",
                  single: bool = True, reasoning: bool = False, effort: str = "",
             case_ceilings: tuple[int, int] | None = None) -> dict[str, Any] | None:
        """A reply that decodes, within a bounded number of further tries.

        None when a complete reply still does not decode. A reply that stays cut off or looping, or a budget that
        cannot cover a further try, raises TRUNCATED_JSON instead of repeating a call that must fail the same way.
        For cases drafted by the fast model, `salvage` turns the whole part of an unfinished reply into one when
        that is enough, and `single` says the call covers one unit, which may then be given room to think.
        `reasoning` has the fast model think from the first try."""
        ladder = role == "planner_cases" and self.model(role) != PRO
        prompt, ceiling, reworded, raised, temperature = user, max_tokens, False, False, 0.0
        while True:
            value = self.call(role, system, prompt, label=label, max_tokens=ceiling, temperature=temperature,
                              shared=shared, reasoning=reasoning, effort=effort, case_ceilings=case_ceilings)
            if value is not None:
                return value
            diagnostic = self.calls[-1].diagnostic
            if diagnostic and ladder:
                return self._climb(role, system, user, label=label, max_tokens=max_tokens, shared=shared,
                                   salvage=salvage, about=about, single=single, reasoning=reasoning,
                                   case_ceilings=case_ceilings)
            if diagnostic:
                used, looped = self.calls[-1].max_tokens, diagnostic == "DEGENERATE_LOOP"
                cut = f"TRUNCATED_JSON: the {label or role} reply {self._ending(self.calls[-1])}"
                if raised:
                    raise ProviderError(f"{cut}, even when asked to be compact; ask for fewer or smaller units")
                prompt = user + TRUNCATED_NOTE
                larger = max(PLANNER_PRO_RETRY_TOKENS, used + TRUNCATION_RETRY_STEP) \
                    if role in ("planner", "planner_cases") and self.model(role) == PRO else TRUNCATION_RETRY_TOKENS
                ceiling = self.governor.affordable_output(
                    role, self.model(role), estimate_tokens(system + shared + prompt) + 64, larger)
                if ceiling <= used and not looped:
                    raise ProviderError(f"{cut}, and the {self.governor.plane} budget left cannot cover a longer "
                                        "reply; ask for fewer or smaller units")
                raised = True
                self._retrying(label, f"the reply {self._ending(self.calls[-1])}; asking again for a compact one "
                                      f"with room for {ceiling}")
                if self.model(role) != PRO:
                    temperature = RECOVERY_TEMPERATURE
            elif reworded or raised:
                return None
            else:
                if role in ("planner", "planner_cases") and self.model(role) == PRO:
                    fixed = self._repair_syntax(label, self._unparsed)
                    if fixed is not None:
                        return fixed
                self._retrying(label, "the reply was not one complete JSON object; asking again")
                prompt, reworded = user + UNPARSED_NOTE, True

    @staticmethod
    def _ending(record: CallRecord) -> str:
        if record.diagnostic == "DEGENERATE_LOOP":
            return f"was stopped after about {record.completion_tokens} output tokens " \
                   f"({record.detail.partition('; ended')[0].partition(': ')[2]})"
        if record.diagnostic == "TRUNCATED_JSON":
            return f"was cut off at {record.max_tokens} output tokens"
        return "was not one complete JSON object"

    def _climb(self, role: str, system: str, user: str, *, label: str, max_tokens: int, shared: str,
               salvage: Any, about: str, single: bool, reasoning: bool = False,
             case_ceilings: tuple[int, int] | None = None) -> dict[str, Any]:
        """What follows a case reply that ran to its ceiling or looped: keep what arrived whole if that is enough,
        then try once with a little temperature, then, for one unit, once with thought. A call that already thought
        goes straight to the roomier try with thought: a try without it could not do the arithmetic."""
        name = f"{label or role}{f' for {about}' if about else ''}"
        tried = [f"the first try {self._ending(self.calls[-1])}"]

        def kept() -> dict[str, Any] | None:
            enough = salvage(self._unparsed) if salvage else None
            if enough is not None:
                self._retrying(label, f"{tried[-1]}; the {len(enough['cases'])} complete case(s) that arrived are "
                                      "enough, so nothing more is bought")
            return enough

        enough = kept()
        if enough is not None:
            return enough
        if not reasoning:
            self._retrying(label, f"{tried[-1]}; asking again at temperature {RECOVERY_TEMPERATURE}")
            value = self.call(role, system, user + RECOVERY_NOTE, label=label, shared=shared,
                              max_tokens=max(max_tokens, CASES_RETRY_TOKENS), temperature=RECOVERY_TEMPERATURE,
                              case_ceilings=case_ceilings)
            if value is not None:
                return value
            tried.append(f"the retry at temperature {RECOVERY_TEMPERATURE} {self._ending(self.calls[-1])}")
            enough = kept()
            if enough is not None:
                return enough
        if single:
            prompt = user + RECOVERY_NOTE
            room = self.governor.affordable_output(role, self.model(role), estimate_tokens(system + shared + prompt)
                                                   + 64, CASES_REASONING_TOKENS)
            if room < CASES_REASONING_FLOOR:
                tried.append(f"the {self.governor.plane} budget left cannot cover a try with reasoning")
            else:
                self._retrying(label, f"{tried[-1]}; asking once more for this unit alone, with reasoning")
                value = self.call(role, system, prompt, label=label, shared=shared, max_tokens=room, reasoning=True,
                                  case_ceilings=case_ceilings)
                if value is not None:
                    return value
                tried.append(f"the try with reasoning {self._ending(self.calls[-1])}")
                enough = kept()
                if enough is not None:
                    return enough
            partial = salvage.partial() if salvage else None
            if partial is not None:  # the audit names what is still missing, which beats losing the whole draft
                self._retrying(label, f"{tried[-1]}; keeping the {len(partial['cases'])} complete case(s) that arrived")
                return partial
        raise ProviderError(f"TRUNCATED_JSON: {name} gave no usable reply: {'; '.join(tried)}. Ask for fewer or "
                            "smaller units, or try again")

    def _retrying(self, label: str, reason: str) -> None:
        log.warning("%s retry: %s", label, reason)
        if self.on_retry:
            try:
                self.on_retry(label, reason)
            except Exception:  # a progress line that cannot be written must not lose a paid call
                log.exception("could not report a retry")

    def _repair_syntax(self, label: str, broken: str) -> dict[str, Any] | None:
        """The reply with only its JSON syntax mended by the fast model, or None when that cannot be trusted."""
        if "{" not in broken:
            return None
        self._retrying(label, "the reply was not valid JSON; mending its syntax with the fast model")
        room = min(REPAIR_MAX_TOKENS, max(4096, estimate_tokens(broken) * 3 // 2))
        try:
            value = self.call("planner_repair", REPAIR_SYSTEM, REPAIR_NOTE + broken, label=f"{label}:repair",
                              max_tokens=room)
        except (BudgetExhausted, ProviderError):
            return None
        # A key the broken text never held was made up, so the reply is not that text put right.
        if not value or not all(json.dumps(key) in broken for key in value):
            return None
        return value

    def _observe(self, phase: str, **record: Any) -> None:
        if self.observer:
            if self.about:
                record.setdefault("about", self.about)
            self.observer(phase, record)
