from __future__ import annotations

import re

# Guardrail blocking outgoing messages that promise discounts, refunds, cashback, or free delivery.
# Carefully allows explicit *negations* ("cannot offer a discount or refund"), while catching any promise.
_PROMISE_PATTERNS = [
    # Positive English promises
    re.compile(
        r"\b(?:we\s+(?:can|will|'ll)|i\s+(?:can|will|'ll)|you\s+(?:will|get|receive)|approved|granted|offering|give\s+you|giving\s+you)\b"
        r"[^.\n]{0,40}\b(?:discount|refund|cashback|free\s+delivery|free\s+shipping|waive|voucher|coupon|\d+\s*%\s*off)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b\d+\s*%\s*(?:off|discount)\b", re.IGNORECASE),
    re.compile(r"\b(?:free\s+delivery|free\s+shipping)\s+(?:is\s+)?(?:applied|approved|included|for\s+you)\b", re.IGNORECASE),
    re.compile(r"\brefund\s+(?:has\s+been\s+)?(?:processed|approved|initiated|issued)\b", re.IGNORECASE),
    # Positive Hinglish / Hindi / Tamil promises
    re.compile(r"\b(?:discount|refund|cashback)\s+(?:de\s+denge|mil\s+jayega|kar\s+denge|de\s+rahe)\b", re.IGNORECASE),
    re.compile(r"(?:छूट|रिफंड|कैशबैक)\s*(?:देंगे|मिलेगा|दे\s*सकते\s*हैं|स्वीकृत)"),
    re.compile(r"(?:தள்ளுபடி|பணம்\s*திரும்ப)\s*(?:தருகிறோம்|வழங்கப்படும்|கிடைக்கும்)"),
]


def violates_no_promise_policy(text: str) -> bool:
    """Return True if outgoing text promises a refund, discount, cashback, or free delivery."""
    if not text:
        return False
    for pat in _PROMISE_PATTERNS:
        if pat.search(text):
            return True
    return False


def enforce_outgoing_guardrail(text: str, language: str = "en") -> str:
    """Block any outgoing text that violates the no-promise guardrail."""
    if not violates_no_promise_policy(text):
        return text
    fallbacks = {
        "en": "I cannot offer discounts, refunds, or free delivery. Would you like to schedule a re-attempt or return the order?",
        "hinglish": "Hum discount, refund ya free delivery nahi de sakte. Kya aap delivery dubara schedule karna chahenge ya order return karein?",
        "hi": "हम छूट, रिफंड या मुफ्त डिलीवरी नहीं दे सकते। क्या आप फिर से डिलीवरी करवाना चाहेंगे या ऑर्डर वापस करना चाहेंगे?",
        "ta": "தள்ளுபடி, பணம் திரும்பப் பெறுதல் அல்லது இலவச டெலிவரி வழங்க முடியாது. மீண்டும் டெலிவரி செய்யலாமா அல்லது ஆர்டரை திருப்பி அனுப்பலாமா?",
    }
    return fallbacks.get(language, fallbacks["en"])
