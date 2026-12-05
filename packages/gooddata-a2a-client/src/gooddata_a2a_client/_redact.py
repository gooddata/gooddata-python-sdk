# (C) 2026 GoodData Corporation
"""Scrub credentials from text before it reaches a log record, a repr or an exception."""

from __future__ import annotations

import re

_REDACTED = "[REDACTED]"

_PATTERNS: tuple[re.Pattern[str], ...] = (
    # PEM blocks: private keys must never leave the process.
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
    # Bearer and Basic credentials in headers or messages.
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+"),
    # Compact JWS/JWT: three base64url segments, the first two starting with '{"' encoded.
    re.compile(r"\beyJ[A-Za-z0-9_-]*\.eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]*"),
)


def redact(text: str) -> str:
    """Replace private keys, bearer credentials and JWTs in `text` with a placeholder.

    Args:
        text: Any text that may carry a credential, such as an HTTP error body.

    Returns:
        The text with every credential replaced by `[REDACTED]`.
    """
    for pattern in _PATTERNS:
        text = pattern.sub(_redact_match, text)
    return text


def _redact_match(match: re.Match[str]) -> str:
    scheme = match.group(1) if match.re.groups else None
    return f"{scheme} {_REDACTED}" if scheme else _REDACTED
