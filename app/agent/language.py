from __future__ import annotations

import re
from typing import Optional

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")

# Common Hinglish Roman-script words (distinct from standard English words)
_HINGLISH_WORDS = {
    "haan",
    "han",
    "nahi",
    "nahin",
    "nhi",
    "kya",
    "karo",
    "karna",
    "karta",
    "karti",
    "kar",
    "sakta",
    "sakti",
    "kal",
    "parso",
    "parson",
    "aaj",
    "subah",
    "dopahar",
    "dophar",
    "shaam",
    "sham",
    "bhaiya",
    "bhai",
    "ghar",
    "paas",
    "pas",
    "galat",
    "sahi",
    "hai",
    "hain",
    "tha",
    "thi",
    "theek",
    "thik",
    "chahiye",
    "bhej",
    "bhejo",
    "bhejna",
    "band",
    "wapas",
    "le",
    "jao",
    "aa",
    "aao",
    "mein",
    "me",
    "pe",
    "ko",
    "ka",
    "ki",
    "ke",
    "abhi",
    "pehle",
    "phir",
    "fir",
    "lunga",
    "lungi",
    "toh",
    "to",
    "do",
    "mat",
    "pagal",
    "bekaar",
    "bekar",
    "dimaag",
    "dimag",
    "khao",
    "kyun",
    "kyu",
    "baar",
    "maine",
    "main",
    "mera",
    "meri",
    "mere",
    "aap",
    "tum",
    "log",
    "kaun",
    "jeeta",
    "accha",
    "achha",
    "batao",
    "ek",
    "ho",
    "ji",
    "pata",
    "radd",
    "ruk",
}

# Stronger Hinglish words that alone clearly indicate Hinglish even in short replies
_STRONG_HINGLISH = {
    "haan",
    "nahi",
    "nahin",
    "kya",
    "karo",
    "parso",
    "subah",
    "dopahar",
    "shaam",
    "bhaiya",
    "galat",
    "sahi",
    "chahiye",
    "bhejo",
    "bhejna",
    "wapas",
    "abhi",
    "pehle",
    "phir",
    "lunga",
    "pagal",
    "bekaar",
    "bekar",
    "dimaag",
    "kyun",
    "maine",
    "ghar",
    "paas",
    "hai",
    "tha",
    "theek",
    "thik",
    "kal",
    "aaj",
    "mat",
    "batao",
    "accha",
    "jeeta",
    "kaun",
}


def detect_script_language(text: str, fallback: Optional[str] = None) -> str:
    """Detect language & script from customer text: ta, hi (Devanagari), hinglish, or en."""
    if not text or not text.strip():
        return fallback or "en"

    if _TAMIL_RE.search(text):
        return "ta"
    if _DEVANAGARI_RE.search(text):
        return "hi"

    tokens = re.findall(r"[a-zA-Z]+", text.lower())
    if not tokens:
        # Pure digits / punctuation (e.g. pincode "400021"): keep current conversation language
        return fallback if fallback in ("en", "hi", "hinglish", "ta") else "en"

    strong_hits = sum(1 for t in tokens if t in _STRONG_HINGLISH)
    weak_hits = sum(1 for t in tokens if t in _HINGLISH_WORDS)

    if strong_hits >= 1 or weak_hits >= 2:
        return "hinglish"

    # Short neutral responses like "STOP" or "ok" keep existing language if already known
    if len(tokens) <= 2 and tokens[0] in ("stop", "ok", "okay"):
        if fallback in ("en", "hi", "hinglish", "ta"):
            return fallback

    return "en"


def normalize_language_code(lang: Optional[str], fallback: str = "en") -> str:
    if lang in ("en", "hi", "hinglish", "ta"):
        return lang
    return fallback
