"""Resolve explicit event periods independently from article and retrieval metadata."""
from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta
import re
import unicodedata

from .models import DatePeriod, EvidenceTiming


MONTHS = (
    'january jan يناير', 'february feb فبراير', 'march mar مارس', 'april apr ابريل',
    'may مايو', 'june jun يونيو', 'july jul يوليو', 'august aug اغسطس',
    'september sep sept سبتمبر', 'october oct اكتوبر', 'november nov نوفمبر', 'december dec ديسمبر',
)
MONTH_NUMBER = {name: i for i, names in enumerate(MONTHS, 1) for name in names.split()}
MONTH_NUMBER.update({'كانون الثاني': 1, 'شباط': 2, 'اذار': 3, 'نيسان': 4, 'ايار': 5,
                     'حزيران': 6, 'تموز': 7, 'اب': 8, 'ايلول': 9,
                     'تشرين الاول': 10, 'تشرين الثاني': 11, 'كانون الاول': 12})
MONTH_WORDS = r'[^\W\d_]+(?: [^\W\d_]+)?'
DIGITS_AND_ALIF = str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹أإآٱ', '01234567890123456789اااا')
TODAY = {'today', 'now', 'currently', 'as of today', 'اليوم', 'النهارده', 'النهاردة', 'الان', 'حاليا', 'دلوقتي'}
YESTERDAY = {'yesterday', 'امس', 'امبارح', 'مبارح'}
THIS_YEAR = {'this year', 'هذه السنة', 'هذا العام', 'السنة دي', 'السنه دي'}
LAST_YEAR = {'last year', 'السنة الماضية', 'العام الماضي', 'السنة اللي فاتت', 'السنه اللي فاتت'}


def _normalize(text: str) -> str:
    text = unicodedata.normalize('NFC', text.casefold()).translate(DIGITS_AND_ALIF)
    return ' '.join(''.join(c for c in text if unicodedata.category(c) not in {'Mn', 'Cf'} and c != 'ـ').split())


def _absolute(reference: str | None) -> tuple[date, date] | None:
    if not reference:
        return None
    ref = re.sub(r'^(?:(?:in|on|during|year|في|يوم|بتاريخ|سنة|عام) )+', '', _normalize(reference).strip(' .,،'))
    ref = re.sub(r'(?<=\d)\s*م$', '', ref)
    # Captions can render a spoken year as additive numeral groups, e.g. 1,000 900 79.
    grouped_year = re.fullmatch(r'([12]),?000(?: ([1-9]00))?(?: (0?[1-9]|[1-9][0-9]))?', ref)
    if grouped_year:
        thousands, hundreds, units = grouped_year.groups()
        ref = str(int(thousands) * 1000 + int(hundreds or 0) + int(units or 0))
    if re.fullmatch(r'[12],[0-9]{3}', ref):
        ref = ref.replace(',', '')
    iso = re.fullmatch(r'([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?', ref)
    year_first = re.fullmatch(r'([0-9]{4})([-/.])([0-9]{1,2})\2([0-9]{1,2})', ref)
    numeric = re.fullmatch(r'([0-9]{1,2})([-/.])([0-9]{1,2})\2([0-9]{4})', ref)
    day_first = re.fullmatch(rf'([0-9]{{1,2}}) ({MONTH_WORDS})\.?[,،]? ([0-9]{{4}})', ref)
    month_first = re.fullmatch(rf'({MONTH_WORDS})\.? ([0-9]{{1,2}})[,،]? ([0-9]{{4}})', ref)
    try:
        if iso:
            year, month, day = (int(part) if part else None for part in iso.groups())
            if month is None:
                return date(year, 1, 1), date(year, 12, 31)
            start = date(year, month, day if day is not None else 1)
            return start, start if day is not None else date(year, month, monthrange(year, month)[1])
        if year_first:
            year, _, month, day = year_first.groups()
            exact = date(int(year), int(month), int(day))
            return exact, exact
        if numeric:
            first, _, second, year = numeric.groups()
            # Only infer the order when both readings agree or one is impossible.
            day, month = sorted((int(first), int(second)), reverse=True)
            if day > 12 or day == month:
                exact = date(int(year), month, day)
                return exact, exact
        if day_first or month_first:
            day, month, year = day_first.groups() if day_first else (
                month_first[2], month_first[1], month_first[3])
            event_day = date(int(year), MONTH_NUMBER[month], int(day))
            return event_day, event_day
    except (ValueError, KeyError):
        pass
    return None


def _present(reference: str, excerpt: str) -> bool:
    return bool(re.search(r'(?<!\w)' + re.escape(reference) + r'(?!\w)', excerpt))


def claim_dates(reference: str, anchor: str, published_at: str | None) -> tuple[date, date] | None:
    if not _present(_normalize(reference).strip(' .,،'), _normalize(anchor)):
        return None
    absolute = _absolute(reference)
    if absolute or not published_at:
        return absolute
    published = datetime.fromisoformat(published_at).date()
    ref = _normalize(reference).strip(' .,،')
    if ref in TODAY or ref in YESTERDAY:
        day = published - timedelta(days=ref in YESTERDAY)
        return day, day
    if ref in THIS_YEAR:
        return date(published.year, 1, 1), published
    if ref in LAST_YEAR:
        year = published.year - 1
        return date(year, 1, 1), date(year, 12, 31)
    return None


def wire_period(period: tuple[date, date] | None) -> DatePeriod | None:
    return DatePeriod(start=period[0].isoformat(), end=period[1].isoformat()) if period else None


def publication_day(raw: str | None) -> str | None:
    if not raw:
        return None
    raw = _normalize(raw)
    # Timestamp metadata can include a time. Preserve the stated calendar date, with no relative-date guessing.
    if re.match(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}[t ]\d{2}:', raw):
        try:
            return datetime.fromisoformat(raw.upper()).date().isoformat()
        except ValueError:
            return None
    raw = re.sub(r'^(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|'
                 r'الاثنين|الاثنان|الثلاثاء|الاربعاء|الخميس|الجمعة|السبت|الاحد)[,،]? ', '', raw)
    raw = re.sub(r'(?:[,،|–-]\s*| (?:at |الساعة )?)(?:[01]?\d|2[0-3]):[0-5]\d'
                 r'(?::[0-5]\d)?(?:\s*(?:am|pm|ص|م))?$', '', raw).strip()
    period = _absolute(raw)
    return period[0].isoformat() if period and period[0] == period[1] else None


def assess_timing(claim_period: tuple[date, date] | None, event_reference: object,
                  source: dict, video_published_at: str | None) -> EvidenceTiming:
    event = None
    if (isinstance(event_reference, str) and 0 < len(event_reference) <= 100
            and _present(event_reference, source['snippet'])):
        event = _absolute(event_reference)
    if claim_period is None:
        status = 'unknown_claim_period'
    elif event is None:
        status = 'unknown_event_period'
    elif event[1] < claim_period[0] or event[0] > claim_period[1]:
        status = 'different_period'
    elif event[0] >= claim_period[0] and event[1] <= claim_period[1]:
        status = 'aligned'
    else:
        status = 'insufficient_precision'
    return EvidenceTiming(
        status=status, claim_period=wire_period(claim_period), event_period=wire_period(event),
        event_reference=event_reference if event else None, video_published_at=video_published_at,
        source_published_on=publication_day(source.get('page_published_date')) or publication_day(source.get('published_date')),
        source_reviewed_on=publication_day(source.get('review_date')),
        evidence_retrieved_at=source.get('evidence_retrieved_at'),
    )
