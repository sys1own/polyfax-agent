"""DeepSeek chat provider with pre-reservation and reconciliation around every call."""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Protocol

import httpx

from polyfax_agent.control import credentials
from polyfax_agent.control.json_recovery import JsonRecoveryError, decode_json_4tier
from polyfax_agent.governance.budget import BudgetGovernor, Pricing
from polyfax_agent.schemas.errors import CallCancelled, PreflightError, ProviderError

FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"
ROLE_MODEL = {
    "planner": FLASH, "role1_architect": PRO, "role2_translator": FLASH, "role3_compiler": FLASH,
    "role4_dual_critic": FLASH,
}
# A reply cut off at its output ceiling is asked for once more, with this much room if the budget covers it.
TRUNCATION_RETRY_TOKENS = 8192
UNPARSED_NOTE = "\nThe previous reply was not one complete JSON object. Be more concise."
TRUNCATED_NOTE = ("\nThe previous reply was cut off at the output token limit. Reply again with one complete JSON "
                  "object and be compact: keep text short and case inputs small, and give only the distinct cases "
                  "required.")
# Every request is streamed, so the idle limit is between chunks, not for the whole reply. DeepSeek's keep-alive
# comments reset it while a request is queued, hence the separate limit on one whole attempt.
CONNECT_TIMEOUT_SECONDS = 15.0
IDLE_READ_TIMEOUT_SECONDS = 120.0
ATTEMPT_DEADLINE_SECONDS = 600.0
ATTEMPTS = 3
log = logging.getLogger(__name__)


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

    def complete(self, payload: dict[str, Any], cancel_event: threading.Event | None = None) -> Completion:
        """A streamed call, so a cancel closes the connection mid-generation and silence is noticed. Timeouts,
        disconnects, unreadable replies, 429 and 5xx are tried `ATTEMPTS` times; then it is a ProviderError."""
        cancel = cancel_event or threading.Event()
        streamed = {**payload, "stream": True, "stream_options": {"include_usage": True}}
        problem = "no attempt"
        for attempt in range(ATTEMPTS):
            if attempt:
                log.warning("DeepSeek attempt %d of %d failed (%s); retrying", attempt, ATTEMPTS, problem)
                cancel.wait(2.0 * attempt)
            _raise_if_cancelled(cancel)
            deadline = time.monotonic() + self.deadline
            try:
                with self._client.stream("POST", "/chat/completions", json=streamed) as response:
                    if response.status_code == 200:
                        done = _streamed_completion(response, cancel, deadline)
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


def _streamed_completion(response: httpx.Response, cancel_event: threading.Event,
                         deadline: float) -> Completion | None:
    """Assemble server-sent chunks. None when the stream ended, or ran past `deadline`, before the reply and its
    usage arrived."""
    parts: list[str] = []
    usage, finish = None, ""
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
            parts.append((choice.get("delta") or {}).get("content") or "")
            finish = choice.get("finish_reason") or finish
    if usage is None or not finish:
        return None
    prompt, cached, completion = parse_usage(usage)
    return Completion("".join(parts), prompt, cached, completion, finish)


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
    diagnostic: str = ""  # TRUNCATED_JSON: cut off at max_tokens, so it did not decode


class Provider:
    """Budgeted JSON calls. The transport is the only part that touches the network."""

    def __init__(self, governor: BudgetGovernor, transport: Transport | None = None):
        self.governor = governor
        self.transport = transport or DeepSeekTransport(Pricing.load().base_url if governor.pricing is None
                                                        else governor.pricing.base_url)
        self.calls: list[CallRecord] = []
        self.observer: Callable[[str, dict[str, Any]], None] | None = None
        self.cancel_event: threading.Event | None = None

    def _complete(self, payload: dict[str, Any]) -> Completion:
        """The transport call, abandoned within a few milliseconds of `cancel_event` whatever it is blocked on."""
        cancel = self.cancel_event
        if cancel is None:
            return self.transport.complete(payload)
        outcome: list[tuple[bool, Any]] = []
        finished = threading.Event()

        def work() -> None:
            try:
                if getattr(self.transport, "supports_cancel", False):
                    outcome.append((True, self.transport.complete(payload, cancel)))
                else:
                    outcome.append((True, self.transport.complete(payload)))
            except BaseException as exc:  # handed to the calling thread
                outcome.append((False, exc))
            finally:
                finished.set()

        threading.Thread(target=work, name="polyfax-model-call", daemon=True).start()
        while not finished.wait(0.05):
            _raise_if_cancelled(cancel)
        ok, value = outcome[0]
        if not ok:
            raise value
        return value

    def call(self, role: str, system: str, user: str, *, label: str = "", max_tokens: int = 4096,
             prefix_digest: str = "") -> dict[str, Any] | None:
        """One JSON call. Returns None when the reply does not decode (costed, no credit)."""
        model = ROLE_MODEL[role]
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
        }
        if model == PRO:
            max_tokens = max(max_tokens, 6144)
            payload["reasoning_effort"] = "low"
        else:
            payload["thinking"] = {"type": "disabled"}
            payload["temperature"] = 0.0
        payload["max_tokens"] = max_tokens
        _raise_if_cancelled(self.cancel_event)
        hold = self.governor.reserve(role, model, estimate_tokens(system + user) + 64, max_tokens)
        self._observe("start", role=role, model=model, label=label)
        try:
            done = self._complete(payload)
        except BaseException:
            self.governor.release(hold)
            raise
        usd = self.governor.settle(hold, done.prompt_tokens, done.cached_tokens, done.completion_tokens)
        try:
            value = decode_json_4tier(done.text)[0]
        except JsonRecoveryError:
            value = None
        cut_off = value is None and done.finish_reason == "length"
        self.calls.append(CallRecord(role, model, done.prompt_tokens, done.cached_tokens, done.completion_tokens,
                                     usd, value is not None, label, prefix_digest, done.finish_reason, max_tokens,
                                     "TRUNCATED_JSON" if cut_off else ""))
        self._observe("done", **asdict(self.calls[-1]))
        return value

    def call_json(self, role: str, system: str, user: str, *, label: str = "",
                  max_tokens: int = 4096) -> dict[str, Any] | None:
        """A reply that decodes, within at most one plain retry and at most one retry at a larger ceiling.

        None when the reply still does not decode. A reply that stays cut off, or a budget that cannot cover a
        larger one, raises TRUNCATED_JSON instead of repeating a call that must fail the same way."""
        prompt, ceiling, reworded, raised = user, max_tokens, False, False
        while True:
            value = self.call(role, system, prompt, label=label, max_tokens=ceiling)
            if value is not None:
                return value
            if self.calls[-1].diagnostic == "TRUNCATED_JSON":
                cut = f"TRUNCATED_JSON: the {label or role} reply was cut off at {ceiling} output tokens"
                if raised:
                    raise ProviderError(f"{cut}, even when asked to be compact; ask for fewer or smaller units")
                prompt = user + TRUNCATED_NOTE
                ceiling = self.governor.affordable_output(
                    role, ROLE_MODEL[role], estimate_tokens(system + prompt) + 64, TRUNCATION_RETRY_TOKENS)
                if ceiling <= max_tokens:
                    raise ProviderError(f"{cut}, and the {self.governor.plane} budget left cannot cover a longer "
                                        "reply; ask for fewer or smaller units")
                raised = True
            elif reworded or raised:
                return None
            else:
                prompt, reworded = user + UNPARSED_NOTE, True

    def _observe(self, phase: str, **record: Any) -> None:
        if self.observer:
            self.observer(phase, record)
