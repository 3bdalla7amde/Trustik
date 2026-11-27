"""Synthetic evidence fixtures exercising the policy through the normal API."""
import json

import httpx
import pytest

from app.main import create_app
from test_gemini_only import EXTRACT, HITS, REQ, cfg, context_reply, response, send, source_assessments, valid
from test_task1_contract import synthetic_claim


async def check(claims, review, *, completeness='complete', failed_query=None, minimum=None, source='native_captions'):
    def handler(request):
        body = json.loads(request.content)
        if request.url.host == 'google.serper.dev':
            if failed_query and failed_query in body['q']:
                return httpx.Response(503)
            hits = [{**hit, 'snippet': hit['snippet'] + ' The council membership register lists 50 members.'} for hit in HITS]
            return httpx.Response(200, json={'organic': hits})
        prompt = body['contents'][0]['parts'][0]['text']
        data = {**EXTRACT, 'claims': claims} if 'claim-extraction stage' in prompt else review(prompt)
        return httpx.Response(200, json=response(json.dumps(data)))

    options = {'min_independent_web_sources': minimum} if minimum is not None else {}
    app = create_app(cfg('live', gemini_api_key='synthetic', serper_api_key='synthetic', **options),
                     transport=httpx.MockTransport(handler))
    request = {**REQ, 'transcript': {
        **REQ['transcript'], 'text': ' '.join(claim['source_quote'] for claim in claims) or 'Hello, everyone.',
        'completeness': completeness, 'source': source,
    }}
    return valid(await send(app, request))


def review_with_stances(prompt, *stances):
    reply = context_reply(prompt)
    for entry, stance in zip(reply['claim_results'], stances, strict=True):
        entry.update(stance=stance, rationale_stance=stance,
                     evidence_match='none' if stance == 'insufficient' else 'direct',
                     source_assessments=source_assessments(stance, [1, 2]))
    return reply


@pytest.mark.asyncio
@pytest.mark.parametrize('stance,claim_label,video_label', [
    ('support', 'supported', 'trusted'),
    ('contradict', 'contradicted', 'misinformation'),
])
async def test_direct_evidence_passes_the_existing_threshold(stance, claim_label, video_label):
    claim = synthetic_claim('The council opened on Monday.')
    output = await check([claim], lambda prompt: review_with_stances(prompt, stance))
    assessment = output['claims'][0]['assessment']
    assert assessment['label'] == claim_label
    assert assessment['policy_trace']['independent_web_threshold_met'] is True
    sources = output['claims'][0]['evidence']
    assert assessment['policy_trace']['independent_web_ids'] == [source['evidence_id'] for source in sources]
    assert [source['model_origin_group'] for source in sources] == [1, 2]
    assert assessment['policy_trace']['structured_stance_consistent'] is True
    assert output['video_assessment']['label'] == video_label


@pytest.mark.asyncio
async def test_one_central_contradiction_survives_an_unrelated_lookup_failure():
    claims = [
        synthetic_claim('The council opened on Monday.', search_query='opening day'),
        synthetic_claim('The council has 50 members.', search_query='member count'),
    ]
    def review(prompt):
        reply = review_with_stances(prompt, 'contradict', 'insufficient')
        reply['main_message_covered'] = False
        return reply
    output = await check(claims, review, failed_query='member count')
    assert output['status'] == 'partial'
    assert output['video_assessment']['label'] == 'misinformation'
    trace = output['video_assessment']['policy_trace']
    assert trace['misinformation_eligible'] is True
    assert trace['contradicted_central_claim_ids'] == [output['claims'][0]['claim_id']]
    assert trace['unresolved_central_claim_ids'] == [output['claims'][1]['claim_id']]
    assert any(reason['code'] == 'central_claim_contradicted' and reason['direct_match']
               for reason in output['video_assessment']['reasons'])


@pytest.mark.asyncio
@pytest.mark.parametrize('assertion,claim_type', [
    ('quoted', 'factual'), ('rejected', 'factual'), ('ambiguous', 'attribution'),
    ('asserted', 'interpretive'),
])
async def test_unsupported_reasoning_and_unendorsed_claims_cannot_trigger_a_warning(assertion, claim_type):
    second = ('Opening on Monday proves that the council acts in good faith.'
              if claim_type == 'interpretive' else 'The council opened on Tuesday.')
    claims = [
        synthetic_claim('The council opened on Monday.'),
        synthetic_claim(second, assertion_status=assertion, claim_type=claim_type),
    ]
    output = await check(claims, lambda prompt: review_with_stances(prompt, 'support', 'contradict'))
    assert output['claims'][0]['assessment']['label'] == 'supported'
    assert output['video_assessment']['label'] == 'partly_verified'
    assert output['video_assessment']['policy_trace']['contradicted_central_claim_ids'] == []


@pytest.mark.asyncio
@pytest.mark.parametrize('completeness,second_stance', [('complete', 'insufficient'), ('truncated', 'support')])
async def test_trusted_requires_support_for_every_central_claim_and_complete_captions(completeness, second_stance):
    claims = [synthetic_claim('The council opened on Monday.'), synthetic_claim('The council has 50 members.')]
    output = await check(claims, lambda prompt: review_with_stances(prompt, 'support', second_stance),
                         completeness=completeness)
    assessment = output['video_assessment']
    assert assessment['label'] == 'partly_verified'
    assert assessment['policy_trace']['all_central_claims_supported'] is (second_stance == 'support')
    assert assessment['policy_trace']['transcript_complete'] is (completeness == 'complete')
    assert assessment['policy_trace']['trusted_eligible'] is False


@pytest.mark.asyncio
async def test_no_checkable_claims_cannot_pass_either_badge_gate():
    output = await check([], None)
    assert output['status'] == 'no_checkable_claims'
    assert output['video_assessment']['label'] == 'unassessed'
    assert output['video_assessment']['policy_trace']['trusted_eligible'] is False
    assert output['video_assessment']['policy_trace']['misinformation_eligible'] is False


@pytest.mark.asyncio
async def test_rejected_extraction_candidate_blocks_trusted_even_with_reported_coverage():
    output = await check(
        [synthetic_claim('The council opened on Monday.'),
         {**synthetic_claim('The council has 50 members.'), 'text': 'x' * 501}],
        lambda prompt: review_with_stances(prompt, 'support'),
    )
    trace = output['video_assessment']['policy_trace']
    assert trace['main_message_coverage_reported'] is True
    assert trace['extraction_candidates_valid'] is False
    assert trace['trusted_eligible'] is False


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['background', 'irrelevant', 'uncertain', 'contradict'])
async def test_only_matching_direct_roles_can_supply_support(role):
    claim = synthetic_claim('The council opened on Monday.')

    def review(prompt):
        reply = review_with_stances(prompt, 'support')
        for source in reply['claim_results'][0]['source_assessments']:
            source.update(role=role, origin_group=source['source_id'] if role == 'contradict' else None)
        return reply

    output = await check([claim], review)
    evidence = output['claims'][0]['evidence']
    assert [item['role'] for item in evidence] == [role, role]
    assert output['claims'][0]['assessment']['label'] == 'inconclusive'
    assert output['claims'][0]['assessment']['policy_trace']['structured_stance_consistent'] is False


@pytest.mark.asyncio
async def test_reported_explanation_conflict_is_diagnostic_and_keeps_the_code_explanation():
    claim = synthetic_claim('The council opened on Monday.')

    def review(prompt):
        reply = review_with_stances(prompt, 'contradict')
        reply['claim_results'][0].update(rationale='Both sources support this statement.', rationale_stance='support')
        return reply

    output = await check([claim], review)
    assessment = output['claims'][0]['assessment']
    assert assessment['label'] == 'contradicted'
    assert assessment['policy_trace']['explanation_stance_consistent'] is False
    assert assessment['policy_trace']['structured_stance_consistent'] is True
    assert 'Both sources support' not in assessment['rationale']
    assert output['claims'][0]['interpretation_rationale'] == 'Both sources support this statement.'


@pytest.mark.asyncio
async def test_a_stricter_configured_threshold_requires_more_independent_sources():
    claim = synthetic_claim('The council opened on Monday.')
    output = await check([claim], lambda prompt: review_with_stances(prompt, 'support'), minimum=3)
    trace = output['claims'][0]['assessment']['policy_trace']
    assert trace['min_independent_web_sources'] == 3
    assert trace['independent_web_threshold_met'] is False
    assert output['video_assessment']['label'] == 'unverified'


@pytest.mark.asyncio
async def test_identical_structured_inputs_give_identical_verdicts_and_conditions():
    claim = synthetic_claim('The council opened on Monday.')
    results = [await check([claim], lambda prompt: review_with_stances(prompt, 'support')) for _ in range(2)]

    def decisions(output):
        claim = output['claims'][0]['assessment']
        video = output['video_assessment']
        ids = {output['claims'][0]['claim_id']: 'claim', **{
            item['evidence_id']: index for index, item in enumerate(output['claims'][0]['evidence'])
        }}
        def trace(data):
            return {name: [ids[item] for item in value] if isinstance(value, list) else value
                    for name, value in data['policy_trace'].items()}
        return claim['label'], trace(claim), video['label'], trace(video)

    assert decisions(results[0]) == decisions(results[1])


@pytest.mark.asyncio
@pytest.mark.parametrize('cited,label', [([1], 'misleading'), ([], 'misinformation')])
async def test_misleading_requires_a_cited_central_contradiction(cited, label):
    def review(prompt):
        reply = review_with_stances(prompt, 'contradict')
        reply['claim_results'][0]['reasons'] = [{
            'code': 'misleading_context',
            'explanation': 'The restriction applied to guests only.',
            'source_ids': cited,
        }]
        return reply

    output = await check([synthetic_claim('The council restricted access for all residents.')], review)
    assert output['video_assessment']['label'] == label


@pytest.mark.asyncio
@pytest.mark.parametrize('stance,label', [
    ('contradict', 'trusted_with_minor_misinformation'), ('insufficient', 'trusted'),
])
async def test_supported_central_claim_with_secondary_detail(stance, label):
    claims = [
        synthetic_claim('The council opened on Monday.'),
        synthetic_claim('Three officials attended the opening.', importance='secondary'),
    ]
    output = await check(claims, lambda prompt: review_with_stances(prompt, 'support', stance))
    assessment = output['video_assessment']
    assert assessment['label'] == label
    if stance == 'contradict':
        reason = next(r for r in assessment['reasons'] if r['code'] == 'secondary_claim_contradicted')
        assert reason['claim_ids'] == [output['claims'][1]['claim_id']]
        assert reason['evidence_ids'] == output['claims'][1]['assessment']['contradicting_evidence_ids']


@pytest.mark.asyncio
@pytest.mark.parametrize('source,completeness,stance,trusted,misinformation', [
    pytest.param('ocr', 'complete', 'support', True, False, id='full-carousel'),
    pytest.param('ocr', 'truncated', 'support', False, False, id='unavailable-slide'),
    pytest.param('asr', 'truncated', 'contradict', False, False, id='capped-asr'),
    pytest.param('ocr', 'unknown', 'contradict', False, False, id='sampled-frames'),
    pytest.param('asr', 'complete', 'contradict', False, True, id='complete-asr'),
])
async def test_media_badges_require_complete_coverage(source, completeness, stance, trusted, misinformation):
    claim = synthetic_claim('The council opened on Monday.')
    output = await check([claim], lambda prompt: review_with_stances(prompt, stance),
                         source=source, completeness=completeness)
    trace = output['video_assessment']['policy_trace']
    assert trace['trusted_eligible'] is trusted
    assert trace['misinformation_eligible'] is misinformation


@pytest.mark.asyncio
async def test_interpretive_central_claim_does_not_block_trusted():
    claims = [synthetic_claim('The council opened on Monday.'),
              synthetic_claim('Opening on Monday proves good faith.', claim_type='interpretive')]
    output = await check(claims, lambda prompt: review_with_stances(prompt, 'support', 'support'))
    assert output['video_assessment']['label'] == 'trusted'
    assert output['video_assessment']['material_claim_ids'] == [output['claims'][0]['claim_id']]


@pytest.mark.asyncio
async def test_withheld_badge_names_the_gate_not_unresolved_claims():
    claims = [synthetic_claim('The council opened on Monday.'),
              synthetic_claim('Opening on Monday proves good faith.', claim_type='interpretive')]
    output = await check(claims, lambda prompt: review_with_stances(prompt, 'support', 'contradict'))
    why = output['video_assessment']['rationale']
    assert 'could not be resolved' not in why
    assert 'badge is withheld' in why


@pytest.mark.asyncio
async def test_private_fact_does_not_block_trusted():
    claims = [synthetic_claim('The council opened on Monday.'),
              synthetic_claim('I paid 30 pounds for water at my hotel.')]

    def review(prompt):
        reply = review_with_stances(prompt, 'support', 'insufficient')
        reply['claim_results'][1]['assertion_type'] = 'personal'
        return reply

    output = await check(claims, review)
    assert output['video_assessment']['label'] == 'trusted'
    assert output['video_assessment']['material_claim_ids'] == [output['claims'][0]['claim_id']]
    assert any('private or personal fact' in note for note in output['uncertainty_notes'])
