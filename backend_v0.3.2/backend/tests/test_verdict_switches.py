"""EVIDENCE_MODE, STRICTNESS and the high-risk source rule."""
from types import SimpleNamespace as NS

import pytest

from app.config import Settings
from app.policy import _independent_web_sources, is_high_risk, required_sources


def source(domain, retrieved):
    doc = NS(status='retrieved') if retrieved else None
    return (domain, f'origin:{domain}', f'excerpt {domain}', NS(document_retrieval=doc))


def test_required_sources():
    assert required_sources(2) == 2
    assert required_sources(2, strictness='strict') == 3
    assert required_sources(2, high_risk=True) == 3
    assert required_sources(2, strictness='strict', high_risk=True) == 3


def test_high_risk_is_health_only():
    assert is_high_risk(['Health', 'news'])
    assert not is_high_risk(['economics', 'technology'])
    assert not is_high_risk(None)


def test_snippet_allowed_accepts_page_plus_snippet():
    pair = [source('a.org', True), source('b.org', False)]
    assert _independent_web_sources(pair, 2, require_retrieved=True)


def test_passage_only_rejects_snippet_as_second_source():
    pair = [source('a.org', True), source('b.org', False)]
    assert not _independent_web_sources(pair, 2, require_retrieved=True, require_all_retrieved=True)
    pages = [source('a.org', True), source('b.org', True)]
    assert _independent_web_sources(pages, 2, require_all_retrieved=True)


def test_strict_needs_a_third_source():
    two = [source('a.org', True), source('b.org', True)]
    assert not _independent_web_sources(two, required_sources(2, strictness='strict'))


@pytest.mark.parametrize('field,value', [('evidence_mode', 'snippets'), ('strictness', 'loose')])
def test_invalid_switch_values_are_rejected(field, value):
    with pytest.raises(ValueError):
        Settings(**{field: value})


def test_defaults():
    s = Settings()
    assert (s.evidence_mode, s.strictness) == ('snippet_allowed', 'standard')
