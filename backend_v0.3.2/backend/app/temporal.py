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
# Ongoing or habitual claims ("every day", "currently"): judged against the year before the video.
ONGOING = {'daily', 'every day', 'everyday', 'always', 'still', 'nowadays', 'these days', 'ongoing',
           'يوميا', 'كل يوم', 'دائما', 'دايما', 'باستمرار', 'هذه الايام', 'الايام دي', 'لسه', 'مازال', 'ما زال'}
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
    # The same spoken-year forms inside a longer reference: "نوفمبر 2,000 26" -> "نوفمبر 2026", "مارس 2,020".
    ref = re.sub(r'(?<![\d,])([12]),?000(?: ([1-9]00))?(?: (0?[1-9]|[1-9][0-9]))?(?![\d,])',
                 lambda m: str(int(m[1]) * 1000 + int(m[2] or 0) + int(m[3] or 0)), ref)
    ref = re.sub(r'(?<![\d,])([12]),([0-9]{3})(?![\d,])', r'\1\2', ref)
    month_year = re.fullmatch(rf'({MONTH_WORDS})\.?[,،]? ([0-9]{{4}})', ref)
    if month_year and month_year[1] in MONTH_NUMBER:
        year, month = int(month_year[2]), MONTH_NUMBER[month_year[1]]
        return date(year, month, 1), date(year, month, monthrange(year, month)[1])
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


# Units that make a phrase a length of time ("10 دقايق", "for one year") or a clock time ("الساعة 5").
DURATION_UNITS = {
    'ثانيه', 'ثانية', 'ثواني', 'ثوان', 'دقيقه', 'دقيقة', 'دقايق', 'دقائق', 'ساعه', 'ساعة', 'ساعات', 'ساعتين',
    'الساعه', 'الساعة', 'يوم', 'ايام', 'يومين', 'اسبوع', 'اسابيع', 'اسبوعين', 'شهر', 'شهور', 'اشهر', 'شهرين',
    'سنه', 'سنة', 'سنين', 'سنوات', 'سنتين', 'عام', 'اعوام', 'عامين', 'second', 'seconds', 'minute', 'minutes',
    'min', 'mins', 'hour', 'hours', 'hr', 'hrs', 'day', 'days', 'week', 'weeks', 'month', 'months', 'year', 'years',
    'am', 'pm', 'oclock',
}
# Words that turn a duration into a point in time ("قبل 3 سنين", "3 years ago", "الشهر اللي فات").
RELATIVE_MARKERS = {
    'فات', 'فاتت', 'الماضي', 'الماضية', 'الماضيه', 'ماضي', 'السابق', 'السابقة', 'الجاي', 'الجايه', 'الجاية',
    'القادم', 'القادمة', 'المقبل', 'المقبلة', 'قبل', 'من', 'منذ', 'اخر', 'last', 'ago', 'next', 'previous', 'past',
    'this', 'coming', 'since', 'earlier', 'later',
}


def dated_reference(reference: str | None) -> bool:
    """Whether a time reference may name when the claim holds. A plain duration or clock time does not.

    The extractor sometimes copies "10 دقايق" or "تسع ساعات" into time_reference. Such a phrase says how long
    something takes, so it must not make the claim time-bound. Anything else, including a vague relative date,
    stays a date reference."""
    if not reference or not reference.strip():
        return False
    ref = _normalize(reference).strip(' .,،')
    words = set(re.findall(r'[^\W\d_]+', ref))
    if (_absolute(reference) or ref in TODAY | YESTERDAY | THIS_YEAR | LAST_YEAR | ONGOING
            or words & (RELATIVE_MARKERS | set(MONTH_NUMBER))
            or re.search(r'(?<![\d.,])(1[0-9]{3}|20[0-9]{2})(?![\d%])', ref)):
        return True
    return not (words & DURATION_UNITS)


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
    if ref in ONGOING:
        return published - timedelta(days=365), published
    return None


def claim_period(claim: dict, published_at: str | None) -> tuple[bool, tuple[date, date] | None]:
    """(is the claim tied to a time, its calendar period). The extractor's resolved dates come first."""
    scope = claim.get('time_scope')
    scope = scope if isinstance(scope, dict) or scope is None else scope.model_dump()
    reference = claim.get('time_reference')
    if not dated_reference(reference):
        reference = None  # a duration or clock time says how long, not when
    if scope is None:
        return bool(reference), claim_dates(reference, claim['source_quote'], published_at) if reference else None
    if scope['kind'] == 'timeless':
        return False, None
    if scope.get('start'):
        start, end = date.fromisoformat(scope['start']), date.fromisoformat(scope['end'])
        if scope['kind'] == 'ongoing' and start == end and published_at and not _absolute(reference):
            # A continuing state cannot hold on one day only. That day is when the speaker described it.
            start = end - timedelta(days=365)
        return True, (start, end)
    period = claim_dates(reference, claim['source_quote'], published_at) if reference else None
    if period is None and scope['kind'] == 'ongoing' and published_at:
        published = datetime.fromisoformat(published_at).date()
        period = published - timedelta(days=365), published
    return True, period


def scope_digits(claim: dict) -> str:
    """Numbers a resolved date may add to the claim text, so they are not mistaken for quantities."""
    scope = claim.get('time_scope')
    scope = scope if isinstance(scope, dict) or scope is None else scope.model_dump()
    parts = [str(int(part)) + ' ' + part for day in ((scope or {}).get('start'), (scope or {}).get('end')) if day
             for part in day.split('-')]
    return ' '.join([claim.get('time_reference') or '', *parts])


NEWS_MARGIN = timedelta(days=7)


def _accepts(status, kind, claim_period, event, source_published, *, role=None, reference=None, published=None) -> bool:
    if kind is None:  # results without a resolved scope keep the older exact rule
        return status == 'aligned'
    if status in {'aligned', 'insufficient_precision'}:  # overlapping periods do not conflict
        return True
    # A speaker's "today" is often the day they talk about the news, so support may be a few days older.
    # A refutation stays exact: an earlier figure must never contradict today's.
    margin = timedelta(days=1)
    if (kind == 'event' and role == 'support' and reference
            and _normalize(reference).strip(' .,،') in TODAY | YESTERDAY):
        margin = NEWS_MARGIN
    if status == 'different_period':  # neighbouring days are reporting delay or a time zone
        return bool(kind == 'event' and event and claim_period[0] - event[1] <= margin
                    and event[0] - claim_period[1] <= timedelta(days=1))
    if status == 'unknown_event_period':
        # Undated text: the publication date must allow it to be about this period.
        if source_published:
            early = margin if margin == NEWS_MARGIN else timedelta(0)
            return date.fromisoformat(source_published) >= claim_period[0] - early
        return kind == 'ongoing'
    if status == 'unknown_claim_period' and role == 'support' and not dated_reference(reference):
        # The speaker gave no calendar date (at most a duration). Support counts unless it describes
        # something after the video. A refutation still needs a known period.
        return event is None or published is None or event[0] <= published
    return False


PRECISE_PERIOD = timedelta(days=31)


def disjoint_periods(periods) -> bool:
    """Whether dated sources describe events too far apart to be the same one.

    Only periods of a month or less count. A year read from a quote ("1503", "Hogarth (2001)") is background
    dating, not the event the source reports, and two such years cannot show two different events."""
    dated = [(date.fromisoformat(period.start), date.fromisoformat(period.end)) for period in periods if period]
    dated = [(start, end) for start, end in dated if end - start <= PRECISE_PERIOD]
    return bool(dated) and max(start for start, _ in dated) - min(end for _, end in dated) > NEWS_MARGIN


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


URL_DATE = re.compile(r'(?<!\d)(20\d\d)(?:[-/](\d{1,2})[-/](\d{1,2})|(\d{2})(\d{2}))(?=[-/._]|$)')


def url_day(url: str | None) -> str | None:
    """The publication day a news URL carries, e.g. /2026/11/18/, -2026-11-18/ or /20261118-."""
    path = (url or '').split('://', 1)[-1].partition('/')[2].partition('?')[0]
    for year, month, day, month2, day2 in URL_DATE.findall(path):
        try:
            return date(int(year), int(month or month2), int(day or day2)).isoformat()
        except ValueError:
            continue
    return None


def assess_timing(claim_period: tuple[date, date] | None, event_reference: object,
                  source: dict, video_published_at: str | None, *, kind: str | None = None,
                  event_start: object = None, event_end: object = None, role: str | None = None,
                  time_reference: str | None = None, quote: str | None = None) -> EvidenceTiming:
    event = None
    if (isinstance(event_reference, str) and 0 < len(event_reference) <= 100
            and _present(event_reference, source['snippet'])):
        event = _absolute(event_reference)
    if event is None and kind is not None:
        # The checker's own reading of the excerpt's date, in the same ISO form as the claim.
        try:
            first, last = date.fromisoformat(event_start or event_end), date.fromisoformat(event_end or event_start)
            event = (first, last) if first <= last else None
        except (TypeError, ValueError):
            event = None
    if event is None and kind is not None and quote:
        # The checker left the date out, but the decisive quote names years: "1503–1519", "Hogarth (2001)".
        years = sorted({int(y) for y in re.findall(r'(?<![\d.,])(1[0-9]{3}|20[0-9]{2})(?![\d%])', _normalize(quote))
                        if int(y) <= date.today().year})
        if years:
            event = date(years[0], 1, 1), date(years[-1], 12, 31)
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
    published_on = publication_day(source.get('page_published_date')) or publication_day(source.get('published_date'))
    if kind is not None:
        published_on = published_on or url_day(source.get('url'))
    return EvidenceTiming(
        status=status, claim_period=wire_period(claim_period), event_period=wire_period(event),
        accepted=_accepts(status, kind, claim_period, event, published_on, role=role, reference=time_reference,
                          published=datetime.fromisoformat(video_published_at).date() if video_published_at else None),
        event_reference=event_reference if event and isinstance(event_reference, str) else None, video_published_at=video_published_at,
        source_published_on=published_on,
        source_reviewed_on=publication_day(source.get('review_date')),
        evidence_retrieved_at=source.get('evidence_retrieved_at'),
    )
