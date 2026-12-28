import test from 'node:test'
import assert from 'node:assert/strict'
import {
  normalizeNvmeofView, ownerKind, ownerWorker, canAction, blockedReason,
  namespaceList, grantList, portLinkList, operationSummary, actualHostState,
} from './nvmeof.js'

test('normalizeNvmeofView groups and sorts resources', () => {
  const view = normalizeNvmeofView({
    backend: 'nvmet',
    node: { reachable: true, synced: true },
    permissions: { can_write: true },
    resources: {
      subsystems: [{ id: 'nqn.b', kind: 'subsystem' }, { id: 'nqn.a', kind: 'subsystem' }],
      volumes: [{ id: 'v1', kind: 'volume' }],
    },
    sessions: [{ subsystem: 'nqn.a', controller: '1' }],
  })
  assert.deepEqual(view.resources.subsystems.map((x) => x.id), ['nqn.a', 'nqn.b'])
  assert.equal(view.permissions.can_write, true)
  assert.equal(view.counts.volumes, 1)
  assert.equal(view.counts.ports, 0)
  assert.equal(view.sessions.length, 1)
})

test('normalizeNvmeofView consumes server action projection without client rules', () => {
  const view = normalizeNvmeofView({
    permissions: { can_write: false },
    resources: {
      subsystems: [{
        id: 'nqn.a', kind: 'subsystem', owner: 'operator',
        allowed_actions: [],
        blocked_actions: { remove: 'not_admin', kick: 'not_admin' },
      }],
    },
  })
  assert.equal(view.permissions.can_write, false)
  const sub = view.resources.subsystems[0]
  assert.equal(canAction(sub, 'remove'), false)
  assert.equal(canAction(sub, 'kick'), false)
  assert.equal(blockedReason(sub, 'remove'), 'not_admin')
})

test('canAction follows allowed_actions for foreign adopt/discard and host credential', () => {
  const foreign = { kind: 'subsystem', owner: 'foreign', allowed_actions: ['adopt', 'discard'], blocked_actions: { remove: 'not_managed', kick: 'not_admin', set_credential: 'not_host' } }
  assert.equal(canAction(foreign, 'adopt'), true)
  assert.equal(canAction(foreign, 'discard'), true)
  assert.equal(canAction(foreign, 'remove'), false)
  assert.equal(blockedReason(foreign, 'remove'), 'not_managed')
  const host = { kind: 'host', owner: 'operator', allowed_actions: ['remove', 'set_credential'], blocked_actions: {} }
  assert.equal(canAction(host, 'set_credential'), true)
  const workerHost = { kind: 'host', owner: 'system:worker-01', allowed_actions: ['kick'], blocked_actions: { set_credential: 'credential_managed_by_worker' } }
  assert.equal(canAction(workerHost, 'set_credential'), false)
  assert.equal(blockedReason(workerHost, 'set_credential'), 'credential_managed_by_worker')
})

test('ownerKind and ownerWorker classify ownership', () => {
  assert.equal(ownerKind('operator'), 'operator')
  assert.equal(ownerKind('foreign'), 'foreign')
  assert.equal(ownerKind('system:worker-01'), 'system')
  assert.equal(ownerKind('system'), 'system')
  assert.equal(ownerKind(''), 'unknown')
  assert.equal(ownerKind(undefined), 'unknown')
  assert.equal(ownerKind('something-else'), 'unknown')
  assert.equal(ownerWorker('system:worker-01'), 'worker-01')
  assert.equal(ownerWorker('operator'), '')
})

test('relation filters and operation summary', () => {
  const view = normalizeNvmeofView({
    resources: {
      namespaces: [{ id: 'n/1', spec: { nqn: 'n', nsid: 1 } }, { id: 'm/1', spec: { nqn: 'm', nsid: 1 } }],
      grants: [{ id: 'n/h', spec: { nqn: 'n', hostnqn: 'h' } }],
      port_links: [{ id: '1/n', spec: { port_id: '1', nqn: 'n' } }],
      subsystems: [{ id: 'n', actual: { hosts: [{ hostnqn: 'h', dhchap_configured: true, tls_psk_present: false }] } }],
      hosts: [{ id: 'h', actual: { dhchap_configured: true } }],
    },
  })
  assert.equal(namespaceList(view, 'n').length, 1)
  assert.equal(grantList(view, 'n').length, 1)
  assert.equal(portLinkList(view, 'n').length, 1)
  const state = actualHostState(view, 'h')
  assert.equal(state.dhchap, true)
  assert.equal(state.grants[0].tls, false)
  assert.deepEqual(operationSummary({ steps: [{ status: 'ok' }, { status: 'failed' }] }), {
    ok: 1,
    failed: 1,
    total: 2,
  })
  assert.equal(operationSummary({}), null)
})
