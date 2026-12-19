import { test } from 'node:test'
import assert from 'node:assert/strict'
import { applyBootChecksSnapshot } from './bootChecks.js'

test('applyBootChecksSnapshot 保留服务端领域结论与检查项', () => {
  const payload = {
    observed_at: '2026-12-19T00:00:00Z',
    revision: 'abc',
    checks: [{ id: 'firmware', status: 'normal', detail: {} }],
    overall: 'normal',
    counted: 1,
    normal: 1,
    errors: {},
  }
  assert.deepEqual(applyBootChecksSnapshot(payload), payload)
  assert.equal(applyBootChecksSnapshot(null), null)
  assert.equal(applyBootChecksSnapshot({ overall: 'normal' }), null)
})
