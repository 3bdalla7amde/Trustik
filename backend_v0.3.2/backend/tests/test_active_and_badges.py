import asyncio
import time

import pytest

from app.jobs import AnalysisJobs
from test_task1_contract import synthetic_claim
from test_task2_policy import check, review_with_stances


@pytest.mark.asyncio
@pytest.mark.parametrize('completeness,label', [('complete', 'misinformation'), ('truncated', 'unverified')])
async def test_warning_needs_a_complete_caption_track(completeness, label):
    claim = synthetic_claim('The council opened on Monday.')
    output = await check([claim], lambda prompt: review_with_stances(prompt, 'contradict'), completeness=completeness)
    assert output['video_assessment']['label'] == label
    if completeness != 'complete':
        assert output['video_assessment']['policy_trace']['misinformation_eligible'] is False


class Trace:
    def __init__(self):
        self.events = []

    def __call__(self, name, **fields):
        self.events.append((name, fields))


class Result:
    def __init__(self):
        self.telemetry = {}


def run_job(active_offset_ms):
    jobs = AnalysisJobs.__new__(AnalysisJobs)
    jobs.progress = {}
    trace, result = Trace(), Result()

    async def operation(*_):
        return result

    async def execute():
        async def fake(key, op, trace_):
            return await op()
        jobs._execute = fake
        now = int(time.time() * 1000)
        active = None if active_offset_ms is None else now + active_offset_ms
        await jobs.execute(('k', None), operation, trace=trace, submitted_ms=now - 5, active_at_ms=active)
    asyncio.run(execute())
    return result.telemetry, trace.events


def test_ready_before_the_video_became_active():
    telemetry, events = run_job(60_000)   # the video becomes active a minute from now
    assert telemetry['ready_before_active'] is True and telemetry['wait_after_active_ms'] == 0
    assert telemetry['job_ms'] >= 5 and ('job_ready', {k: telemetry[k] for k in ('job_ms', 'ready_before_active',
                                                                                  'wait_after_active_ms')}) in events


def test_user_waited_when_the_video_was_already_active():
    telemetry, _ = run_job(-2_000)        # active two seconds ago, result only now
    assert telemetry['ready_before_active'] is False and telemetry['wait_after_active_ms'] >= 2_000


def test_no_active_time_means_no_active_fields():
    telemetry, _ = run_job(None)
    assert 'ready_before_active' not in telemetry and 'served_at_unix_ms' in telemetry
