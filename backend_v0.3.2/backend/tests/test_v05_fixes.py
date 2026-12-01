from app.service import _said_in
from app.policy import required_sources


def test_scaled_number_said_elsewhere_counts():
    assert _said_in('120', 'احنا 120,000,000 واحد مصري')
    assert _said_in('60', 'لو هتعيش 60 سنة')
    assert not _said_in('43', 'دبابات التي 72')
    assert not _said_in('12', 'احنا 1200 واحد')


def test_lenient_needs_one_source_but_health_keeps_two():
    assert required_sources(2, strictness='lenient') == 1
    assert required_sources(2, strictness='lenient', high_risk=True) == 2
    assert required_sources(2, strictness='standard') == 2


def test_rounded_figure_matches_exact_source_number():
    from app.grounding import unsupported_numbers
    assert unsupported_numbers('عدد سكان مصر يبلغ 120 مليون نسمة', 'بنحو 120,101,175 نسمة') == set()
    assert unsupported_numbers('Egypt has 120 million people', 'a population of 120.1 million') == set()
    assert unsupported_numbers('عدد سكان مصر يبلغ 120 مليون نسمة', '106,556,174 نسمة') == {'120'}
    assert unsupported_numbers('passed with 312 votes', 'passed with 310 votes') == {'312'}
