"""Timezone and deterministic natural-language date helpers."""
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app.config import get_settings, settings

_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_WEEKDAYS = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}

_MON_PAT = "|".join(sorted(_MONTHS.keys(), key=len, reverse=True))
_WD_PAT = "|".join(sorted(_WEEKDAYS.keys(), key=len, reverse=True))

# Token matching a single date expression inside natural language text
_SINGLE_DATE_RE = re.compile(
    rf"(?P<iso>\b\d{{4}}-\d{{2}}-\d{{2}}\b)"
    rf"|(?P<slash>\b\d{{1,2}}/\d{{1,2}}/\d{{4}}\b)"
    rf"|(?P<dmy>\b(?P<dmy_d>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<dmy_m>{_MON_PAT})\b(?:\s*,?\s*(?P<dmy_y>\d{{4}}))?)"
    rf"|(?P<mdy>\b(?P<mdy_m>{_MON_PAT})\s+(?P<mdy_d>\d{{1,2}})(?:st|nd|rd|th)?\b(?:\s*,?\s*(?P<mdy_y>\d{{4}}))?)"
    rf"|(?P<day_after>\bday\s+after\s+tomorrow\b)"
    rf"|(?P<tomorrow>\btomorrow\b)"
    rf"|(?P<today>\btoday\b)"
    rf"|(?P<rel_wd>\b(?P<rel_mod>next|this)\s+(?P<rel_day>{_WD_PAT})\b)",
    re.IGNORECASE,
)

# Short shared-month ranges like "January 25 and 27, 2027" or "January 25-27, 2027"
_SHARED_MON_AND_RE = re.compile(
    rf"\b(?P<mon>{_MON_PAT})\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<sep>and|&)\s+(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?(?:\s*,?\s*(?P<year>\d{{4}}))?\b",
    re.IGNORECASE,
)
_SHARED_MON_RANGE_RE = re.compile(
    rf"\b(?P<mon>{_MON_PAT})\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s*(?:to|through|until|till|-|–)\s*(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?(?:\s*,?\s*(?P<year>\d{{4}}))?\b",
    re.IGNORECASE,
)
_SHARED_DMY_RANGE_RE = re.compile(
    rf"\b(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s*(?:to|through|until|till|-|–)\s*(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<mon>{_MON_PAT})\b(?:\s*,?\s*(?P<year>\d{{4}}))?",
    re.IGNORECASE,
)
_RANGE_SEP_RE = re.compile(r"^\s*(?:to|through|until|till|-|–)\s*$", re.IGNORECASE)
_AND_SEP_RE = re.compile(r"^\s*(?:and|&|,)\s*$", re.IGNORECASE)


def _tz() -> ZoneInfo:
    try:
        return ZoneInfo(get_settings().app_timezone or settings.app_timezone)
    except Exception:
        return ZoneInfo("UTC")


def now_local() -> datetime:
    return datetime.now(_tz())


def today_local() -> date:
    return now_local().date()


def reference_today() -> date:
    """Configurable reference date (defaults to today_local(); allows snapshot evaluation)."""
    ref = get_settings().reference_date or settings.reference_date
    if ref:
        text = str(ref).strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[tT ].*)?", text):
            return date.fromisoformat(text[:10])
    return today_local()


def describe_today() -> str:
    """e.g. 'Friday, 2027-01-08' — respects configured REFERENCE_DATE and timezone."""
    d = reference_today()
    return f"{d.strftime('%A')}, {d.isoformat()}"


def _resolve_yearless_month_day(
    month: int, day: int, ref: date
) -> Tuple[Optional[date], Optional[str]]:
    """Resolve a month/day without an explicit year using `ref`, flagging ambiguity."""
    try:
        cand = date(ref.year, month, day)
    except ValueError as exc:
        raise ValueError(f"Invalid calendar day {month}/{day}: {exc}") from exc

    if cand >= ref:
        return cand, None

    days_past = (ref - cand).days
    # Cross-year transition (e.g. Dec asking about Jan/Feb -> clearly next year)
    if ref.month >= 11 and month <= 2:
        try:
            return date(ref.year + 1, month, day), None
        except ValueError as exc:
            raise ValueError(f"Invalid calendar day {month}/{day}/{ref.year + 1}: {exc}") from exc

    # Very recent date (e.g. past <= 14 days in same year, such as sick leave / recent query)
    if days_past <= 14:
        return cand, None

    # Otherwise year-less past date is ambiguous between this year and next year
    return None, (
        f"The date without a year (month={month}, day={day}) is ambiguous relative to "
        f"{ref.isoformat()}. Please clarify the intended year (YYYY-MM-DD)."
    )


def _match_to_date(
    m: re.Match, ref: date, override_year: Optional[int] = None
) -> Tuple[Optional[date], Optional[str]]:
    if m.group("iso"):
        return date.fromisoformat(m.group("iso")), None

    if m.group("slash"):
        a_s, b_s, y_s = m.group("slash").split("/")
        a, b, y = int(a_s), int(b_s), int(y_s)
        if a > 12:
            return date(y, b, a), None
        if b > 12:
            return date(y, a, b), None
        if a == b:
            return date(y, a, b), None
        return None, (
            f"Numeric date '{m.group('slash')}' is ambiguous between DD/MM/YYYY and MM/DD/YYYY. "
            "Please specify the month name or YYYY-MM-DD."
        )

    if m.group("dmy") or m.group("mdy"):
        if m.group("dmy"):
            day = int(m.group("dmy_d"))
            mon = _MONTHS[m.group("dmy_m").lower()]
            yr_str = m.group("dmy_y")
        else:
            day = int(m.group("mdy_d"))
            mon = _MONTHS[m.group("mdy_m").lower()]
            yr_str = m.group("mdy_y")

        year = int(yr_str) if yr_str else override_year
        if year is not None:
            return date(year, mon, day), None
        return _resolve_yearless_month_day(mon, day, ref)

    if m.group("day_after"):
        return ref + timedelta(days=2), None
    if m.group("tomorrow"):
        return ref + timedelta(days=1), None
    if m.group("today"):
        return ref, None

    if m.group("rel_wd"):
        mod = m.group("rel_mod").lower()
        wd = _WEEKDAYS[m.group("rel_day").lower()]
        delta = (wd - ref.weekday()) % 7
        if mod == "next":
            delta = delta or 7
        return ref + timedelta(days=delta), None

    return None, None


def extract_date_range_from_text(text: str, ref_date: Optional[date] = None) -> Dict[str, Any]:
    """Deterministically extract ISO start/end dates or ambiguity clarifications from natural text."""
    ref = ref_date or reference_today()
    s = (text or "").strip()
    if not s:
        return {"start_date": None, "end_date": None, "ambiguous": False, "clarification": None, "resolved_dates": []}

    # 1. Check shared-month non-contiguous "Month D1 and D2[, YYYY]" (e.g. T34: "January 25 and 27, 2027")
    m_and = _SHARED_MON_AND_RE.search(s)
    if m_and:
        mon = _MONTHS[m_and.group("mon").lower()]
        d1_n, d2_n = int(m_and.group("d1")), int(m_and.group("d2"))
        yr = int(m_and.group("year")) if m_and.group("year") else None
        try:
            d1, err1 = (date(yr, mon, d1_n), None) if yr else _resolve_yearless_month_day(mon, d1_n, ref)
            d2, err2 = (date(yr, mon, d2_n), None) if yr else _resolve_yearless_month_day(mon, d2_n, ref)
        except ValueError as exc:
            return {"start_date": None, "end_date": None, "ambiguous": True, "clarification": str(exc), "resolved_dates": []}
        if err1 or err2:
            return {"start_date": None, "end_date": None, "ambiguous": True, "clarification": err1 or err2, "resolved_dates": []}
        return {
            "start_date": None,
            "end_date": None,
            "ambiguous": True,
            "clarification": (
                f"You mentioned {d1.isoformat()} and {d2.isoformat()}. Please clarify whether these are "
                f"two separate one-day requests or a single continuous range from {d1.isoformat()} to {d2.isoformat()}."
            ),
            "resolved_dates": [d1.isoformat(), d2.isoformat()],
        }

    # 2. Shared-month continuous ranges: "January 25-27, 2027" or "25 to 27 January 2027"
    for pat in (_SHARED_MON_RANGE_RE, _SHARED_DMY_RANGE_RE):
        m_rng = pat.search(s)
        if m_rng:
            mon = _MONTHS[m_rng.group("mon").lower()]
            d1_n, d2_n = int(m_rng.group("d1")), int(m_rng.group("d2"))
            yr = int(m_rng.group("year")) if m_rng.group("year") else None
            try:
                d1, err1 = (date(yr, mon, d1_n), None) if yr else _resolve_yearless_month_day(mon, d1_n, ref)
                d2, err2 = (date(yr, mon, d2_n), None) if yr else _resolve_yearless_month_day(mon, d2_n, ref)
            except ValueError as exc:
                return {"start_date": None, "end_date": None, "ambiguous": True, "clarification": str(exc), "resolved_dates": []}
            if err1 or err2:
                return {"start_date": None, "end_date": None, "ambiguous": True, "clarification": err1 or err2, "resolved_dates": []}
            return {
                "start_date": d1,
                "end_date": d2,
                "ambiguous": False,
                "clarification": None,
                "resolved_dates": [d1.isoformat(), d2.isoformat()],
            }

    # 3. Sequence of explicit / natural / relative date tokens
    matches = list(_SINGLE_DATE_RE.finditer(s))
    if not matches:
        return {"start_date": None, "end_date": None, "ambiguous": False, "clarification": None, "resolved_dates": []}

    # Propagate explicit year from second token if first omitted year (e.g. "Jan 25 to Jan 27, 2027")
    shared_year: Optional[int] = None
    for m in matches:
        for grp in ("dmy_y", "mdy_y"):
            if m.group(grp):
                shared_year = int(m.group(grp))

    parsed_dates: List[date] = []
    for m in matches:
        try:
            d_val, err = _match_to_date(m, ref, override_year=shared_year)
        except ValueError as exc:
            return {"start_date": None, "end_date": None, "ambiguous": True, "clarification": str(exc), "resolved_dates": []}
        if err:
            return {"start_date": None, "end_date": None, "ambiguous": True, "clarification": err, "resolved_dates": []}
        if d_val is not None:
            parsed_dates.append(d_val)

    if len(parsed_dates) == 1:
        d = parsed_dates[0]
        return {"start_date": d, "end_date": d, "ambiguous": False, "clarification": None, "resolved_dates": [d.isoformat()]}

    if len(parsed_dates) >= 2:
        between = s[matches[0].end():matches[1].start()]
        d1, d2 = parsed_dates[0], parsed_dates[1]
        if _RANGE_SEP_RE.match(between):
            # If e.g. "Dec 30 to Jan 2" wrapped year backward only on end date, handle gracefully
            if d2 < d1 and d1.month >= 11 and d2.month <= 2 and not matches[1].group("dmy_y") and not matches[1].group("mdy_y"):
                d2 = date(d1.year + 1, d2.month, d2.day)
            return {
                "start_date": d1,
                "end_date": d2,
                "ambiguous": False,
                "clarification": None,
                "resolved_dates": [d1.isoformat(), d2.isoformat()],
            }
        if _AND_SEP_RE.match(between):
            return {
                "start_date": None,
                "end_date": None,
                "ambiguous": True,
                "clarification": (
                    f"You mentioned {d1.isoformat()} and {d2.isoformat()}. Please clarify whether these are "
                    f"two separate one-day requests or a continuous date range from {d1.isoformat()} to {d2.isoformat()}."
                ),
                "resolved_dates": [d1.isoformat(), d2.isoformat()],
            }
        return {
            "start_date": None,
            "end_date": None,
            "ambiguous": True,
            "clarification": (
                f"Multiple dates found ({d1.isoformat()}, {d2.isoformat()}). Please clarify the intended "
                "continuous range (e.g. 'from YYYY-MM-DD to YYYY-MM-DD')."
            ),
            "resolved_dates": [d.isoformat() for d in parsed_dates[:2]],
        }

    return {"start_date": None, "end_date": None, "ambiguous": False, "clarification": None, "resolved_dates": []}


def parse_date(value) -> date | None:
    """Accepts ISO strings, 'today'/'tomorrow', or natural single dates; raises ValueError for invalid text."""
    if value in (None, "", "null", "none"):
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[tT ].*)?", text):
        return date.fromisoformat(text[:10])
    low = text.lower()
    ref = reference_today()
    if low == "today":
        return ref
    if low == "tomorrow":
        return ref + timedelta(days=1)
    # Allow explicit natural single dates such as "January 25, 2027"
    info = extract_date_range_from_text(text, ref_date=ref)
    if info["ambiguous"]:
        raise ValueError(info["clarification"] or f"Ambiguous date: {text}")
    if info["start_date"] and info["start_date"] == info["end_date"]:
        return info["start_date"]
    return date.fromisoformat(low[:10])
