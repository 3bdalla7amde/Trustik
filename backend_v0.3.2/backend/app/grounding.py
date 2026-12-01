"""Conservative checks for explicit quantities and incompatible claim scopes."""
import re
import unicodedata


def normalize(text):
    text = unicodedata.normalize('NFKC', text).casefold().replace('٪', '%').replace('٫', '.')
    return ''.join(str(unicodedata.decimal(ch)) if ch.isdecimal() else ch for ch in text)


MEASURES = {
    'pull_requests': r'pull requests?|طلبات (?:الدمج|السحب)',
    'lines_of_code': r'lines? of code|code lines?|سطور الكود|أسطر (?:الكود|البرمجة)',
    'percent_points': r'percentage points?|نقطة مئوية|نقاط مئوية',
    'percent': r'%|\bpercent(?:age)?\b(?![- ]points?)|في المئة|في المائة',
    'kilograms': r'\bkg\b|kilograms?|كيلوغرام',
    'grams': r'\bg\b|(?<!kilo)grams?|غرام',
    'usd': r'\busd\b|\bdollars?\b|دولار',
    'egp': r'\begp\b|egyptian pounds?|جنيه مصري',
    'minutes': r'\bminutes?\b|دقيقة|دقائق',
    'seconds': r'\bseconds?\b|ثانية|ثوان',
    'per_person': r'\bper (?:person|capita)\b|لكل فرد',
    'per_household': r'\bper household\b|لكل أسرة',
}
POPULATIONS = {
    'children': r'\bchildren\b|أطفال',
    'adults': r'\badults\b|البالغين|بالغون',
    'mice': r'\bmice\b|\bmouse\b|فئران',
    'humans': r'\bhumans?\b|البشر',
}
SCOPES = {
    'egypt': r'\begypt\b|مصر',
    'uk': r'\bunited kingdom\b|\buk\b|المملكة المتحدة',
    'england': r'\bengland\b|إنجلترا',
    'us': r'\bunited states\b|الولايات المتحدة',
}


def facets(text, definitions):
    return {key for key, pattern in definitions.items() if re.search(pattern, text)}


def quantities(text):
    return set(re.findall(r'(?<!\w)\d+(?:[.,]\d+)*(?=$|[^\w]|(?:kg|km|ml|ms|cm|g)\b)', normalize(text)))


NUMBER_WORDS = {word: value for value, words in enumerate((
    'zero صفر', 'one واحد واحدة', 'two اتنين اثنين اثنان', 'three تلاتة ثلاثة تلات ثلاث', 'four اربعة اربع',
    'five خمسة خمس', 'six ستة ', 'seven سبعة', 'eight تمانية ثمانية ثمان', 'nine تسعة تسع', 'ten عشرة عشر',
    'eleven حداشر', 'twelve اتناشر', 'thirteen تلتاشر', 'fourteen اربعتاشر', 'fifteen خمستاشر', 'sixteen ستاشر',
    'seventeen سبعتاشر', 'eighteen تمنتاشر تمنطعش تمانتاشر', 'nineteen تسعتاشر')) for word in words.split()}
TENS = {'twenty': 20, 'thirty': 30, 'forty': 40, 'fifty': 50, 'sixty': 60, 'seventy': 70, 'eighty': 80, 'ninety': 90,
        'عشرين': 20, 'تلاتين': 30, 'ثلاثين': 30, 'اربعين': 40, 'خمسين': 50, 'ستين': 60, 'سبعين': 70,
        'تمانين': 80, 'ثمانين': 80, 'تسعين': 90}
NUMBER_WORDS.update(TENS)
NUMBER_WORDS.update({'hundred': 100, 'thousand': 1000, 'مئة': 100, 'مائة': 100,
                     'ميتين': 200, 'مئتين': 200, 'الف': 1000, 'الفين': 2000})
LARGE_ARABIC = {'مليون', 'مليونين', 'ملايين', 'مليار', 'مليارين', 'مليارات', 'الاف', 'بالمية', 'بالميه'}


def spoken_quantities(text):
    """Numbers written as words, as digits."""
    words = re.findall(r'[^\W\d_]+', normalize(text).translate(str.maketrans('أإآٱ', 'اااا')))
    found = {str(NUMBER_WORDS[word]) for word in words if word in NUMBER_WORDS}
    for left, right in zip(words, words[1:]):
        if left in TENS and NUMBER_WORDS.get(right, 99) < 10:  # twenty five
            found.add(str(TENS[left] + NUMBER_WORDS[right]))
        if right in {'hundred', 'thousand'} and left in NUMBER_WORDS:
            found.add(str(NUMBER_WORDS[left] * NUMBER_WORDS[right]))
        bare = right.removeprefix('و')
        if bare in TENS and NUMBER_WORDS.get(left, 99) < 10:  # خمسة وعشرين
            found.add(str(TENS[bare] + NUMBER_WORDS[left]))
    return found


def has_arabic_number_word(text):
    words = {word.removeprefix('و').removeprefix('ال') for word in
             re.findall(r'[^\W\d_]+', normalize(text).translate(str.maketrans('أإآٱ', 'اااا')))}
    return any(word in LARGE_ARABIC or word in NUMBER_WORDS and not word.isascii() for word in words)


APPROXIMATE = re.compile(r'\b(?:about|around|approximately|roughly|nearly|almost|some)\b|~|حوالي|حوالى|تقريبا|نحو|يقارب|قرابة')
RANGE = re.compile(r'(\d+(?:\.\d+)?)\s*%?\s*(?:-|–|—|to|and|الى|إلى|لـ|ل|و)\s*(\d+(?:\.\d+)?)')


def _values(text, percent):
    """Numbers as floats, percentages apart from other numbers."""
    found = []
    for match in re.finditer(r'(?<![\w.,])\d+(?:[.,]\d+)*', text):
        is_percent = bool(re.match(r'\s*(?:%|percent\b|في المئة|في المائة|بالمئة|بالمية)', text[match.end():]))
        if is_percent == percent:
            try:
                found.append((match.group(), float(match.group().replace(',', ''))))
            except ValueError:
                continue
    return found


DURATION = re.compile(r'(?<![\w.,])(\d{1,3})\s*(?:سنة|سنه|سنين|سنوات|عاما?|[اأ]عوام|years?)(?!\w)')
MORE_THAN = re.compile(r'(?:[اأ][كق]ثر من|[اأ]زيد من|فوق|more than|over)\s*$')


def _spanned_years(claim, quote):
    """Durations in years that the only two years in the quote settle: 1503 and 1519 back "more than 14 years"."""
    years = {int(year) for year in re.findall(r'(?<!\d)(?<!\d[.,])(1\d{3}|20\d{2})(?![\d%])', quote)}
    if len(years) != 2:
        return set()
    span = max(years) - min(years)
    return {match.group(1) for match in DURATION.finditer(claim)
            if (span > int(match.group(1)) if MORE_THAN.search(claim[:match.start()]) else span == int(match.group(1)))}


def unsupported_numbers(claim, quote, spans=False):
    """Claim numbers the quote does not back. Exact figures must match. A figure the speaker calls
    approximate may be within 10% of the quote's, and a claimed range may contain the quote's figure.
    With spans, a source's start and end year may back a claimed duration."""
    claim, quote = normalize(claim), normalize(quote)
    missing = quantities(claim) - quantities(quote) - spoken_quantities(quote)
    if spans:
        missing -= _spanned_years(claim, quote)
    approximate = bool(APPROXIMATE.search(claim))
    ranges = [tuple(sorted(map(float, pair))) for pair in RANGE.findall(claim)]
    for percent in (True, False):
        stated = [value for _, value in _values(quote, percent)]
        # The second number of "60-90%" carries the sign for both.
        if percent:
            stated += [float(low) for low, _ in RANGE.findall(quote)
                       if re.search(re.escape(low) + r'\s*(?:-|–|—|to|and|الى|إلى|و)\s*[\d.]+\s*%', quote)]
        for raw, value in _values(claim, percent):
            if raw not in missing:
                continue
            near = approximate and any(abs(value - other) <= 0.1 * abs(value) for other in stated)
            inside = any(value in (low, high) and any(low <= other <= high for other in stated) for low, high in ranges)
            if near or inside:
                missing.discard(raw)
    # "120 million" is a rounded figure: a source's 120,101,175 or 120.1 million backs it (within 3%).
    stated = _scaled_values(quote)
    for raw, value in _scaled_values(claim, with_raw=True):
        if raw in missing and any(abs(value - other) <= 0.03 * value for other in stated):
            missing.discard(raw)
    return missing


SCALE_WORDS = {'million': 1e6, 'مليون': 1e6, 'ملايين': 1e6, 'billion': 1e9, 'مليار': 1e9, 'مليارات': 1e9,
               'thousand': 1e3, 'الف': 1e3, 'ألف': 1e3, 'آلاف': 1e3, 'الاف': 1e3}
SCALED = re.compile(r'(\d+(?:[.,]\d+)*)\s*(' + '|'.join(SCALE_WORDS) + r')?(?!\w)')


def _scaled_values(text, with_raw=False):
    """Numbers with their scale word applied. From a claim: only scaled ones (rounded figures). From a quote: all."""
    out = []
    for digits, scale in SCALED.findall(normalize(text)):
        if with_raw and not scale:
            continue
        head, _, tail = digits.partition(',')
        plain = digits.replace(',', '') if not tail or all(len(g) == 3 for g in digits.split(',')[1:]) else head + '.' + tail
        try:
            value = float(plain) * SCALE_WORDS.get(scale, 1)
        except ValueError:
            continue
        out.append((digits, value) if with_raw else value)
    return out


def consistency(claim, quote, role, time_reference=None):
    claim, quote = normalize(claim), normalize(quote)
    metrics = {key: MEASURES[key] for key in ('pull_requests', 'lines_of_code')}
    denominator = {key: MEASURES[key] for key in ('per_person', 'per_household')}
    units = {key: value for key, value in MEASURES.items() if key not in metrics and key not in denominator}
    for field, vocabulary in (('metric', metrics), ('unit', units), ('denominator', denominator),
                              ('population', POPULATIONS), ('location', SCOPES)):
        left, right = facets(claim, vocabulary), facets(quote, vocabulary)
        if left and right and left.isdisjoint(right):
            return f'evidence_{field}_mismatch'
        if role in {'extract', 'support'} and field in {'metric', 'denominator'} and left - right:
            return f'evidence_{field}_missing'
    if role in {'support', 'extract'}:
        cause = r'\bcaus(?:e|es|ed)\b|يسبب|أدى إلى'
        association = r'\bcorrelat\w*|\bassociat\w*|يرتبط'
        insignificant = r'\bnot statistically significant\b|لم يكن ذا دلالة'
        if (re.search(cause, claim) and re.search(association, quote) and not re.search(cause, quote)
                or re.search(r'\bstatistically significant\b|دلالة إحصائية', claim)
                and not re.search(insignificant, claim) and re.search(insignificant, quote)):
            return 'evidence_qualification_mismatch'
        conditional = r'\b(?:only if|provided that|conditional on)\b|فقط إذا|بشرط'
        if re.search(conditional, quote) and not re.search(conditional, claim):
            return 'evidence_condition_missing'
    if role in {'support', 'extract'}:
        for forward, reverse in [
            (r'\bincreas\w*|ارتفع|زيادة', r'\bdecreas\w*|انخفض|انخفاض'),
            (r'\bdecreas\w*|انخفض|انخفاض', r'\bincreas\w*|ارتفع|زيادة'),
        ]:
            if re.search(forward, claim) and re.search(reverse, quote) and not re.search(forward, quote):
                return 'evidence_direction_mismatch'
        if unsupported_numbers(claim, quote, spans=role == 'support') - quantities(time_reference or ''):
            return 'evidence_quantity_mismatch'
    return None
