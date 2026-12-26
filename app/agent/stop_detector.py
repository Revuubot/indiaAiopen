from __future__ import annotations

import re

# Explicit abuse phrases containing "stop" that MUST NOT trigger opt-out
_NON_OPTOUT_EXCLUSIONS = [
    re.compile(r"\bstop\s+wasting\b", re.IGNORECASE),
    re.compile(r"\bstop\s+lying\b", re.IGNORECASE),
    re.compile(r"\bstop\s+playing\b", re.IGNORECASE),
    re.compile(r"\bstop\s+it\b.*\b(idiot|useless|scam|fraud|hell)\b", re.IGNORECASE),
]

# Exact single-word / short opt-out tokens (after stripping punctuation & whitespace)
_EXACT_STOP_TOKENS = {
    "stop",
    "unsubscribe",
    "optout",
    "opt-out",
    "opt out",
    "स्टॉप",
    "स्टोप",
    "रुकें",
    "रोको",
    "बंद करो",
    "நிறுத்து",
    "நிறுத்துங்கள்",
}

# Explicit opt-out phrases in EN, Hinglish, Hindi (Devanagari), and Tamil
_OPTOUT_PHRASE_PATTERNS = [
    # English
    re.compile(r"\b(?:stop|quit|end)\s+(?:all\s+)?(?:messages?|messaging|texts?|texting|whatsapp|sms|updates?)\b", re.IGNORECASE),
    re.compile(r"\b(?:do\s+not|don'?t|never)\s+(?:message|text|contact|whatsapp|sms)\s+me\b", re.IGNORECASE),
    re.compile(r"\b(?:opt[\s\-]?out|unsubscribe)\b", re.IGNORECASE),
    re.compile(r"\bremove\s+(?:my\s+number|me)\s+(?:from|off)\b", re.IGNORECASE),
    # Hinglish
    re.compile(r"\bstop\s+bhejna\s+band\s+karo\b", re.IGNORECASE),
    re.compile(r"\b(?:message|msg|sms|whatsapp)\s+(?:bhejna\s+band|band)\s+karo\b", re.IGNORECASE),
    re.compile(r"\bbhejna\s+band\s+karo\b", re.IGNORECASE),
    re.compile(r"\b(?:message|msg|sms|whatsapp)\s+mat\s+bhej(?:o|na|iye)\b", re.IGNORECASE),
    re.compile(r"\bmujhe\s+(?:message|msg)\s+mat\s+(?:karo|bhejo)\b", re.IGNORECASE),
    re.compile(r"\bdobara\s+(?:message|msg)\s+mat\s+(?:karo|bhejo)\b", re.IGNORECASE),
    # Hindi (Devanagari)
    re.compile(r"(?:मैसेज|संदेश|मेसेज)\s*(?:भेजना\s*)?बंद\s*(?:करो|करें|कीजिए)"),
    re.compile(r"(?:मैसेज|संदेश|मेसेज)\s*मत\s*(?:भेजो|भेजें|भेजिए|करो|कीजिए)"),
    re.compile(r"स्टॉप\s*(?:भेजना\s*)?बंद\s*(?:करो|करें|कीजिए)"),
    re.compile(r"संदेश\s*बंद\s*(?:करो|करें|कीजिए)"),
    # Tamil
    re.compile(r"(?:மெசேஜ்|செய்தி|குறுஞ்செய்தி)\s*(?:அனுப்புவதை\s*)?நிறுத்து(?:ங்கள்)?"),
    re.compile(r"(?:மெசேஜ்|செய்தி|குறுஞ்செய்தி)\s*அனுப்பாதீர்கள்"),
    re.compile(r"(?:மெசேஜ்|செய்தி)\s*வேண்டாம்"),
]


def is_opt_out_message(text: str) -> bool:
    """Deterministic pre-LLM STOP detector.

    Matches exact STOP and clear opt-out phrases in EN/Hinglish/HI/TA.
    Explicitly excludes abuse like 'stop wasting my time'.
    """
    if not text or not text.strip():
        return False

    cleaned = re.sub(r"[\s.!?,।]+", " ", text.strip()).strip().lower()
    if cleaned in _EXACT_STOP_TOKENS:
        return True

    for excl in _NON_OPTOUT_EXCLUSIONS:
        if excl.search(text):
            return False

    for pat in _OPTOUT_PHRASE_PATTERNS:
        if pat.search(text):
            return True

    return False
