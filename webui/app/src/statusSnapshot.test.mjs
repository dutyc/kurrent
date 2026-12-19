import { test } from 'node:test'
import assert from 'node:assert/strict'

import { applyStatusSnapshot } from './statusSnapshot.js'

test('applyStatusSnapshot maps status fields to page snapshot shape', () => {
  const payload = {
    boot_assets: { firmware: [] },
    workers: [{ worker_id: 'w1' }],
    devices: [],
    agents: [],
    enrollment_window: { open: false },
    recent_operations: [{ id: 1 }],
    errors: {},
  }
  assert.deepEqual(applyStatusSnapshot(null, payload), {
    assets: payload.boot_assets,
    workers: payload.workers,
    devices: payload.devices,
    agents: payload.agents,
    window: payload.enrollment_window,
    ops: payload.recent_operations,
  })
})

test('applyStatusSnapshot keeps previous data for failed components', () => {
  const previous = {
    assets: { firmware: ['old'] },
    workers: [{ worker_id: 'w1' }],
    devices: [],
    agents: [],
    window: { open: true },
    ops: [],
  }
  const payload = {
    boot_assets: null,
    workers: [{ worker_id: 'w1' }, { worker_id: 'w2' }],
    devices: [],
    agents: null,
    enrollment_window: { open: true },
    recent_operations: null,
    errors: { boot_assets: 'missing', agents: 'timeout', recent_operations: 'db' },
  }
  const next = applyStatusSnapshot(previous, payload)
  assert.deepEqual(next.assets, previous.assets)
  assert.deepEqual(next.agents, previous.agents)
  assert.deepEqual(next.ops, previous.ops)
  assert.equal(next.workers.length, 2)
})
