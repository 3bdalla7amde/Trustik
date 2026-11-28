import test from 'node:test';
import assert from 'node:assert/strict';
import { transitionJob, canPublishForVisit } from '../core/job-lifecycle.js';
import { sanitizeSettings } from '../core/settings.js';

test('feature flags use their defaults and preserve explicit boolean settings', () => {
  for (const key of ['enableAdaptiveScheduler', 'enableSpeculativeGemini']) {
    assert.equal(sanitizeSettings()[key], false);
    assert.equal(sanitizeSettings({ [key]: 'true' })[key], false);
    assert.equal(sanitizeSettings({ [key]: true })[key], true);
  }
  for (const key of ['enableVisualEnrichment', 'enableMultimodalFallback']) {
    assert.equal(sanitizeSettings()[key], true);
    assert.equal(sanitizeSettings({ [key]: false })[key], false);
    assert.equal(sanitizeSettings({ [key]: 'true' })[key], false);
  }
  assert.equal(sanitizeSettings().schedulerShadowMode, true);
  assert.equal(sanitizeSettings({ schedulerShadowMode: false }).schedulerShadowMode, false);
});

test('job terminal states survive duplicate delivery and cannot be reopened', () => {
  assert.equal(transitionJob('discovered', 'queued'), 'queued');
  assert.equal(transitionJob('queued', 'running'), 'running');
  for (const terminal of ['cancelled', 'skipped', 'completed', 'failed']) {
    assert.equal(transitionJob(terminal, terminal), terminal);
    assert.throws(() => transitionJob(terminal, 'running'));
  }
  assert.throws(() => transitionJob('running', 'skipped'));
  assert.throws(() => transitionJob('undeclared', 'undeclared'));
});

test('completed stage can persist after skip but cannot publish to another active visit', () => {
  const job = { session_id: 's', video_id: '12345678', visit_generation: 1, state: transitionJob('running', 'completed') };
  const visit = { ...job, active: true };
  assert.equal(canPublishForVisit(job, visit), true);
  for (const diff of [{ active: false }, { session_id: 'other' }, { video_id: '87654321' }, { visit_generation: 2 }]) {
    assert.equal(canPublishForVisit(job, { ...visit, ...diff }), false);
  }
});
