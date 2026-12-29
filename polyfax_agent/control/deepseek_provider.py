"""DeepSeek chat provider with pre-reservation and reconciliation around every call."""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Protocol

import httpx

from polyfax_agent.control.json_recovery import JsonRecoveryError, decode_json_4tier
from polyfax_agent.governance.budget import BudgetGovernor, Pricing
from polyfax_agent.schemas.errors import PreflightError, ProviderError

FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"
ROLE_MODEL = {
    "planner": FLASH, "role1_architect": PRO, "role2_translator": FLASH, "role3_compiler": FLASH,
    "role4_dual_critic": FLASH,
}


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
    def __init__(self, base_url: str, api_key: str | None = None, timeout: float = 240.0):
        key = api_key or os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("DEEPSEEK_API")
        if not key:
            raise PreflightError("set DEEPSEEK_API_KEY (or DEEPSEEK_API) to call the model")
        self._client = httpx.Client(base_url=base_url, timeout=timeout,
                                    headers={"Authorization": f"Bearer {key}"})

    def complete(self, payload: dict[str, Any]) -> Completion:
        problem = "no attempt"
        for attempt in range(3):
            if attempt:
                time.sleep(2.0 * attempt)
            try:
                response = self._client.post("/chat/completions", json=payload)
            except httpx.HTTPError as exc:
                problem = type(exc).__name__
                continue
            if response.status_code == 429 or response.status_code >= 500:
                problem = f"HTTP {response.status_code}"
                continue
            if response.status_code != 200:
                raise ProviderError(f"DeepSeek HTTP {response.status_code}: {response.text[:300]}")
            body = response.json()
            choice = body["choices"][0]
            prompt, cached, completion = parse_usage(body)
            return Completion(choice["message"].get("content") or "", prompt, cached, completion,
                              choice.get("finish_reason") or "stop")
        raise ProviderError(f"DeepSeek unreachable after retries: {problem}")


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


class Provider:
    """Budgeted JSON calls. The transport is the only part that touches the network."""

    def __init__(self, governor: BudgetGovernor, transport: Transport | None = None):
        self.governor = governor
        self.transport = transport or DeepSeekTransport(Pricing.load().base_url if governor.pricing is None
                                                        else governor.pricing.base_url)
        self.calls: list[CallRecord] = []
        self.observer: Callable[[str, dict[str, Any]], None] | None = None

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
        hold = self.governor.reserve(role, model, estimate_tokens(system + user) + 64, max_tokens)
        self._observe("start", role=role, model=model, label=label)
        try:
            done = self.transport.complete(payload)
        except BaseException:
            self.governor.release(hold)
            raise
        usd = self.governor.settle(hold, done.prompt_tokens, done.cached_tokens, done.completion_tokens)
        try:
            value = decode_json_4tier(done.text)[0]
        except JsonRecoveryError:
            value = None
        self.calls.append(CallRecord(role, model, done.prompt_tokens, done.cached_tokens, done.completion_tokens,
                                     usd, value is not None, label, prefix_digest))
        self._observe("done", **asdict(self.calls[-1]))
        return value

    def _observe(self, phase: str, **record: Any) -> None:
        if self.observer:
            self.observer(phase, record)
