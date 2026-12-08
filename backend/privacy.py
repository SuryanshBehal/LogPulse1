"""
Outbound privacy guard for online LLM providers (e.g. Groq).

When LogPulse runs in local Ollama mode, prompts stay on the machine.
When the user switches to an online provider, this module ensures:
  1. Only minimal summaries/templates leave the machine (raw log lines are
     withheld by callers such as Cartographer).
  2. Any residual PII, secrets, network addresses, internal hostnames,
     UUIDs, user paths, or customer/account identifiers are redacted
     before transmission, while preserving LogPulse evidence IDs
     (A-xxxx, I-xxx, T<n>, M<n>), timestamps, and numeric metrics.
"""
from __future__ import annotations

import re
from collections import Counter

# Ordered from most specific/sensitive to general.
_GENERAL_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("secret", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*", re.I), "Bearer <TOKEN>"),
    ("secret", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "<JWT>"),
    ("secret", re.compile(r"\b(?:gsk|sk|pk|rk|ghp|gho|glpat|xox[baprs])_[A-Za-z0-9\-_]{10,}\b"), "<API_KEY>"),
    ("secret", re.compile(r"\b(?:sk-[A-Za-z0-9\-_]{16,}|AKIA[0-9A-Z]{16})\b"), "<API_KEY>"),
    (
        "credential_kv",
        re.compile(
            r"(\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|"
            r"auth(?:orization)?|private[_-]?key|session[_-]?key|cookie)\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|\S+)",
            re.I,
        ),
        r"\1<REDACTED>",
    ),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "<EMAIL>"),
    ("url", re.compile(r"https?://[^\s\"'<>]+", re.I), "<URL>"),
    ("uuid", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<UUID>"),
    ("mac", re.compile(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.I), "<MAC>"),
    ("ipv4", re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"), "<IP>"),
    ("ipv6", re.compile(r"\b(?:[0-9a-f]{1,4}:){2,7}[0-9a-f]{1,4}\b", re.I), "<IP6>"),
    ("user_path", re.compile(r"(?:[A-Za-z]:\\Users\\[^\\\s\"']+|/(?:home|Users)/[^/\s\"']+)", re.I), "<USER_PATH>"),
    (
        "identity_kv",
        re.compile(
            r"(\b(?:user(?:name)?|account|customer|client|tenant|employee|owner)[_-]?(?:id|name)?\s*[:=]\s*)"
            r"(?:\"[^\"]*\"|'[^']*'|[A-Za-z0-9._@-]+)",
            re.I,
        ),
        r"\1<REDACTED>",
    ),
    (
        "hostname",
        re.compile(
            r"\b[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
            r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
            r"\.(?:internal|local|corp|lan|home|intranet|compute\.internal|amazonaws\.com|azurewebsites\.net|"
            r"com|net|org|io|dev|ai)\b",
            re.I,
        ),
        "<HOST>",
    ),
    ("hex_id", re.compile(r"\b[0-9a-f]{16,}\b", re.I), "<HEX>"),
]

# Shape-preserving placeholders for format/regex learning so structural patterns remain valid.
_FORMAT_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("secret", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*", re.I), "Bearer REDACTED_TOKEN"),
    ("secret", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "REDACTED_JWT"),
    ("secret", re.compile(r"\b(?:gsk|sk|pk|rk|ghp|gho|glpat|xox[baprs])_[A-Za-z0-9\-_]{10,}\b"), "REDACTED_KEY"),
    (
        "credential_kv",
        re.compile(
            r"(\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth|token)\s*[:=]\s*)\S+",
            re.I,
        ),
        r"\1REDACTED",
    ),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "user@example.com"),
    ("uuid", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I),
     "00000000-0000-0000-0000-000000000000"),
    ("ipv4", re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"), "0.0.0.0"),
    ("user_path", re.compile(r"(?:[A-Za-z]:\\Users\\[^\\\s\"']+|/(?:home|Users)/[^/\s\"']+)", re.I), "/home/user"),
    (
        "hostname",
        re.compile(
            r"\b[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"
            r"\.(?:internal|local|corp|lan|com|net|org|io|dev)\b",
            re.I,
        ),
        "host.example.internal",
    ),
]


def sanitize_text(text: str, mode: str = "general") -> tuple[str, dict[str, int]]:
    """Redact sensitive data from outbound text. Returns (sanitized_text, counts_by_category)."""
    if not text:
        return text, {}
    rules = _FORMAT_RULES if mode == "format_sample" else _GENERAL_RULES
    counts: Counter[str] = Counter()
    out = text
    for kind, rx, repl in rules:
        out, n = rx.subn(repl, out)
        if n:
            counts[kind] += n
    return out, dict(counts)
