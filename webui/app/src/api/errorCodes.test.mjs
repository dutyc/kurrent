import { test } from 'node:test'
import assert from 'node:assert/strict'
import { reasonLabel, agentErrorLabel } from './errorCodes.js'

const t = (key, params = {}) => (Object.keys(params).length ? `${key}:${JSON.stringify(params)}` : key)

test('reasonLabel maps stable bind codes and keeps params', () => {
  assert.equal(reasonLabel(t, { code: 'invalid_mac', reason: 'invalid mac' }), 'devices.wizard.reason.invalidMac')
  assert.equal(
    reasonLabel(t, { code: 'worker_not_found', params: { worker_id: 'w1' }, reason: 'worker not found: w1' }),
    'devices.wizard.reason.workerNotFound:{"worker":"w1"}'
  )
  assert.equal(
    reasonLabel(t, { code: 'device_already_bound', params: { worker_id: 'w2' }, reason: 'device already bound to w2' }),
    'devices.wizard.reason.deviceBound:{"worker":"w2"}'
  )
})

test('reasonLabel falls back to server reason for unknown code and handles strings', () => {
  assert.equal(reasonLabel(t, { code: 'future_code', reason: 'future reason' }), 'future reason')
  assert.equal(reasonLabel(t, 'plain'), 'plain')
  assert.equal(reasonLabel(t, null), '—')
})

test('agentErrorLabel maps agent error codes without regex matching', () => {
  assert.equal(agentErrorLabel(t, { code: 'agent_tls_error' }), 'agentLuns.errTls')
  assert.equal(agentErrorLabel(t, { code: 'agent_identity_mismatch' }), 'agentLuns.errIdentity')
  assert.equal(agentErrorLabel(t, { code: 'agent_timeout' }), 'agentLuns.errTimeout')
  assert.equal(agentErrorLabel(t, { payload: { detail: { code: 'agent_http_error' } } }), 'agentLuns.errHttp')
  assert.equal(agentErrorLabel(t, { code: 'unknown', message: 'CERTIFICATE_VERIFY_FAILED' }), 'agentLuns.errGeneric')
})
