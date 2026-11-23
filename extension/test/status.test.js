import { test } from 'node:test';
import assert from 'node:assert/strict';
import { deriveStatus, TERMINAL_STATUSES } from '../core/status.js';

test('processing outcomes remain distinct and terminal', () => {
  for (const status of ['completed', 'partial', 'no_checkable_claims']) {
    assert.equal(deriveStatus({ analysis: { status } }), status);
    assert.ok(TERMINAL_STATUSES.has(status));
  }
  assert.equal(deriveStatus({ analysis: { status: 'failed' } }), 'analysis_failed');
});
