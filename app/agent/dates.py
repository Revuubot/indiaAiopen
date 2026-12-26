from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Callable, Optional

# IST is permanently UTC+05:30 (no DST)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

WEEKDAYS_EN = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]
WEEKDAYS_HI = [
    "सोमवार",
    "मंगलवार",
    "बुधवार",
    "गुरुवार",
    "शुक्रवार",
    "शनिवार",
    "रविवार",
]
WEEKDAYS_TA = [
    "திங்கட்கிழமை",
    "செவ்வாய்க்கிழமை",
    "புதன்கிழமை",
    "வியாழக்கிழமை",
    "வெள்ளிக்கிழமை",
    "சனிக்கிழமை",
    "ஞாயிற்றுக்கிழமை",
]

_RELATIVE_OFFSETS: dict[str, int] = {
    "today": 0,
    "aaj": 0,
    "आज": 0,
    "இன்று": 0,
    "tomorrow": 1,
    "kal": 1,
    "कल": 1,
    "நாளை": 1,
    "day_after_tomorrow": 2,
    "day after tomorrow": 2,
    "parso": 2,
    "parson": 2,
    "परसों": 2,
    "நாளை மறுநாள்": 2,
    "in_3_days": 3,
    "3 days": 3,
    "tarso": 3,
    "नरसों": 3,
}

_WEEKDAY_MAP: dict[str, int] = {
    "monday": 0,
    "mon": 0,
    "somvar": 0,
    "सोमवार": 0,
    "திங்கள்": 0,
    "tuesday": 1,
    "tue": 1,
    "mangalvar": 1,
    "मंगलवार": 1,
    "செவ்வாய்": 1,
    "wednesday": 2,
    "wed": 2,
    "budhvar": 2,
    "बुधवार": 2,
    "புதன்": 2,
    "thursday": 3,
    "thu": 3,
    "guruvar": 3,
    "गुरुवार": 3,
    "வியாழன்": 3,
    "friday": 4,
    "fri": 4,
    "shukravar": 4,
    "शुक्रवार": 4,
    "வெள்ளி": 4,
    "saturday": 5,
    "sat": 5,
    "shanivar": 5,
    "शनिवार": 5,
    "சனி": 5,
    "sunday": 6,
    "sun": 6,
    "ravivar": 6,
    "रविवार": 6,
    "ஞாயிறு": 6,
}

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass
class DateResolution:
    valid: bool
    date_iso: Optional[str] = None
    date_obj: Optional[dt.date] = None
    weekday_en: Optional[str] = None
    weekday_hi: Optional[str] = None
    weekday_ta: Optional[str] = None
    error_code: Optional[str] = None  # "sunday" | "out_of_range" | "unparseable"


def get_ist_today(now_utc: Optional[dt.datetime] = None) -> dt.date:
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    return now.astimezone(IST).date()


def valid_reattempt_dates(now_utc: Optional[dt.datetime] = None) -> list[dict[str, str]]:
    """Return all valid re-attempt dates from today to today+3 in IST, excluding Sunday."""
    today = get_ist_today(now_utc)
    out: list[dict[str, str]] = []
    for offset in range(0, 4):
        d = today + dt.timedelta(days=offset)
        if d.weekday() == 6:
            continue
        out.append(
            {
                "date": d.isoformat(),
                "weekday_en": WEEKDAYS_EN[d.weekday()],
                "weekday_hi": WEEKDAYS_HI[d.weekday()],
                "weekday_ta": WEEKDAYS_TA[d.weekday()],
            }
        )
    return out


def format_date_with_weekday(date_iso: str, language: str) -> str:
    d = dt.date.fromisoformat(date_iso)
    wd = d.weekday()
    if language == "hi":
        return f"{date_iso} ({WEEKDAYS_HI[wd]})"
    if language == "ta":
        return f"{date_iso} ({WEEKDAYS_TA[wd]})"
    return f"{date_iso} ({WEEKDAYS_EN[wd]})"


def resolve_reattempt_date(
    day_word: Optional[str],
    now_utc: Optional[dt.datetime] = None,
) -> DateResolution:
    """Compute exact IST date from relative day word, weekday, or YYYY-MM-DD.

    Valid window: today .. today+3 (IST), NEVER Sunday.
    """
    if not day_word:
        return DateResolution(valid=False, error_code="unparseable")

    token = day_word.strip().lower()
    today = get_ist_today(now_utc)

    if token == "out_of_range":
        return DateResolution(valid=False, error_code="out_of_range")

    target: Optional[dt.date] = None

    if token in _RELATIVE_OFFSETS:
        target = today + dt.timedelta(days=_RELATIVE_OFFSETS[token])
    elif token in _WEEKDAY_MAP:
        want_wd = _WEEKDAY_MAP[token]
        delta = (want_wd - today.weekday()) % 7
        target = today + dt.timedelta(days=delta)
    elif _ISO_DATE_RE.match(token):
        try:
            target = dt.date.fromisoformat(token)
        except ValueError:
            return DateResolution(valid=False, error_code="unparseable")
    else:
        # Check for "+N" or "in N days" patterns
        m = re.search(r"(?:in\s+)?(\d+)\s*days?", token)
        if m:
            days = int(m.group(1))
            target = today + dt.timedelta(days=days)
        else:
            return DateResolution(valid=False, error_code="unparseable")

    if target.weekday() == 6:
        return DateResolution(
            valid=False,
            date_iso=target.isoformat(),
            date_obj=target,
            weekday_en=WEEKDAYS_EN[6],
            weekday_hi=WEEKDAYS_HI[6],
            weekday_ta=WEEKDAYS_TA[6],
            error_code="sunday",
        )

    offset = (target - today).days
    if offset < 0 or offset > 3:
        return DateResolution(
            valid=False,
            date_iso=target.isoformat(),
            date_obj=target,
            weekday_en=WEEKDAYS_EN[target.weekday()],
            weekday_hi=WEEKDAYS_HI[target.weekday()],
            weekday_ta=WEEKDAYS_TA[target.weekday()],
            error_code="out_of_range",
        )

    wd = target.weekday()
    return DateResolution(
        valid=True,
        date_iso=target.isoformat(),
        date_obj=target,
        weekday_en=WEEKDAYS_EN[wd],
        weekday_hi=WEEKDAYS_HI[wd],
        weekday_ta=WEEKDAYS_TA[wd],
        error_code=None,
    )


def extract_day_word_from_text(text: str) -> Optional[str]:
    """Deterministic helper to extract unambiguous relative day words from customer text."""
    low = text.lower()
    # Order longest phrases first (e.g. "day after tomorrow" before "tomorrow", "நாளை மறுநாள்" before "நாளை")
    if "day after tomorrow" in low or "day-after-tomorrow" in low:
        return "day_after_tomorrow"
    if "நாளை மறுநாள்" in text:
        return "day_after_tomorrow"
    if re.search(r"\bparso+n?\b", low) or "परसों" in text:
        return "day_after_tomorrow"
    if re.search(r"\btomorrow\b|\btmrw\b|\btom\b|\bkal\b", low) or "कल" in text or "நாளை" in text:
        return "tomorrow"
    if re.search(r"\btoday\b|\baaj\b", low) or "आज" in text or "இன்று" in text:
        return "today"
    if re.search(r"\bnext week\b|\bagle hafte\b|\bnext month\b", low) or "अगले हफ्ते" in text or "அடுத்த வாரம்" in text:
        return "out_of_range"
    m_days = re.search(r"\b(?:in|after)\s+(\d+)\s+days?\b", low)
    if m_days:
        n = int(m_days.group(1))
        if n == 0:
            return "today"
        if n == 1:
            return "tomorrow"
        if n == 2:
            return "day_after_tomorrow"
        if n == 3:
            return "in_3_days"
        return "out_of_range"
    m_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
    if m_iso:
        return m_iso.group(1)
    for key in _WEEKDAY_MAP:
        if key.isascii():
            if re.search(rf"\b{re.escape(key)}\b", low):
                return key
        elif key in text:
            return key
    return None


def extract_slot_from_text(text: str) -> Optional[str]:
    """Deterministic helper to extract morning/afternoon/evening slot across EN/Hinglish/HI/TA."""
    low = text.lower()
    if re.search(r"\bmorning\b|\bsubah\b|\bsavere\b|\bam\b", low) or "सुबह" in text or "सवेरे" in text or "காலை" in text:
        return "morning"
    if re.search(r"\bafternoon\b|\bdopahar\b|\bdophar\b|\bduphar\b|\bnoon\b", low) or "दोपहर" in text or "மதியம்" in text:
        return "afternoon"
    if re.search(r"\bevening\b|\bshaam\b|\bsham\b|\beve\b|\bnight\b", low) or "शाम" in text or "மாலை" in text:
        return "evening"
    return None
