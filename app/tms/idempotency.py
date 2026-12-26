from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(body: dict[str, Any]) -> str:
    """Deterministic canonical JSON representation for idempotency hashing."""
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def make_idempotency_key(
    awb: str,
    ndr_id: str,
    action: str,
    body: dict[str, Any],
) -> str:
    """Compute sha256(awb, ndr_id, action, canonical_body) per PROMPT.md."""
    payload = f"{awb}|{ndr_id}|{action}|{canonical_json(body)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
