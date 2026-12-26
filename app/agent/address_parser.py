from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

# Landmark markers (both prefix and postposition; put longest tokens first e.g. opposite before opp)
_PREFIX_LANDMARK_RE = re.compile(
    r"(?:^|,\s*|\s+)(?:landmark|near|opposite|opp\.?\b|beside|behind|next\s+to)\s*(?:is\s+|hai\s+)?[:\-]?\s*([^,\n।]+)",
    re.IGNORECASE,
)
# Postposition landmark markers (Hinglish, Hindi Devanagari, Tamil): "<landmark> ke paas / के पास / அருகில்"
# Note: use lookahead (?=\s|[,.;।]|$) instead of \b because Tamil pulli (்) & Devanagari matras are combining marks!
_POST_LANDMARK_RE = re.compile(
    r"(?:^|,\s*)([^,\n।]+?)\s+(?:ke\s+paas|ke\s+pas|k\s+paas|ke\s+samne|के\s*पास|के\s*सामने|के\s*बगल\s*में|அருகில்|பக்கத்தில்|எதிரில்)(?=\s|[,.;।]|$)",
    re.IGNORECASE,
)

_PHONE_STRIP_RE = re.compile(r"(?<!\d)(?:\+?91[\s\-]?|0)?[6-9]\d{4}[\s\-]?\d{5}(?!\d)")

# Explicit pincode mentions (captures 4-8 digits so we can detect bad 5-digit pincodes too!)
_EXPLICIT_PINCODE_RE = re.compile(
    r"(?:,\s*|\s+)?(?:pin\s*code|pincode|pin|पिन\s*कोड|पिनकोड|பின்கோடு|பின்\s*கோடு)\s*[:\-]?\s*(\d{4,8})\b",
    re.IGNORECASE,
)
# Standalone pincode-like digit sequence (5-7 digits, not preceded/followed by digit)
_STANDALONE_PINCODE_RE = re.compile(r"(?<!\d)(\d{5,7})(?!\d)")

# Address marker detector (used BEFORE the LLM so NO address message ever reaches the LLM!)
_ADDRESS_MARKER_RE = re.compile(
    r"(?:"
    r"\b(?:near|ke\s+paas|ke\s+pas|k\s+paas|landmark|opp\.?|opposite|beside|behind|next\s+to|"
    r"pincode|pin\s*code|pin\s+\d|address|flat|house\s*(?:no|number)?|plot|door\s*no|h\.?\s*no|d\.?\s*no|"
    r"apartment|apt|apartments|sector|lane|cross|nagar|colony|extension|residency|towers|vihar|enclave|"
    r"floor|building|block|street|road|gali|mohalla|ghar\s+ka\s+number|pata)\b"
    r"|के\s*पास|के\s*सामने|पिन\s*कोड|पिनकोड|पता|मकान|फ्लैट"
    r"|அருகில்|பக்கத்தில்|பின்கோடு|முகவரி|வீட்டு"
    r")",
    re.IGNORECASE,
)

# Lead-in conversational clauses to strip before extracting line1
_LEADIN_PATTERNS = [
    re.compile(r"^(?:actually|wait|sorry|no)[,\s]+(?:please\s+)?(?:change\s+)?(?:the\s+|my\s+)?(?:address|house(?:\s+no\.?)?)\s*(?:is|to)\s*[:\-]?\s*", re.IGNORECASE),
    re.compile(r"^(?:the\s+)?address\s+is\s+(?:wrong|incorrect|incomplete)\.?\s*(?:it\s+is|new\s+address(?:\s+is)?|full\s+address)?\s*[:\-]?\s*", re.IGNORECASE),
    re.compile(r"^(?:my\s+)?(?:correct|new|updated|full)\s+address(?:\s+is)?\s*[:\-]?\s*", re.IGNORECASE),
    re.compile(r"^house\s*(?:no\.?|number)\s+(?:is\s+|was\s+)?missing\.?\s*(?:full\s+address|address|it\s+is)?\s*[:\-]?\s*", re.IGNORECASE),
    re.compile(r"^(?:please\s+)?deliver\s+(?:to|at)\s*[:\-]?\s*", re.IGNORECASE),
    re.compile(r"^address\s+galat\s+hai\.?\s*(?:naya\s+address|sahi\s+address)?\s*[:\-]?\s*", re.IGNORECASE),
    re.compile(r"^ghar\s+ka\s+(?:number|no\.?)\s+missing\s+(?:tha|hai)\.?\s*", re.IGNORECASE),
    re.compile(r"^(?:mera\s+)?(?:naya|sahi)\s+(?:address|pata)\s*(?:hai)?\s*[:\-]?\s*", re.IGNORECASE),
    re.compile(r"^पता\s+गलत\s+है[।.]?\s*", re.IGNORECASE),
    re.compile(r"^(?:मेरा\s+)?(?:नया|सही)\s+पता\s*[:\-]?\s*", re.IGNORECASE),
    re.compile(r"^முகவரி\s+தவறு\.?\s*", re.IGNORECASE),
    re.compile(r"^(?:என்\s+)?(?:புதிய|சரியான)\s+முகவரி\s*[:\-]?\s*", re.IGNORECASE),
]

# Simple pincode-only correction prefixes (e.g. "Sorry, it is 400021", "माफ़ कीजिए, 226010 है")
_PINCODE_ONLY_NOISE_RE = re.compile(
    r"^(?:sorry|actually|oops|no|it\s+is|it's|correct\s+(?:pin|pincode)\s+is|pin(?:code)?\s+is|pin(?:code)?|"
    r"maaf\s+kijiye|sahi\s+pin(?:code)?|hai|he|"
    r"माफ़\s*कीजिए|माफ\s*कीजिए|सही\s*पिनकोड|पिनकोड|है|"
    r"மன்னிக்கவும்|சரியான\s*பின்கோடு|பின்கோடு|[\s,.:।\-])+$",
    re.IGNORECASE,
)

_HOUSE_OR_STREET_SIGNAL_RE = re.compile(
    r"(?:\d+|flat|house|plot|door|block|floor|lane|sector|road|street|nagar|colony|apartments?|apt|cross|marg|vihar|towers?|residency|villa|bldg|building|phase|stage)",
    re.IGNORECASE,
)

# Trailing noise words after stripping pincode
_TRAILING_NOISE_RE = re.compile(r"(?:[\s,.:।\-]+|(?:hai|he|है|आहे|ஆகும்))+$", re.IGNORECASE)


@dataclass
class ParsedAddress:
    line1: Optional[str] = None
    landmark: Optional[str] = None
    pincode: Optional[str] = None
    invalid_pincode: Optional[str] = None  # Present when user gave a malformed pincode (e.g. 5 digits)
    is_pincode_only_reply: bool = False
    is_landmark_only_reply: bool = False
    is_line1_only_reply: bool = False


def contains_address_or_pincode(
    text: str,
    *,
    in_address_collection: bool = False,
    awaiting_field: Optional[str] = None,
) -> bool:
    """Return True if message contains address markers or pincode (MUST NOT be sent to LLM)."""
    if not text or not text.strip():
        return False
    # Strip phone numbers before checking for 5-6 digit pincode sequences (e.g. "+91 98765-43210")
    without_phones = _PHONE_STRIP_RE.sub(" ", text)
    if _ADDRESS_MARKER_RE.search(without_phones):
        return True
    if _EXPLICIT_PINCODE_RE.search(without_phones):
        return True
    if _STANDALONE_PINCODE_RE.search(without_phones):
        return True
    if in_address_collection and awaiting_field == "pincode":
        # Only capture pincode replies when digits are present; let intent switches (e.g. "Send UPI link") reach LLM
        return bool(re.search(r"\d", without_phones))
    if in_address_collection and awaiting_field in ("line1", "landmark"):
        low = without_phones.strip().lower()
        non_addr = {
            "yes", "no", "cancel", "rto", "return", "prepaid", "upi", "change", "discount", "refund",
            "haan", "nahi", "han", "sahi", "हाँ", "नहीं", "ஆம்", "இல்லை",
        }
        words = set(re.findall(r"[a-zA-Z\u0900-\u097F\u0B80-\u0BFF]+", low))
        if words and not (words & non_addr):
            return True
    return False


def is_valid_indian_pincode_format(pincode: Optional[str]) -> bool:
    return bool(pincode and re.fullmatch(r"[1-9]\d{5}", pincode))


def _clean_segment(s: str) -> str:
    s = s.strip(" ,.:;-।")
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip()


def parse_address_in_code(
    text: str,
    *,
    existing: Optional[dict[str, Any]] = None,
    awaiting_field: Optional[str] = None,
) -> ParsedAddress:
    """Parse line1, landmark, and pincode 100% deterministically in Python code.

    Never invokes an LLM. Supports full addresses, partial updates, and field-by-field replies.
    """
    working = _PHONE_STRIP_RE.sub(" ", text).strip()
    pincode: Optional[str] = None
    invalid_pincode: Optional[str] = None

    # 1. Extract pincode (explicit keyword first, else standalone 5-7 digit number)
    m_pin = _EXPLICIT_PINCODE_RE.search(working)
    if m_pin:
        raw_digits = m_pin.group(1)
        if is_valid_indian_pincode_format(raw_digits):
            pincode = raw_digits
        else:
            invalid_pincode = raw_digits
        working = (working[: m_pin.start()] + " " + working[m_pin.end() :]).strip()
    else:
        # Take the LAST 5-7 digit standalone number (usually pincode at end of address)
        matches = list(_STANDALONE_PINCODE_RE.finditer(working))
        if matches:
            m_last = matches[-1]
            raw_digits = m_last.group(1)
            if is_valid_indian_pincode_format(raw_digits):
                pincode = raw_digits
            else:
                invalid_pincode = raw_digits
            working = (working[: m_last.start()] + " " + working[m_last.end() :]).strip()

    # Check if the remaining text is purely noise (i.e. a pincode-only correction like "Sorry, 400021 hai")
    rem_stripped = _clean_segment(working)
    if (pincode or invalid_pincode) and (not rem_stripped or _PINCODE_ONLY_NOISE_RE.match(rem_stripped)):
        return ParsedAddress(
            pincode=pincode,
            invalid_pincode=invalid_pincode,
            is_pincode_only_reply=True,
        )

    # 2. Strip conversational lead-ins ("The address is wrong. It is ...", "पता गलत है।", etc.)
    body = working
    for pat in _LEADIN_PATTERNS:
        body = pat.sub("", body).strip()

    # 3. Extract landmark via prefix or postposition markers
    landmark: Optional[str] = None
    m_post = _POST_LANDMARK_RE.search(body)
    m_pre = _PREFIX_LANDMARK_RE.search(body)

    if m_post:
        landmark = _clean_segment(m_post.group(1))
        body = (body[: m_post.start()] + " " + body[m_post.end() :]).strip()
    elif m_pre:
        landmark = _clean_segment(m_pre.group(1))
        body = (body[: m_pre.start()] + " " + body[m_pre.end() :]).strip()

    # Clean trailing filler words if left over
    body = _TRAILING_NOISE_RE.sub("", body).strip()
    line1_candidate = _clean_segment(body)

    # 4. Handle field-by-field follow-ups when awaiting a specific field
    if awaiting_field == "landmark" and not landmark and line1_candidate and not pincode and not invalid_pincode:
        return ParsedAddress(landmark=line1_candidate, is_landmark_only_reply=True)

    if awaiting_field == "line1" and line1_candidate and not landmark and not pincode and not invalid_pincode:
        return ParsedAddress(line1=line1_candidate, is_line1_only_reply=True)

    if awaiting_field == "pincode" and not pincode and not invalid_pincode:
        # User replied with something non-numeric when asked for pincode
        any_digits = re.search(r"\d+", text)
        if any_digits:
            return ParsedAddress(invalid_pincode=any_digits.group(0), is_pincode_only_reply=True)

    # 5. Validate line1 candidate (avoid treating pure filler like "Sorry" or "Address wrong" as line1)
    line1: Optional[str] = None
    if line1_candidate and not _PINCODE_ONLY_NOISE_RE.match(line1_candidate):
        if len(line1_candidate) >= 4 and _HOUSE_OR_STREET_SIGNAL_RE.search(line1_candidate):
            line1 = line1_candidate
        elif awaiting_field == "line1" and len(line1_candidate) >= 3:
            line1 = line1_candidate

    return ParsedAddress(
        line1=line1,
        landmark=landmark,
        pincode=pincode,
        invalid_pincode=invalid_pincode,
        is_landmark_only_reply=(landmark is not None and line1 is None and pincode is None and invalid_pincode is None),
        is_line1_only_reply=(line1 is not None and landmark is None and pincode is None and invalid_pincode is None),
    )


def mask_address_for_display(text: str) -> str:
    """Mask house/street details and phones for Ops Console / decision trail logs."""
    masked = re.sub(
        r"(?<!\d)(?:\+?91[\s\-]?|0)?([6-9]\d{4})[\s\-]?(\d{5})(?!\d)",
        lambda m: "******" + m.group(2)[-4:],
        text,
    )
    if contains_address_or_pincode(masked):
        pins = re.findall(r"\b(\d{5,6})\b", masked)
        pin_hint = f" (pincode ***{pins[-1][-3:]})" if pins else ""
        return f"[Address details masked]{pin_hint}"
    return masked
