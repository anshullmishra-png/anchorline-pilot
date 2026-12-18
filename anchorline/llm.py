"""Gemini wrapper: JSON-schema output only, retries, per-call cost logging, daily spend cap.

The model never gets tools that change state. Its only output is a validated Pydantic object.
"""
from __future__ import annotations

import random
import time
from typing import TypeVar

from pydantic import BaseModel
from sqlalchemy import func, insert, select

from . import db
from .settings import settings
from .timeutil import et_day_start_utc_iso, iso, now_et, now_utc

T = TypeVar("T", bound=BaseModel)
_client = None
_thinking_disabled: set[str] = set()
_unavailable: set[str] = set()  # models that returned 404 (retired) in this process


class BudgetExceeded(Exception):
    pass


def client():
    global _client
    if _client is None:
        from google import genai

        key = settings().gemini_api_key
        if not key:
            raise RuntimeError("GEMINI_API_KEY is missing")
        _client = genai.Client(api_key=key)
    return _client


def price(model: str, tokens_in: int, tokens_out: int) -> float:
    prices = settings().gemini_prices
    p = prices.get(model)
    if p is None:
        p = next((v for k, v in prices.items() if model.startswith(k)), None)
    if p is None:
        from .settings import UNKNOWN_MODEL_PRICE
        p = UNKNOWN_MODEL_PRICE
    return tokens_in / 1e6 * p[0] + tokens_out / 1e6 * p[1]


def spend_on(day) -> float:
    start = et_day_start_utc_iso(day)
    from datetime import timedelta

    end = et_day_start_utc_iso(day + timedelta(days=1))
    r = db.one(select(func.coalesce(func.sum(db.llm_calls.c.cost_usd), 0.0).label("s"))
               .where(db.llm_calls.c.at >= start).where(db.llm_calls.c.at < end))
    return float(r["s"] or 0.0)


def spend_today() -> float:
    return spend_on(now_et().date())


def _log(model, purpose, version, tin, tout, cost, ref, ok, error, latency):
    db.run(insert(db.llm_calls).values(
        at=iso(now_utc()), model=model, purpose=purpose, prompt_version=version, tokens_in=tin,
        tokens_out=tout, cost_usd=cost, ref=(ref or "")[:200], ok=ok, error=(error or "")[:1000],
        latency_s=latency))


# ---------- independent second opinion: a different model family, Gemini only as last resort ----------

PROVIDERS = {
    "mistral": ("https://api.mistral.ai/v1/chat/completions", "mistral_api_key", "mistral_model"),
    "openai": ("https://api.openai.com/v1/chat/completions", "openai_api_key", "openai_model"),
}
PAID_PROVIDERS = {"openai"}   # Mistral's free tier is logged at $0; OpenAI is billed, so it is costed and capped


def _openai_compatible(provider: str, purpose: str, system: str, user: str, schema: type[T], ref: str | None,
                       prompt_version: str, timeout: float = 25.0) -> tuple[T | None, float]:
    """One call to an OpenAI-style chat endpoint. Returns (parsed or None, cost_usd); None means try the next one."""
    import json

    import httpx

    s = settings()
    url, key_attr, model_attr = PROVIDERS[provider]
    key, model = getattr(s, key_attr), getattr(s, model_attr)
    if not key:
        return None, 0.0
    paid = provider in PAID_PROVIDERS
    if paid and spend_today() >= s.daily_llm_budget_usd:
        raise BudgetExceeded(f"daily LLM budget ${s.daily_llm_budget_usd} reached")
    sys_prompt = (system + "\n\nReply with ONE JSON object only, matching this JSON schema:\n"
                  + json.dumps(schema.model_json_schema()))
    body = {"model": model, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}]}
    if not paid:
        body["temperature"] = 0.2  # newer OpenAI models accept only the default temperature
    label = f"{provider}/{model}"
    t0 = time.time()
    try:
        r = httpx.post(url, timeout=timeout, headers={"Authorization": f"Bearer {key}"}, json=body)
        if r.status_code != 200:
            _log(label, purpose, prompt_version, 0, 0, 0.0, ref, False, f"HTTP {r.status_code}: {r.text[:300]}",
                 time.time() - t0)
            return None, 0.0
        j = r.json()
        u = j.get("usage") or {}
        tin, tout = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
        cost = price(model, tin, tout) if paid else 0.0
        text = j["choices"][0]["message"]["content"] or ""
        try:
            parsed = schema.model_validate_json(text)
        except Exception as e:
            _log(label, purpose, prompt_version, tin, tout, cost, ref, False, f"parse: {e}"[:500], time.time() - t0)
            return None, cost
        _log(label, purpose, prompt_version, tin, tout, cost, ref, True, None, time.time() - t0)
        return parsed, cost
    except Exception as e:
        _log(label, purpose, prompt_version, 0, 0, 0.0, ref, False, str(e)[:500], time.time() - t0)
        return None, 0.0


def call_json_second_opinion(purpose: str, system: str, user: str, schema: type[T], *, ref: str | None = None,
                             prompt_version: str = "v1") -> tuple[T | None, float, str, bool]:
    """Ask a model from a DIFFERENT family than the one that proposed the trade.
    Returns (parsed or None, cost_usd, model label, independent?). Order: Mistral, OpenAI, then Gemini (not independent)."""
    s = settings()
    spent = 0.0
    for provider in ("mistral", "openai"):
        out, cost = _openai_compatible(provider, purpose, system, user, schema, ref, prompt_version)
        spent += cost
        if out is not None:
            return out, spent, f"{provider}/{getattr(s, PROVIDERS[provider][2])}", True
    out, cost = call_json(purpose, "strong", system, user, schema, ref=ref, prompt_version=prompt_version)
    return out, spent + cost, f"gemini/{s.gemini_strong_model}", False


def call_json(purpose: str, kind: str, system: str, user: str, schema: type[T], *, ref: str | None = None,
              prompt_version: str = "v1", max_attempts: int = 3) -> tuple[T | None, float]:
    """Returns (parsed_object_or_None, cost_usd). None means fail closed: the caller must not act."""
    from google.genai import types

    s = settings()
    if spend_today() >= s.daily_llm_budget_usd:
        raise BudgetExceeded(f"daily LLM budget ${s.daily_llm_budget_usd} reached")
    from .settings import FAST_FALLBACKS, STRONG_FALLBACKS

    chain = [s.gemini_fast_model] + FAST_FALLBACKS if kind == "fast" else [s.gemini_strong_model] + STRONG_FALLBACKS
    budget = s.fast_thinking_budget if kind == "fast" else s.strong_thinking_budget
    total_cost = 0.0
    attempt = 0
    while attempt < max_attempts:
        model = next((m for m in chain if m not in _unavailable), None)
        if model is None:
            return None, total_cost
        attempt += 1
        cfg = dict(system_instruction=system, response_mime_type="application/json",
                   response_schema=schema, temperature=0.2)
        # A budget of 0 means "no thinking": leave the setting out rather than send 0, which some
        # models (e.g. gemini-3.5-flash-lite) reject with 400 INVALID_ARGUMENT on every cold start.
        if budget and model not in _thinking_disabled:
            cfg["thinking_config"] = types.ThinkingConfig(thinking_budget=budget)
        t0 = time.time()
        try:
            resp = client().models.generate_content(model=model, contents=user,
                                                    config=types.GenerateContentConfig(**cfg))
        except Exception as e:  # transport / API error
            msg = str(e)
            _log(model, purpose, prompt_version, 0, 0, 0.0, ref, False, msg, time.time() - t0)
            if "NOT_FOUND" in msg or "no longer available" in msg:
                _unavailable.add(model)  # retired model: move to the next in the chain, free retry
                attempt -= 1
                continue
            thinking_sent = "thinking_config" in cfg
            if thinking_sent and ("thinking" in msg.lower() or "INVALID_ARGUMENT" in msg):
                _thinking_disabled.add(model)  # model doesn't accept a thinking budget: retry without
                attempt -= 1
                continue
            if attempt < max_attempts:
                time.sleep(2 ** (attempt - 1) + random.random())
            continue
        um = resp.usage_metadata
        tin = (um.prompt_token_count or 0) if um else 0
        tout = ((um.candidates_token_count or 0) + (um.thoughts_token_count or 0)) if um else 0
        cost = price(model, tin, tout)
        total_cost += cost
        try:
            parsed = resp.parsed if isinstance(resp.parsed, schema) else schema.model_validate_json(resp.text or "")
            _log(model, purpose, prompt_version, tin, tout, cost, ref, True, None, time.time() - t0)
            return parsed, total_cost
        except Exception as e:
            _log(model, purpose, prompt_version, tin, tout, cost, ref, False, f"parse: {e}", time.time() - t0)
    return None, total_cost
