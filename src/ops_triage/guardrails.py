"""Deterministic PII and secret masking applied before any LLM call.

Raw values are never written to the trace: only counts and tag names are kept.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

EMAIL_TAG = "[REDACTED_EMAIL]"
TOKEN_TAG = "[REDACTED_TOKEN]"
IP_TAG = "[REDACTED_IP]"

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+")
_HF_TOKEN = re.compile(r"\bhf_[A-Za-z0-9]{8,}\b")
_SK_TOKEN = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")
_URL_PASSWORD = re.compile(r"(://[^/\s:@]+:)([^@\s/]+)(@)")
_PASSWORD_FIELD = re.compile(r"(?i)\b(password|passwd|pwd)\s*[=:]\s*([^\s,;]+)")
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_CLIENT_IP = re.compile(r"(?i)\b(?:client_ip|client|src_ip|remote_addr)\s*[=:]\s*((?:\d{1,3}\.){3}\d{1,3})\b")


def _private_or_loopback(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local)


def redact_text(text: str) -> tuple[str, dict[str, int]]:
    """Return the masked text and how many values of each kind were replaced."""
    counts = {"email": 0, "token": 0, "ip": 0}

    def swap(pattern: re.Pattern[str], tag: str, kind: str, source: str) -> str:
        def repl(match: re.Match[str]) -> str:
            counts[kind] += 1
            return tag

        return pattern.sub(repl, source)

    masked = text
    masked = _EMAIL.sub(lambda m: counts.__setitem__("email", counts["email"] + 1) or EMAIL_TAG, masked)
    masked = swap(_BEARER, TOKEN_TAG, "token", masked)
    masked = swap(_HF_TOKEN, TOKEN_TAG, "token", masked)
    masked = swap(_SK_TOKEN, TOKEN_TAG, "token", masked)

    def url_password(match: re.Match[str]) -> str:
        counts["token"] += 1
        return f"{match.group(1)}{TOKEN_TAG}{match.group(3)}"

    masked = _URL_PASSWORD.sub(url_password, masked)

    def password_field(match: re.Match[str]) -> str:
        counts["token"] += 1
        return f"{match.group(1)}={TOKEN_TAG}"

    masked = _PASSWORD_FIELD.sub(password_field, masked)

    def client_ip(match: re.Match[str]) -> str:
        counts["ip"] += 1
        return match.group(0).replace(match.group(1), IP_TAG)

    masked = _CLIENT_IP.sub(client_ip, masked)

    def ipv4(match: re.Match[str]) -> str:
        value = match.group(0)
        if _private_or_loopback(value):
            counts["ip"] += 1
            return IP_TAG
        return value

    masked = _IPV4.sub(ipv4, masked)
    return masked, counts


def redact_value(value: Any) -> tuple[Any, dict[str, int]]:
    """Mask strings inside nested dicts and lists."""
    totals = {"email": 0, "token": 0, "ip": 0}

    def merge(part: dict[str, int]) -> None:
        for key, count in part.items():
            totals[key] += count

    if isinstance(value, str):
        masked, counts = redact_text(value)
        return masked, counts
    if isinstance(value, list):
        out = []
        for item in value:
            masked, counts = redact_value(item)
            merge(counts)
            out.append(masked)
        return out, totals
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            masked, counts = redact_value(item)
            merge(counts)
            out[key] = masked
        return out, totals
    return value, totals


def redaction_total(counts: dict[str, int]) -> int:
    return sum(counts.values())


def contains_sensitive(text: str) -> bool:
    """True when raw email, token, password or private/client IP is still visible."""
    masked, counts = redact_text(text)
    return redaction_total(counts) > 0 and masked != text
