from app.crawl import relevant_passage
from app.providers import _note_prompt_sizes
from app.telemetry import model_call_context

CLAIM = 'Saltwater and freshwater mix daily in estuaries in 2024'
FILLER = ['Unrelated sentence about sports results and weather today in the city.'] * 30


def doc(*relevant, gap=FILLER):
    return '\n'.join([*gap, relevant[0], *gap, *relevant[1:], *gap])


def test_short_document_is_unchanged():
    assert relevant_passage('Short page.', CLAIM, 500) == 'Short page.'


def test_relevant_paragraphs_far_apart_are_both_kept_in_order_within_budget():
    first = 'Saltwater and freshwater mix in estuaries every day.'
    second = 'Scientists measured the 2024 mixing of saltwater and freshwater in estuaries.'
    out = relevant_passage(doc(first, second), CLAIM, 400)
    assert len(out) <= 400 and out.index(first) < out.index(second)
    assert out.count('sports results') <= 1  # filler is dropped, not kept as context


def test_numbers_outrank_plain_overlap():
    plain = 'Estuaries are places where rivers meet the sea, a general description of estuaries.'
    exact = 'In 2024 saltwater and freshwater mix daily.'
    out = relevant_passage(doc(plain, exact, gap=['filler words here']), CLAIM, len(exact) + 5)
    assert out.strip().endswith(exact) or exact in out


def test_huge_single_paragraph_and_no_match_fall_back_to_a_window():
    big = 'saltwater ' * 600
    assert len(relevant_passage(big, CLAIM, 500)) <= 500
    assert len(relevant_passage('\n'.join(['nothing relevant here at all'] * 200), CLAIM, 500)) <= 500


def test_arabic_paragraphs_are_ranked():
    claim = 'يختلط الماء العذب بالماء المالح في المصبات'
    rows = ['فقرة غير مرتبطة بالموضوع إطلاقا'] * 40 + ['يختلط الماء العذب بالماء المالح في المصبات يوميا'] + ['فقرة غير مرتبطة'] * 40
    assert 'يختلط الماء العذب' in relevant_passage('\n'.join(rows), claim, 150)


def test_prompt_sizes_are_noted_on_the_model_call():
    context = {}
    token = model_call_context.set(context)
    try:
        claims = [{'sources': [{'snippet': 'abc', 'retrieved_page_content': 'x' * 10}, {'search_snippet': 'de'}]}]
        _note_prompt_sizes('I' * 100 + 'P' * 50, 'P' * 50, 'tt', claims)
    finally:
        model_call_context.reset(token)
    sizes = context['prompt_chars']
    assert sizes['instructions'] == 100 and sizes['transcript'] == 2 and sizes['snippets'] == 5
    assert sizes['pages'] == 10 and sizes['sources'] == 2 and sizes['claims_and_other'] == 33
    _note_prompt_sizes('x', 'x', '', [])  # no active model call: must not raise
