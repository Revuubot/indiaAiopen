from __future__ import annotations

import hashlib
import logging
import re
from typing import Optional

_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]+", re.IGNORECASE)
_API_KEY_KV_RE = re.compile(
    r"((?:api[_-]?key|tms[_-]?api[_-]?key|x-goog-api-key|authorization|x-api-key|token|secret)[\"'=:\s]+)([A-Za-z0-9._\-+/=]{8,})",
    re.IGNORECASE,
)
_RAW_PROVIDER_KEY_RE = re.compile(r"\b(?:AIza[A-Za-z0-9_\-]{20,}|sk-[A-Za-z0-9_\-]{16,}|tms_[A-Za-z0-9_\-]{12,})\b")
# Indian 10-digit mobile numbers (plain, +91/91/0 prefixed, or spaced/hyphenated 5+5 / 3+3+4)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s\-]?|0)?([6-9]\d{4})[\s\-]?(\d{5})(?!\d)")


def normalize_phone(phone: Optional[str]) -> str:
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[-10:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def hash_phone(phone: Optional[str], salt: str = "dellivery-ndr-phone-v1") -> str:
    norm = normalize_phone(phone)
    if not norm:
        return ""
    return hashlib.sha256(f"{salt}:{norm}".encode("utf-8")).hexdigest()


def mask_phone(phone: Optional[str]) -> str:
    norm = normalize_phone(phone)
    if not norm:
        return "******"
    if len(norm) <= 4:
        return "*" * len(norm)
    return ("*" * (len(norm) - 4)) + norm[-4:]


def mask_name(name: Optional[str]) -> str:
    if not name or not name.strip():
        return "Customer"
    parts = name.strip().split()
    masked = []
    for p in parts:
        if len(p) <= 1:
            masked.append("*")
        else:
            masked.append(p[0] + "*" * min(len(p) - 1, 4))
    return " ".join(masked)


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def redact_text(text: str) -> str:
    text = _BEARER_RE.sub(r"\1<REDACTED>", text)
    text = _API_KEY_KV_RE.sub(r"\1<REDACTED>", text)
    text = _RAW_PROVIDER_KEY_RE.sub("<REDACTED_KEY>", text)
    text = _PHONE_RE.sub(lambda m: "******" + m.group(2)[-4:], text)
    return text


class SensitiveDataFilter(logging.Filter):
    """Strips API keys, Bearer tokens, and phone numbers from all log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact_text(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_text(a) if isinstance(a, str) else a for a in record.args
                )
        return True


def configure_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    if not root.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            "%(asctime)s %(levelname)s [%(name)s] %(message)s"
        )
        handler.setFormatter(formatter)
        root.addHandler(handler)
    filt = SensitiveDataFilter()
    for h in root.handlers:
        h.addFilter(filt)
    # Prevent noisy httpx/httpcore logs from leaking auth headers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
