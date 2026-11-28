"""One LLM wrapper for every in-app agent (CLAUDE.md "In-app LLM agents").

- Provider and model come from .env: ``LLM_PROVIDER`` (anthropic | ollama | groq) and
  ``LLM_MODEL``.
- Every call asks for JSON matching a pydantic model. The reply is parsed and validated with
  pydantic, then with an optional agent-specific ``check`` (returns a list of problems). Any
  failure is sent back to the model as feedback and the call is retried, up to ``max_attempts``.
- Every attempt is logged (tokens, estimated cost, outcome) to the ``llm_usage`` table (Phase 6:
  GitHub runners keep no files, and the Groq daily budget guard sums it) and the Python log.
  Tests log to a JSONL file or nowhere instead. The API key is a SecretStr: it is passed to
  the SDK client and never printed.
- Agents return JSON only. They never touch the database; deterministic code validates the
  parsed output and writes it.

Tests inject a fake ``Provider`` (see tests/test_agents.py); nothing here needs a network to
import.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from oddsmaker.config import DATA_DIR, get_settings

log = logging.getLogger(__name__)

USAGE_LOG = DATA_DIR / "llm_usage.jsonl"
T = TypeVar("T", bound=BaseModel)

# USD per million tokens (input, output), Anthropic first-party list prices (cached 2026-11-03).
# Haiku 5.5's price is for prompts up to 100K tokens; our prompts are far smaller.
# Ollama runs locally and costs nothing. Unknown models are logged with cost None.
PRICES_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}


class LLMError(RuntimeError):
    """The model did not produce valid output within the allowed attempts.

    ``last_value`` is the last reply that passed pydantic validation but failed the agent's
    ``check`` (None if none did), so a caller may keep only its valid parts.
    """

    def __init__(self, msg: str, last_value: BaseModel | None = None):
        super().__init__(msg)
        self.last_value = last_value


@dataclass
class RawReply:
    text: str
    input_tokens: int
    output_tokens: int
    stop_reason: str | None = None


class Provider(Protocol):
    name: str

    def complete(self, model: str, system: str, messages: list[dict[str, str]],
                 schema: dict[str, Any], max_tokens: int) -> RawReply: ...


# --- JSON schema for structured outputs -------------------------------------------------------

_DROP_KEYS = {"title", "default", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
              "minLength", "maxLength", "pattern", "minItems", "maxItems", "format"}


def output_schema(model: type[BaseModel]) -> dict[str, Any]:
    """A structured-output-friendly JSON schema for ``model``.

    Numeric/string constraints are dropped from the schema sent to the provider (pydantic still
    enforces them on the reply); every object is closed (additionalProperties false) and lists
    all its properties as required.
    """
    def clean(node):
        if isinstance(node, dict):
            out = {k: clean(v) for k, v in node.items() if k not in _DROP_KEYS}
            if out.get("type") == "object" and "properties" in out:
                out["additionalProperties"] = False
                out["required"] = list(out["properties"])
            return out
        if isinstance(node, list):
            return [clean(v) for v in node]
        return node

    return clean(model.model_json_schema())


# --- providers -------------------------------------------------------------------------------

class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str | None, effort: str = "low"):
        import anthropic  # imported lazily so tests and ollama users never need a key

        self._anthropic = anthropic
        # api_key=None lets the SDK resolve credentials itself (env var or `ant auth` profile).
        self._client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
        self.effort = effort

    def complete(self, model, system, messages, schema, max_tokens) -> RawReply:
        resp = self._client.messages.create(
            model=model, max_tokens=max_tokens, system=system, messages=messages,
            output_config={"effort": self.effort,
                           "format": {"type": "json_schema", "schema": schema}},
        )
        text = "".join(b.text for b in resp.content if b.type == "text")
        return RawReply(text, resp.usage.input_tokens, resp.usage.output_tokens,
                        resp.stop_reason)


class OllamaProvider:
    name = "ollama"

    def __init__(self, host: str, timeout: int = 900, num_ctx: int = 16384):
        import requests

        self._session = requests.Session()
        self.host = host.rstrip("/")
        self.timeout = timeout
        # Ollama's default context is small and silently drops the start of longer prompts;
        # team-news prompts with a preview page need several thousand tokens.
        self.num_ctx = num_ctx

    def complete(self, model, system, messages, schema, max_tokens) -> RawReply:
        resp = self._session.post(f"{self.host}/api/chat", timeout=self.timeout, json={
            "model": model, "stream": False, "format": schema,
            "messages": [{"role": "system", "content": system}, *messages],
            "options": {"num_predict": min(max_tokens, 4096), "temperature": 0,
                        "num_ctx": self.num_ctx},
        })
        resp.raise_for_status()
        data = resp.json()
        return RawReply(data.get("message", {}).get("content", ""),
                        int(data.get("prompt_eval_count") or 0), int(data.get("eval_count") or 0),
                        data.get("done_reason"))


# --- the wrapper -----------------------------------------------------------------------------

class GroqProvider:
    """Groq's OpenAI-compatible chat completions API on the free plan (plain HTTP, no SDK).

    Checked against Groq's docs on 2026-11-28 (openai/gpt-oss-120b: production model, strict
    JSON-schema output; free-plan limits 30 requests/min, 8,000 tokens/min, 200,000 tokens/day):
    - response_format json_schema with strict=true (our schemas are closed, all fields required);
    - the docs advise gpt-oss models to get all instructions in the user message, so the system
      prompt is sent as the first part of the user message;
    - max_completion_tokens is set explicitly (the default, 1024, is too low with reasoning);
      include_reasoning=false (reasoning is still generated and counted, just not returned).
    Rate limits are enforced client-side: a 60-second sliding window of actual tokens and
    requests (waits before a call that would exceed ``tpm``/``rpm``), a daily budget per model
    (Groq gives each model its own quota) checked against the last 24 h of the usage log
    (``tokens_used(model)``: the llm_usage table in production; refuses beyond ``tpd``), and
    HTTP 429 handled with Groq's retry-after header. The key is sent only in the Authorization
    header and never logged.
    """

    name = "groq"
    URL = "https://api.groq.com/openai/v1/chat/completions"
    MAX_RETRY_WAIT = 120.0  # seconds; a longer retry-after fails the call instead of sleeping

    def __init__(self, api_key: str, tpm: int = 8000, rpm: int = 30, tpd: int = 200_000,
                 reasoning_effort: str = "low", max_completion_tokens: int = 4096,
                 tokens_used: Callable[[str], int] | None = None, sleep=None, clock=None,
                 session=None):
        import time

        import requests

        if not api_key:
            raise ValueError("GROQ_API_KEY is not set")
        self._session = session or requests.Session()
        self._key = api_key
        self.tpm, self.rpm, self.tpd = tpm, rpm, tpd
        self.reasoning_effort = reasoning_effort
        self.max_completion_tokens = max_completion_tokens
        # model -> tokens used in the last 24 h. Required: a guard that silently read 0 would
        # let a fresh runner overrun the daily quota.
        if tokens_used is None:
            raise ValueError("GroqProvider needs tokens_used (the usage-log reader)")
        self._tokens_used = tokens_used
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self._window: list[tuple[float, int]] = []  # (time, tokens) of recent calls
        self._expected_completion = 2000
        self.waited_seconds = 0.0

    def __repr__(self) -> str:  # never show the key
        return f"GroqProvider(tpm={self.tpm}, rpm={self.rpm}, tpd={self.tpd})"

    def tokens_today(self, model: str) -> int:
        """This model's Groq tokens in the last 24 h (all processes and runners)."""
        return int(self._tokens_used(model))

    def tokens_left(self, model: str) -> int:
        return self.tpd - self.tokens_today(model)

    def _wait_for_capacity(self, estimate: int) -> None:
        while True:
            now = self._clock()
            self._window = [(t, n) for t, n in self._window if now - t < 60]
            used = sum(n for _, n in self._window)
            if (len(self._window) < self.rpm and used + estimate <= self.tpm) or not self._window:
                return
            wait = 60 - (now - self._window[0][0]) + 0.5
            log.info("groq: waiting %.0fs for the per-minute limits (%d tokens used)", wait, used)
            self.waited_seconds += wait
            self._sleep(wait)

    def complete(self, model, system, messages, schema, max_tokens) -> RawReply:
        msgs = [dict(m) for m in messages]
        msgs[0] = {"role": "user", "content": f"{system}\n\n{msgs[0]['content']}"}
        prompt_chars = sum(len(m["content"]) for m in msgs)
        estimate = prompt_chars // 3 + self._expected_completion
        if self.tokens_today(model) + estimate > self.tpd:
            raise RuntimeError(f"Groq daily token budget ({self.tpd}) for {model} would be "
                               "exceeded")
        body = {"model": model, "messages": msgs, "temperature": 0,
                "max_completion_tokens": min(max_tokens, self.max_completion_tokens),
                "include_reasoning": False, "reasoning_effort": self.reasoning_effort,
                "response_format": {"type": "json_schema", "json_schema": {
                    "name": "output", "strict": True, "schema": schema}}}
        for _attempt in range(4):
            self._wait_for_capacity(estimate)
            resp = self._session.post(self.URL, json=body, timeout=120, headers={
                "Authorization": f"Bearer {self._key}", "Content-Type": "application/json"})
            if resp.status_code == 429:
                try:
                    wait = float(resp.headers.get("retry-after") or 30) + 1
                except ValueError:  # e.g. an HTTP date: don't guess, fail this call
                    wait = float("inf")
                if wait > self.MAX_RETRY_WAIT:  # a daily-quota 429: fail fast, never block
                    raise RuntimeError(f"groq: rate limited (retry-after "
                                       f"{resp.headers.get('retry-after')!r}); not waiting")
                log.warning("groq: HTTP 429, retrying in %.0fs", wait)
                self.waited_seconds += wait
                self._window.append((self._clock(), self.tpm))  # treat the minute as full
                self._sleep(wait)
                continue
            if not resp.ok:
                raise RuntimeError(f"groq HTTP {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            usage = data.get("usage") or {}
            p_tok = int(usage.get("prompt_tokens") or 0)
            c_tok = int(usage.get("completion_tokens") or 0)
            self._window.append((self._clock(), p_tok + c_tok))
            self._expected_completion = max(500, c_tok)
            choice = (data.get("choices") or [{}])[0]
            reason = choice.get("finish_reason")
            return RawReply((choice.get("message") or {}).get("content") or "", p_tok, c_tok,
                            "max_tokens" if reason == "length" else reason)
        raise RuntimeError("groq: still rate limited after 4 tries")


def estimate_cost(model: str, input_tokens: int, output_tokens: int,
                  provider: str = "anthropic") -> float | None:
    if provider in ("ollama", "groq"):  # local model / Groq free plan
        return 0.0
    price = PRICES_PER_MTOK.get(model)
    if price is None:
        return None
    return (input_tokens * price[0] + output_tokens * price[1]) / 1e6


_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)


def parse_json(text: str) -> Any:
    """Parse a JSON reply; tolerates a ```json fence (some local models add one)."""
    m = _FENCE.match(text)
    return json.loads(m.group(1) if m else text)


@dataclass
class CallResult:
    value: BaseModel
    attempts: int
    input_tokens: int
    output_tokens: int
    cost_usd: float | None


@dataclass
class LLM:
    provider: Provider
    model: str
    usage_log: Path | None = USAGE_LOG  # JSONL file log (tests / local); None = no file
    max_tokens: int = 16000
    calls: list[dict] = field(default_factory=list)  # one entry per attempt (this process)
    usage_engine: Any = None  # SQLAlchemy engine: log to the llm_usage table (production)
    fallback_model: str | None = None  # same provider, its own daily quota (Groq)

    def ensure_budget(self, estimate: int) -> bool:
        """Pick a model with at least ``estimate`` tokens left today; False = none has.

        Only providers with a daily quota (``tokens_left``) are checked. The primary model is
        preferred and the fallback used while the primary is low; the choice sticks for later
        calls in this process.
        """
        left = getattr(self.provider, "tokens_left", None)
        if left is None:
            return True
        for m in dict.fromkeys(x for x in (self.model, self.fallback_model) if x):
            if left(m) >= estimate:
                if m != self.model:
                    log.warning("llm: %s has under %d tokens left today; switching to %s",
                                self.model, estimate, m)
                    self.model = m
                return True
        return False

    def ask(self, agent: str, system: str, user: str, schema: type[T],
            check: Callable[[T], list[str]] | None = None, max_attempts: int = 3) -> CallResult:
        """Ask for JSON matching ``schema``; retry with feedback on any validation problem.

        Raises LLMError after ``max_attempts`` failed attempts (the caller decides whether to
        skip the item or keep a partial result).
        """
        json_schema = output_schema(schema)
        messages = [{"role": "user", "content": user}]
        tot_in = tot_out = 0
        problems: list[str] = []
        last_value = None
        for attempt in range(1, max_attempts + 1):
            try:
                reply = self.provider.complete(self.model, system, messages, json_schema,
                                               self.max_tokens)
            except Exception as exc:  # auth, network, rate limit after the SDK's own retries
                # Exception text from the SDK / requests carries no API key.
                raise LLMError(f"{agent}: provider error: {type(exc).__name__}: {exc}",
                               last_value) from exc
            tot_in += reply.input_tokens
            tot_out += reply.output_tokens
            problems = self._problems(reply, schema, check)
            self._log(agent, attempt, reply, problems)
            value = self._value(reply, schema)
            if value is not None:
                last_value = value
            if not problems:
                return CallResult(value, attempt, tot_in, tot_out,
                                  estimate_cost(self.model, tot_in, tot_out, self.provider.name))
            messages += [
                {"role": "assistant", "content": reply.text or "(empty reply)"},
                {"role": "user", "content": "Your reply was rejected:\n- " + "\n- ".join(problems)
                 + "\nReply again with the complete corrected JSON only."},
            ]
        raise LLMError(f"{agent}: no valid output after {max_attempts} attempts: {problems}",
                       last_value)

    @staticmethod
    def _value(reply: RawReply, schema: type[BaseModel]) -> BaseModel | None:
        try:
            return schema.model_validate(parse_json(reply.text))
        except (json.JSONDecodeError, ValidationError):
            return None

    @staticmethod
    def _problems(reply: RawReply, schema: type[BaseModel], check) -> list[str]:
        if reply.stop_reason == "refusal":
            return ["the request was declined (refusal)"]
        if reply.stop_reason == "max_tokens":
            return ["the reply was cut off (max_tokens); be more concise"]
        try:
            value = schema.model_validate(parse_json(reply.text))
        except json.JSONDecodeError as exc:
            return [f"not valid JSON: {exc}"]
        except ValidationError as exc:
            return [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()][:20]
        return list(check(value)) if check else []

    def _log(self, agent: str, attempt: int, reply: RawReply, problems: list[str]) -> None:
        cost = estimate_cost(self.model, reply.input_tokens, reply.output_tokens,
                             self.provider.name)
        entry = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "agent": agent,
                 "provider": self.provider.name, "model": self.model, "attempt": attempt,
                 "input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens,
                 "cost_usd": cost, "ok": not problems, "problems": problems[:5]}
        self.calls.append(entry)
        log.info("llm %s attempt %d: %d in / %d out tokens, cost %s, %s", agent, attempt,
                 reply.input_tokens, reply.output_tokens,
                 "n/a" if cost is None else f"${cost:.5f}",
                 "ok" if not problems else f"rejected ({len(problems)} problems)")
        if self.usage_engine is not None:
            from oddsmaker.db.state import record_llm_usage

            record_llm_usage(self.usage_engine, entry)
        if self.usage_log is not None:
            self.usage_log.parent.mkdir(parents=True, exist_ok=True)
            with self.usage_log.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")

    def total_cost(self) -> float:
        return sum(c["cost_usd"] or 0.0 for c in self.calls)


def get_llm(provider: Provider | None = None, engine=None) -> LLM:
    """The configured LLM, logging usage to the database's llm_usage table. Pass ``provider``
    to inject a fake in tests."""
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine
    from oddsmaker.db.state import llm_tokens_since

    s = get_settings()
    engine = engine or get_engine()
    create_all(engine)

    def groq_tokens_used(model: str) -> int:
        return llm_tokens_since(engine, "groq", model, datetime.now(UTC) - timedelta(hours=24))

    fallback = None
    if provider is None:
        if s.llm_provider == "anthropic":
            key = s.anthropic_api_key.get_secret_value() if s.anthropic_api_key else None
            provider = AnthropicProvider(key)
        elif s.llm_provider == "ollama":
            provider = OllamaProvider(s.ollama_host, num_ctx=s.ollama_num_ctx)
        elif s.llm_provider == "groq":
            provider = GroqProvider(
                s.groq_api_key.get_secret_value() if s.groq_api_key else "",
                tpm=s.groq_tpm, rpm=s.groq_rpm, tpd=s.groq_tpd,
                reasoning_effort=s.groq_reasoning_effort, tokens_used=groq_tokens_used)
            fallback = s.groq_fallback_model or None
        else:
            raise ValueError(f"LLM_PROVIDER must be 'anthropic', 'ollama' or 'groq', not "
                             f"{s.llm_provider!r}")
    return LLM(provider, s.llm_model, usage_log=None, usage_engine=engine,
               fallback_model=fallback)


# --- grounding check shared by agents --------------------------------------------------------

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def _norm_number(tok: str) -> str:
    tok = tok.replace(",", "")
    if "." in tok:
        tok = tok.rstrip("0").rstrip(".")
    return tok.lstrip("0") or "0"


def numbers_in(text: str) -> set[str]:
    """Normalised numbers in ``text`` ('+3.20%' -> '3.2', '1,250' -> '1250'); signs ignored."""
    return {_norm_number(t) for t in _NUMBER.findall(text)}


def ungrounded_numbers(output: str, source: str) -> list[str]:
    """Numbers in ``output`` that do not appear anywhere in ``source``."""
    return sorted(numbers_in(output) - numbers_in(source))
