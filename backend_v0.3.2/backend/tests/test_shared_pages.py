from app.providers import _share_repeated_pages

PAGE = 'Saltwater and freshwater mix every day in estuaries. ' * 10


def claims():
    return [
        {'claim_id': 'c1', 'sources': [{'id': 1, 'retrieved_page_content': PAGE, 'snippet': 'a'},
                                       {'id': 2, 'retrieved_page_content': 'short'}]},
        {'claim_id': 'c2', 'sources': [{'id': 1, 'retrieved_page_content': PAGE, 'snippet': 'b'},
                                       {'id': 2, 'retrieved_page_content': PAGE + 'different'},
                                       {'id': 3}]},
        {'claim_id': 'c3'},
    ]


def test_repeated_long_page_is_sent_once_and_referenced():
    original = claims()
    wire, shared = _share_repeated_pages(original)
    assert shared == 1
    first, second = wire[0]['sources'][0], wire[1]['sources'][0]
    assert first['retrieved_page_content'] == PAGE and 'retrieved_page_content_same_as' not in first
    assert 'retrieved_page_content' not in second
    assert second['retrieved_page_content_same_as'] == {'claim_id': 'c1', 'source_id': 1}
    assert second['snippet'] == 'b' and second['id'] == 1      # the source keeps its own entry and fields


def test_short_different_missing_and_sourceless_are_left_alone():
    wire, _ = _share_repeated_pages(claims())
    assert wire[0]['sources'][1]['retrieved_page_content'] == 'short'
    assert wire[1]['sources'][1]['retrieved_page_content'].endswith('different')
    assert wire[1]['sources'][2] == {'id': 3} and wire[2] == {'claim_id': 'c3'}


def test_original_claims_are_not_modified_so_quote_checks_keep_their_text():
    original = claims()
    _share_repeated_pages(original)
    assert original[1]['sources'][0]['retrieved_page_content'] == PAGE
    assert 'retrieved_page_content_same_as' not in original[1]['sources'][0]
    assert _share_repeated_pages([])[0] == []
