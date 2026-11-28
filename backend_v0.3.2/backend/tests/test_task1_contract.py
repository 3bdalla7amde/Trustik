"""Saved trial records and synthetic provider fixtures for the v0.3 contract."""
import json

import httpx
import pytest
from jsonschema import Draft202012Validator

from app.main import create_app
from scripts.from_export import convert
from test_gemini_only import EXTRACT, HITS, REQ, ROOT, cfg, context_reply, response, send


# These are saved video records, not captures of the original HTTP request bodies.
@pytest.mark.asyncio
async def test_saved_rejected_trial_records_use_dated_wire_version():
    relative_trial = '.files/Video_assesser/New folder/v0.2_trial.json'
    trial = ROOT.parents[1] / relative_trial
    if not trial.is_file():
        trial = ROOT.parents[2] / relative_trial
    if not trial.is_file():
        pytest.skip('The historical export is available in the full project workspace.')
    records = json.loads(trial.read_text(encoding='utf-8-sig'))
    rejected = [record for record in records
                if (record.get('analysis') or {}).get('error', {}).get('code') == 'invalid_request']
    assert len(rejected) == 3
    request_schema = Draft202012Validator(json.loads((ROOT / 'schemas/analyze-request.json').read_text()))
    app = create_app(cfg())
    for record, request in zip(rejected, convert(rejected), strict=True):
        request['request_id'] = record['analysis']['request_id']
        assert request['context']['published_at_unix'] == record['metadata']['create_time']
        request_schema.validate(request)
        current = await send(app, request)
        assert current.status_code == 200
        assert current.json()['contract_version'] == '0.3.0-draft'
        historical = {**request, 'contract_version': '0.2.0-draft'}
        assert not request_schema.is_valid(historical)
        old = await send(app, historical)
        assert old.status_code == 422
        assert old.json()['error']['code'] == 'invalid_request'


@pytest.mark.asyncio
@pytest.mark.parametrize('version', ['0.1.0-draft', '0.2.0-draft'])
async def test_synthetic_undated_legacy_contracts_keep_their_response_version(version):
    request = {**REQ, 'contract_version': version, 'context': {'description': 'Synthetic example.'}}
    app = create_app(cfg())
    previous = await send(app, request)
    assert previous.status_code == 200
    assert previous.json()['contract_version'] == version
    assert 'extraction' not in previous.json()
    if version == '0.2.0-draft':
        assert 'policy_trace' not in previous.json()['video_assessment']
        assert 'policy_trace' not in previous.json()['claims'][0]['assessment']
        assert 'role' not in previous.json()['claims'][0]['evidence'][0]
    incompatible = {**request, 'context': {'published_at_unix': 1760000000}}
    assert (await send(app, incompatible)).status_code == 422


@pytest.mark.asyncio
async def test_synthetic_backend_rate_limit_is_separate_from_provider_failures():
    app = create_app(cfg(max_requests_per_minute=1))
    assert (await send(app)).status_code == 200
    limited = await send(app)
    assert limited.status_code == 429
    assert limited.json()['error'] == {
        'code': 'rate_limited', 'category': 'rate_limit', 'message': 'Pilot rate limit exceeded',
        'retryable': True, 'retry_after_ms': 60000,
    }


def synthetic_claim(text, **changes):
    return {
        **EXTRACT['claims'][0], 'text': text, 'source_quote': text,
        'assertion_status': 'asserted', 'centrality_reason': 'This is the main claim.',
        'claim_type': 'factual', 'time_reference': None, **changes,
    }


async def run_synthetic(extracted, transcript, evaluate=None, completeness='complete'):
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': HITS})
        prompt = json.loads(request.content)['contents'][0]['parts'][0]['text']
        content = extracted if 'claim-extraction stage' in prompt else evaluate(prompt)
        return httpx.Response(200, json=response(json.dumps(content)))

    app = create_app(cfg('live', gemini_api_key='synthetic-key', serper_api_key='synthetic-key'),
                     transport=httpx.MockTransport(handler))
    request = {**REQ, 'transcript': {**REQ['transcript'], 'text': transcript, 'completeness': completeness}}
    return (await send(app, request)).json(), calls


@pytest.mark.asyncio
@pytest.mark.parametrize('changes', [
    {'importance': 'significant'},
    {'assertion_status': 'probably_asserted'},
    {'claim_type': 4},
    {'centrality_reason': '   '},
    {'time_reference': ['yesterday']},
    {'unexpected_field': 'extra'},
])
async def test_synthetic_malformed_claim_fields_are_rejected_before_search(changes):
    text = 'The exchange rate changed yesterday.'
    output, calls = await run_synthetic(
        {**EXTRACT, 'claims': [synthetic_claim(text, **changes)]}, text,
        context_reply,
    )
    assert output['status'] == 'failed'
    assert output['error']['code'] == 'invalid_extraction_output'
    assert output['error']['category'] == 'validation'
    assert output['claims'] == []
    assert 'google.serper.dev' not in calls


@pytest.mark.asyncio
async def test_synthetic_exchange_rate_review_cannot_demote_the_extracted_central_claim():
    # v0.6: the checker's pick is added to the badge set; it never replaces the extracted central claim.
    central = 'The exchange rate reached fifty Egyptian pounds yesterday.'
    secondary = 'The bank opened a branch.'

    def evaluate(prompt):
        result = context_reply(prompt)
        first, second = result['claim_results']
        first.update(stance='insufficient', rationale_stance='insufficient', evidence_match='none', source_assessments=[])
        result['central_claim_ids'] = [second['claim_id']]
        return result

    output, _ = await run_synthetic(
        {**EXTRACT, 'central_message': central, 'claims': [
            synthetic_claim(central, time_reference='yesterday'),
            synthetic_claim(secondary, importance='secondary', centrality_reason='An aside.'),
        ]},
        f'📈 {central} {secondary}', evaluate,
    )
    first, second = output['claims']
    assert output['extraction']['schema_version'] == '1'
    assert output['extraction']['video_id'] == REQ['video_id']
    extracted = output['extraction']['claims'][0]
    assert extracted['claim_id'] == first['claim_id']
    assert extracted['source_quote'] == central and extracted['span']['start_char'] == 3
    assert extracted['time_reference'] == 'yesterday'
    assert output['centrality_conflict']['extracted_claim_ids'] == [first['claim_id']]
    assert output['centrality_conflict']['proposed_claim_ids'] == [second['claim_id']]
    assert output['video_assessment']['material_claim_ids'] == [first['claim_id'], second['claim_id']]
    assert output['video_assessment']['badge'] == 'none'  # the unconfirmed extracted central claim still blocks Trusted


@pytest.mark.asyncio
@pytest.mark.parametrize('extra,covered,badge', [
    ('support', True, 'trusted'),
    ('insufficient', True, 'none'),           # v0.6 (owner 2026-11-28): the added claim must be supported too
    ('contradict', True, 'misinformation'),   # v0.6: a contradicted claim the checker adds is a warning
    ('insufficient', False, 'none'),          # it says the main message was not covered
])
async def test_a_main_claim_the_checker_adds_also_decides_the_badge(extra, covered, badge):
    central = REQ['transcript']['text']
    secondary = 'The bank opened a branch.'

    def evaluate(prompt):
        result = context_reply(prompt)
        first, second = result['claim_results']
        if extra == 'insufficient':
            second.update(stance=extra, rationale_stance=extra, evidence_match='none', source_assessments=[])
        elif extra == 'contradict':
            second.update(next(item for item in context_reply(prompt, stance=extra)['claim_results']
                               if item['claim_id'] == second['claim_id']))
        result.update(central_claim_ids=[first['claim_id'], second['claim_id']], main_message_covered=covered)
        return result

    output, _ = await run_synthetic({**EXTRACT, 'claims': [
        synthetic_claim(central), synthetic_claim(secondary, importance='secondary', centrality_reason='An aside.'),
    ]}, f'{central} {secondary}', evaluate)
    assert output['video_assessment']['badge'] == badge
    assert output['video_assessment']['material_claim_ids'] == [claim['claim_id'] for claim in output['claims']]
    assert output['video_assessment']['policy_trace']['centrality_agrees'] is False  # the disagreement stays visible
    assert output['centrality_conflict']['extracted_claim_ids'] == [output['claims'][0]['claim_id']]


@pytest.mark.asyncio
@pytest.mark.parametrize('assertion,completeness,text', [
    ('quoted', 'complete', 'قرأ بيتًا من الشعر: يا شمسُ، دُوري حولَ أرضي.'),
    ('ambiguous', 'truncated', '… قال: الشمس تدور حول الأرض'),
])
async def test_synthetic_quoted_or_unattributed_content_cannot_be_promoted(assertion, completeness, text):
    def evaluate(prompt):
        assert f'"transcript_completeness": "{completeness}"' in prompt
        return context_reply(prompt, stance='contradict')

    output, _ = await run_synthetic(
        {**EXTRACT, 'central_message': text, 'claims': [synthetic_claim(text, assertion_status=assertion)]},
        text, evaluate, completeness,
    )
    assert output['extraction']['transcript_completeness'] == completeness
    assert output['extraction']['claims'][0]['assertion_status'] == assertion
    assert output['claims'][0]['assessment']['label'] == 'not_assessed'
    assert output['video_assessment']['label'] != 'misinformation'


@pytest.mark.asyncio
async def test_synthetic_direct_support_satisfies_existing_threshold():
    text = REQ['transcript']['text']
    output, _ = await run_synthetic({**EXTRACT, 'claims': [synthetic_claim(text)]}, text, context_reply)
    claim = output['claims'][0]
    assert claim['assessment']['label'] == 'supported'
    assert claim['assessment']['supporting_evidence_ids'] == [item['evidence_id'] for item in claim['evidence']]


@pytest.mark.asyncio
@pytest.mark.parametrize('stance,model_text,claim_label,video_label', [
    ('support', 'These sources contradict the claim.', 'supported', 'trusted'),
    ('contradict', 'These sources support the claim.', 'contradicted', 'misinformation'),
])
async def test_synthetic_explanation_cannot_replace_structured_assessment(stance, model_text, claim_label, video_label):
    text = REQ['transcript']['text']

    def evaluate(prompt):
        result = context_reply(prompt, stance=stance)
        result['claim_results'][0]['rationale'] = model_text
        result['claim_results'][0]['rationale_stance'] = 'contradict' if stance == 'support' else 'support'
        return result

    output, _ = await run_synthetic({**EXTRACT, 'claims': [synthetic_claim(text)]}, text, evaluate)
    claim = output['claims'][0]
    assert claim['assessment']['label'] == claim_label
    assert output['video_assessment']['label'] == video_label
    assert model_text not in claim['assessment']['rationale']
    assert claim['interpretation_rationale'] == model_text
    assert claim['evidence'][0]['interpretation_note'] == model_text
