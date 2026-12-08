"""
LLM client supporting:
  - "local": local Ollama server (default; nothing leaves the machine)
  - "groq":  optional online Groq inference (openai/gpt-oss-120b), reading its
             API key from .env.groq (gitignored) and redacting sensitive data
             via backend/privacy.py before any outbound request.

Failures raise (never return a placeholder string), so callers can retry or
degrade visibly.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import httpx

from . import privacy
from .config import ROOT


def _base() -> str:
    host = os.environ.get("OLLAMA_HOST", "").strip()
    if not host or host.startswith("0.0.0.0"):
        return "http://127.0.0.1:11434"  # 127.0.0.1, not localhost: avoids an IPv6 miss on Windows
    if not host.startswith(("http://", "https://")):
        host = f"http://{host}"
    if host.count(":") < 2:
        host = f"{host}:11434"
    return host.rstrip("/")


BASE = _base()
MODEL = os.environ.get("LOGPULSE_MODEL", "qwen3.5:9b")
TIMEOUT_S = float(os.environ.get("LOGPULSE_LLM_TIMEOUT", "240"))
# qwen3.5 is a thinking model; with thinking on, hidden reasoning eats the
# token budget. Off unless LOGPULSE_THINK=1.
THINK = os.environ.get("LOGPULSE_THINK", "0").lower() in ("1", "true", "yes")

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_ENV_FILE = ROOT / ".env.groq"
_provider: str = os.environ.get("LOGPULSE_PROVIDER", "local").strip().lower()
if _provider not in ("local", "groq"):
    _provider = "local"


def _read_groq_file() -> dict[str, str]:
    vals: dict[str, str] = {}
    if not GROQ_ENV_FILE.exists():
        return vals
    for raw in GROQ_ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"').strip("'")
        elif line.startswith("gsk_"):
            vals["GROQ_API_KEY"] = line
    return vals


def _groq_api_key() -> str | None:
    env_key = os.environ.get("GROQ_API_KEY", "").strip()
    if env_key:
        return env_key
    return _read_groq_file().get("GROQ_API_KEY") or None


def _groq_model() -> str:
    return (
        os.environ.get("LOGPULSE_GROQ_MODEL", "").strip()
        or _read_groq_file().get("LOGPULSE_GROQ_MODEL", "").strip()
        or "openai/gpt-oss-120b"
    )


def get_provider() -> str:
    return _provider


def is_online() -> bool:
    return _provider == "groq"


def set_provider(provider: str) -> str:
    global _provider
    p = (provider or "").strip().lower()
    if p not in ("local", "groq"):
        raise ValueError(f"Unsupported provider {provider!r}; expected 'local' or 'groq'.")
    if p == "groq" and not _groq_api_key():
        raise LLMError("Groq API key not found. Add GROQ_API_KEY to .env.groq to enable online mode.")
    _provider = p
    return _provider


def active_model() -> str:
    return _groq_model() if _provider == "groq" else MODEL


class LLMError(RuntimeError):
    pass


class LLMConnectionError(LLMError):
    pass


class LLMTimeoutError(LLMError):
    pass


@dataclass
class LLMResult:
    data: dict | list
    text: str
    model: str
    latency_ms: int
    tokens_in: int = 0
    tokens_out: int = 0
    provider: str = "local"
    redactions: dict[str, int] = field(default_factory=dict)
    raw: dict = field(default_factory=dict, repr=False)


ProgressFn = Callable[[dict], Awaitable[None]]

STREAM_CHARS = 16_000  # how much of the live output the dashboard can scroll back through


def _progress(parts: list[str], chunks: int, started: float, first_token_at: float | None, now: float) -> dict:
    text = "".join(parts)
    gen_s = now - first_token_at if first_token_at else 0
    return {
        "tokens_out": chunks,
        "tps": round(chunks / gen_s, 1) if gen_s > 0.5 else None,
        "waiting_s": round(now - started, 1) if first_token_at is None else None,
        "text": text[-STREAM_CHARS:],
        "trimmed": len(text) > STREAM_CHARS,
    }


async def _chat_ollama(
    system: str,
    user: str,
    schema: dict,
    max_tokens: int,
    temperature: float,
    timeout: float,
    on_progress: ProgressFn | None,
) -> LLMResult:
    payload = {
        "model": MODEL,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "format": schema,
        "stream": True,
        "think": THINK,
        "keep_alive": "30m",
        "options": {"temperature": temperature, "num_predict": max_tokens, "num_ctx": 8192},
    }
    started = time.monotonic()
    first_token_at = None
    parts: list[str] = []
    chunks = 0
    raw: dict = {}
    last_report = 0.0
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0)) as client:
            async with client.stream("POST", f"{BASE}/api/chat", json=payload) as r:
                if r.status_code == 404:
                    raise LLMError(f"Model '{MODEL}' not found. Run: ollama pull {MODEL}")
                if r.status_code != 200:
                    body = (await r.aread()).decode(errors="replace")
                    raise LLMError(f"Ollama HTTP {r.status_code}: {body[:300]}")
                async for line in r.aiter_lines():
                    if not line.strip():
                        continue
                    msg = json.loads(line)
                    if "error" in msg:
                        raise LLMError(f"Ollama error: {msg['error']}")
                    piece = (msg.get("message") or {}).get("content", "")
                    if piece:
                        if first_token_at is None:
                            first_token_at = time.monotonic()
                        parts.append(piece)
                        chunks += 1
                    if msg.get("done"):
                        raw = msg
                        break
                    now = time.monotonic()
                    if on_progress and now - last_report >= 0.6:
                        last_report = now
                        await on_progress(_progress(parts, chunks, started, first_token_at, now))
                if on_progress:
                    await on_progress(_progress(parts, chunks, started, first_token_at, time.monotonic()))
    except httpx.ConnectError as e:
        raise LLMConnectionError(f"Ollama not reachable at {BASE}") from e
    except httpx.TimeoutException as e:
        raise LLMTimeoutError(f"Ollama did not answer within {timeout:.0f}s") from e
    latency_ms = round((time.monotonic() - started) * 1000)
    text = "".join(parts)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise LLMError(f"Model returned invalid JSON ({e}); first 200 chars: {text[:200]!r}") from e
    return LLMResult(
        data=data,
        text=text,
        model=MODEL,
        latency_ms=latency_ms,
        tokens_in=raw.get("prompt_eval_count", 0),
        tokens_out=raw.get("eval_count", chunks),
        provider="local",
        raw=raw,
    )


async def _chat_groq(
    system: str,
    user: str,
    schema: dict,
    max_tokens: int,
    temperature: float,
    timeout: float,
    on_progress: ProgressFn | None,
    privacy_mode: str,
) -> LLMResult:
    key = _groq_api_key()
    if not key:
        raise LLMConnectionError("Groq API key missing. Add GROQ_API_KEY to .env.groq.")
    model = _groq_model()

    # Privacy minimization: redact sensitive identifiers/secrets before any outbound call.
    clean_sys, c1 = privacy.sanitize_text(system, mode=privacy_mode)
    clean_usr, c2 = privacy.sanitize_text(user, mode=privacy_mode)
    redactions = dict(c1)
    for k, v in c2.items():
        redactions[k] = redactions.get(k, 0) + v

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": clean_sys + f"\nReturn ONLY valid JSON matching this schema:\n{json.dumps(schema)}"},
            {"role": "user", "content": clean_usr},
        ],
        "response_format": {"type": "json_object"},
        "reasoning_effort": "low",
        "temperature": temperature,
        "max_completion_tokens": max(4096, max_tokens),
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    started = time.monotonic()
    first_token_at = None
    parts: list[str] = []
    chunks = 0
    usage: dict = {}
    last_report = 0.0

    for attempt in range(4):
        parts.clear()
        chunks = 0
        first_token_at = None
        usage = {}
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(min(timeout, 120.0), connect=15.0)) as client:
                async with client.stream("POST", GROQ_URL, headers=headers, json=payload) as r:
                    if r.status_code == 429 and attempt < 3:
                        body = (await r.aread()).decode(errors="replace")
                        wait_s = float(r.headers.get("retry-after") or 6.0)
                        m = re.search(r"try again in ([\d.]+)s", body)
                        if m:
                            wait_s = max(wait_s, float(m.group(1)) + 0.4)
                        await asyncio.sleep(min(wait_s, 30.0))
                        continue
                    if r.status_code == 401:
                        raise LLMError("Groq rejected the API key in .env.groq (HTTP 401).")
                    if r.status_code != 200:
                        body = (await r.aread()).decode(errors="replace")
                        raise LLMError(f"Groq HTTP {r.status_code}: {body[:300]}")
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw_ev = line[5:].strip()
                        if raw_ev == "[DONE]":
                            break
                        ev = json.loads(raw_ev)
                        if ev.get("usage"):
                            usage = ev["usage"]
                        choices = ev.get("choices") or []
                        if not choices:
                            continue
                        piece = (choices[0].get("delta") or {}).get("content") or ""
                        if piece:
                            if first_token_at is None:
                                first_token_at = time.monotonic()
                            parts.append(piece)
                            chunks += 1
                        now = time.monotonic()
                        if on_progress and now - last_report >= 0.35:
                            last_report = now
                            await on_progress(_progress(parts, chunks, started, first_token_at, now))
                    if on_progress:
                        await on_progress(_progress(parts, chunks, started, first_token_at, time.monotonic()))
                    break
        except httpx.ConnectError as e:
            raise LLMConnectionError("Could not reach Groq API (api.groq.com).") from e
        except httpx.TimeoutException as e:
            raise LLMTimeoutError(f"Groq API did not answer within {min(timeout, 120):.0f}s") from e

    latency_ms = round((time.monotonic() - started) * 1000)
    text = "".join(parts)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise LLMError(f"Groq returned invalid JSON ({e}); first 200 chars: {text[:200]!r}") from e

    return LLMResult(
        data=data,
        text=text,
        model=model,
        latency_ms=latency_ms,
        tokens_in=usage.get("prompt_tokens", 0),
        tokens_out=usage.get("completion_tokens", chunks),
        provider="groq",
        redactions=redactions,
        raw=usage,
    )


async def chat_json(
    system: str,
    user: str,
    schema: dict,
    max_tokens: int = 900,
    temperature: float = 0.2,
    timeout: float = TIMEOUT_S,
    on_progress: ProgressFn | None = None,
    privacy_mode: str = "general",
) -> LLMResult:
    """Route structured JSON generation to either local Ollama or privacy-sanitized Groq."""
    if _provider == "groq":
        return await _chat_groq(system, user, schema, max_tokens, temperature, timeout, on_progress, privacy_mode)
    return await _chat_ollama(system, user, schema, max_tokens, temperature, timeout, on_progress)


async def health() -> dict:
    groq_ok = bool(_groq_api_key())
    groq_model = _groq_model()
    local_info: dict
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            r = await client.get(f"{BASE}/api/tags")
            r.raise_for_status()
            models = [m["name"] for m in r.json().get("models", [])]
        local_info = {"reachable": True, "model": MODEL, "model_present": MODEL in models, "models": models}
    except Exception as e:  # noqa: BLE001 - health is a probe, report whatever happened
        local_info = {"reachable": False, "model": MODEL, "model_present": False, "models": [], "error": str(e)[:200]}

    if _provider == "groq":
        return {
            "reachable": groq_ok,
            "model": groq_model,
            "model_present": groq_ok,
            "models": local_info["models"],
            "provider": "groq",
            "local_model": MODEL,
            "local_reachable": local_info["reachable"],
            "groq_configured": groq_ok,
            "groq_model": groq_model,
            "privacy_guard": True,
            "error": None if groq_ok else "Missing GROQ_API_KEY in .env.groq",
        }
    return {
        **local_info,
        "provider": "local",
        "local_model": MODEL,
        "local_reachable": local_info["reachable"],
        "groq_configured": groq_ok,
        "groq_model": groq_model,
        "privacy_guard": False,
    }
