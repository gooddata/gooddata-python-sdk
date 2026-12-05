# (C) 2026 GoodData Corporation
"""Keep credentials out of log records, reprs and exceptions."""

from __future__ import annotations

import logging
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


class RedactingFilter(logging.Filter):
    """Scrub credentials from a record's final message before any handler sees it."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Render the message once, redact it, and drop the arguments.

        Args:
            record: The record being logged.

        Returns:
            Always True: the record is kept, only its text changes.
        """
        message = record.getMessage()
        cleaned = redact(message)
        if cleaned != message or record.args:
            record.msg = cleaned
            record.args = None
        return True


_FILTER = RedactingFilter()


def get_logger(name: str) -> logging.Logger:
    """Return the module logger with the redacting filter attached.

    Logger filters are not inherited by child loggers, so every module gets its own.

    Args:
        name: The module's `__name__`.

    Returns:
        The logger for `name`.
    """
    logger = logging.getLogger(name)
    if _FILTER not in logger.filters:
        logger.addFilter(_FILTER)
    return logger
