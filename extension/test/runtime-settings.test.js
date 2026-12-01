import { test } from 'node:test';
import assert from 'node:assert/strict';
import { fieldLimits } from '../debug/runtime-settings.js';

test('queue bounds and recommendations follow the draft job capacity', () => {
  const queue = { key: 'ANALYSIS_QUEUE_LIMIT', minimum: 1, maximum: 256, recommended: 32,
    min_from: 'ANALYSIS_JOB_CAPACITY' };
  assert.deepEqual(fieldLimits(queue, () => 6), { min: 6, max: 256, recommended: 48 });
  assert.deepEqual(fieldLimits(queue, () => NaN), { min: 1, max: 256, recommended: 32 });
  const capacity = { key: 'ANALYSIS_JOB_CAPACITY', minimum: 1, maximum: 16, recommended: 4,
    max_from: 'ANALYSIS_QUEUE_LIMIT' };
  assert.deepEqual(fieldLimits(capacity, () => 2), { min: 1, max: 2, recommended: 2 });
});
