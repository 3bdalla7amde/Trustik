"""Task 8 replay checks. Scripted outcomes test behavior without human labels."""
import pytest

from evaluation import replay


@pytest.mark.asyncio
async def test_frozen_replay_runs_the_original_and_passage_paths():
    apps = replay.load_apps()
    cases = replay.fixture_cases()
    report = await replay.paired(apps, cases, registry=replay.register_fixture_sources(cases))
    rows = {row['case']: row for row in report['pairs']}
    assert report['compared_claim_source_arrays'] == 8
    assert rows['support']['badges'] == ['trusted', 'trusted']
    assert rows['contradiction']['badges'] == ['misinformation', 'misinformation']
    assert rows['quoted_falsehood']['badges'] == ['misinformation', None]
    assert rows['duplicate_report']['badges'] == ['trusted', None]
    assert rows['invented_quote']['statuses'] == ['completed', 'partial']
    assert report['redesigned']['errors']['gemini_invalid_passage_quote'] == 1
    assert report['baseline']['calls']['checking'] > report['redesigned']['calls']['checking']
    assert report['baseline']['tokens'] is report['redesigned']['tokens'] is None


@pytest.mark.asyncio
async def test_replay_rejects_unequal_evidence(monkeypatch):
    run = replay.run_checker

    async def changed(apps, checker, cases, **kwargs):
        rows = await run(apps, checker, cases, **kwargs)
        if checker == 'redesigned':
            rows['support']['sources'][replay.CLAIM][0] = []
        return rows

    monkeypatch.setattr(replay, 'run_checker', changed)
    cases = replay.fixture_cases()[:1]
    with pytest.raises(ValueError, match='evidence mismatch in support'):
        await replay.paired(replay.load_apps(), cases, registry=replay.register_fixture_sources(cases))
