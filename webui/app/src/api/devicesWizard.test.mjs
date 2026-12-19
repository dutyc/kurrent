import { test } from 'node:test'
import assert from 'node:assert/strict'

import { createWizardRequestGuard, emptyWizardPreview, switchedWizardMode } from './devicesWizard.js'

test('emptyWizardPreview clears every preview and allocation snapshot', () => {
  assert.deepEqual(emptyWizardPreview(), {
    preview: null,
    manifestPairs: null,
    pendingAlloc: null,
    result: null,
    wizardError: null,
  })
})

test('switchedWizardMode changes mode and discards snapshots from the previous mode', () => {
  assert.deepEqual(switchedWizardMode('manifest'), {
    wizardMode: 'manifest',
    preview: null,
    manifestPairs: null,
    pendingAlloc: null,
    result: null,
    wizardError: null,
  })
  assert.deepEqual(switchedWizardMode('graphical'), {
    wizardMode: 'graphical',
    preview: null,
    manifestPairs: null,
    pendingAlloc: null,
    result: null,
    wizardError: null,
  })
})

test('createWizardRequestGuard invalidates stale async responses', () => {
  const guard = createWizardRequestGuard()
  const first = guard.begin()
  assert.equal(guard.isCurrent(first), true)
  const second = guard.begin()
  assert.equal(guard.isCurrent(first), false)
  assert.equal(guard.isCurrent(second), true)
  const invalidated = guard.begin()
  const afterReset = guard.begin()
  assert.equal(guard.isCurrent(invalidated), false)
  assert.equal(guard.isCurrent(afterReset), true)
})
