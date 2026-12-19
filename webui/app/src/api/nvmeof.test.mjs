import test from 'node:test'
import assert from 'node:assert/strict'
import {
  normalizeNvmeofView, ownerKind, ownerWorker, resourceActions, isProtectedPort,
  namespaceList, grantList, portLinkList, operationSummary, actualHostState, adoptReady,
} from './nvmeof.js'

test('normalizeNvmeofView groups and sorts resources', () => {
  const view = normalizeNvmeofView({
    backend: 'nvmet',
    node: { reachable: true, synced: true },
    resources: {
      subsystems: [{ id: 'nqn.b', kind: 'subsystem' }, { id: 'nqn.a', kind: 'subsystem' }],
      volumes: [{ id: 'v1', kind: 'volume' }],
    },
    sessions: [{ subsystem: 'nqn.a', controller: '1' }],
  })
  assert.deepEqual(view.resources.subsystems.map((x) => x.id), ['nqn.a', 'nqn.b'])
  assert.equal(view.counts.volumes, 1)
  assert.equal(view.counts.ports, 0)
  assert.equal(view.sessions.length, 1)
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

test('resourceActions: operator writable only with canWrite and reachable', () => {
  const subsystem = { kind: 'subsystem', owner: 'operator' }
  assert.deepEqual(
    [resourceActions(subsystem, { canWrite: false, reachable: true }).remove,
     resourceActions(subsystem, { canWrite: true, reachable: false }).remove,
     resourceActions(subsystem, { canWrite: true, reachable: true }).remove],
    [false, false, true],
  )
  assert.equal(resourceActions(subsystem, { canWrite: true, reachable: true }).kick, true)
  assert.deepEqual(
    [resourceActions(subsystem, { canWrite: false, reachable: true }).kick,
     resourceActions(subsystem, { canWrite: true, reachable: false }).kick,
     resourceActions({ ...subsystem, deleted: true }, { canWrite: true, reachable: true }).kick],
    [false, false, false],
  )
})

test('resourceActions: system-owned is read-only except recovery actions', () => {
  const sub = { kind: 'subsystem', owner: 'system:worker-01' }
  const a = resourceActions(sub, { canWrite: true, reachable: true })
  assert.equal(a.remove, false)
  assert.equal(a.edit, false)
  assert.equal(a.kick, true)
  assert.equal(a.recover, true)
  assert.equal(a.readOnlyNote, 'system')
})

test('resourceActions: foreign supports adopt/discard; protected port cannot discard', () => {
  const foreign = { kind: 'subsystem', owner: 'foreign', foreign: true }
  const a = resourceActions(foreign, { canWrite: true, reachable: true })
  assert.equal(a.adopt, true)
  assert.equal(a.discard, true)
  assert.equal(a.remove, false)
  const port = { kind: 'port', owner: 'system', protected: true }
  assert.equal(isProtectedPort(port), true)
  assert.equal(resourceActions(port, { canWrite: true, reachable: true }).discard, false)
})

test('resourceActions: host credential editing only local operator hosts', () => {
  const localHost = { kind: 'host', owner: 'operator', spec: { credential_source: 'local' } }
  const workerHost = { kind: 'host', owner: 'system:w1', spec: { credential_source: 'worker:w1' } }
  assert.equal(resourceActions(localHost, { canWrite: true, reachable: true }).setCredential, true)
  assert.equal(resourceActions(workerHost, { canWrite: true, reachable: true }).setCredential, false)
  assert.equal(resourceActions({ ...localHost, deleted: true }, { canWrite: true, reachable: true }).setCredential, false)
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
  assert.equal(operationSummary({ steps: [{ status: 'ok' }, { status: 'failed' }] }), '1/2 ok, 1 failed')
})

test('adoptReady requires operator parents before adopting dependent foreign objects', () => {
  const foreignSub = { id: 'n1', kind: 'subsystem', owner: 'foreign', foreign: true }
  const foreignVol = { id: 'v1', kind: 'volume', owner: 'foreign', foreign: true }
  const foreignHost = { id: 'h1', kind: 'host', owner: 'foreign', foreign: true }
  const ns = { id: 'n1/1', kind: 'namespace', owner: 'foreign', spec: { nqn: 'n1', volume: 'v1' } }
  const grant = { id: 'n1/h1', kind: 'grant', owner: 'foreign', spec: { nqn: 'n1', hostnqn: 'h1' } }
  const link = { id: '2/n1', kind: 'port_link', owner: 'foreign', spec: { port_id: '2', nqn: 'n1' } }
  const view = { resources: { subsystems: [foreignSub], volumes: [foreignVol], hosts: [foreignHost], ports: [] } }
  assert.equal(adoptReady(view, ns), false)
  assert.equal(adoptReady(view, grant), false)
  assert.equal(adoptReady(view, link), false)
  const adopted = {
    resources: {
      subsystems: [{ ...foreignSub, owner: 'operator', foreign: false }],
      volumes: [{ ...foreignVol, owner: 'operator', foreign: false }],
      hosts: [{ ...foreignHost, owner: 'operator', foreign: false }],
      ports: [{ id: '2', kind: 'port', owner: 'operator' }],
    },
  }
  assert.equal(adoptReady(adopted, ns), true)
  assert.equal(adoptReady(adopted, grant), true)
  assert.equal(adoptReady(adopted, link), true)
})

test('adoptReady rejects missing or deleted parents and accepts the protected port', () => {
  const operatorSub = { id: 'n1', kind: 'subsystem', owner: 'operator' }
  const operatorVol = { id: 'v1', kind: 'volume', owner: 'operator' }
  const operatorHost = { id: 'h1', kind: 'host', owner: 'operator' }
  const ns = { id: 'n1/1', kind: 'namespace', owner: 'foreign', spec: { nqn: 'n1', volume: 'v1' } }
  const grant = { id: 'n1/h1', kind: 'grant', owner: 'foreign', spec: { nqn: 'n1', hostnqn: 'h1' } }
  const link = { id: '1/n1', kind: 'port_link', owner: 'foreign', spec: { port_id: '1', nqn: 'n1' } }
  const base = { resources: { subsystems: [operatorSub], volumes: [operatorVol], hosts: [operatorHost], ports: [] } }
  // missing port is not adoptable even when the subsystem is operator-owned
  assert.equal(adoptReady(base, link), false)
  const protectedPort = { id: '1', kind: 'port', owner: 'system', protected: true }
  assert.equal(adoptReady({ ...base, resources: { ...base.resources, ports: [protectedPort] } }, link), true)
  assert.equal(adoptReady({
    ...base,
    resources: { ...base.resources, ports: [{ ...protectedPort, deleted: true }] },
  }, link), false)

  for (const deleted of [
    { resources: { ...base.resources, subsystems: [{ ...operatorSub, deleted: true }] } },
    { resources: { ...base.resources, volumes: [{ ...operatorVol, deleted: true }] } },
  ]) {
    assert.equal(adoptReady(deleted, ns), false)
  }
  const deletedHost = { resources: { ...base.resources, hosts: [{ ...operatorHost, deleted: true }] } }
  assert.equal(adoptReady(deletedHost, grant), false)
  assert.equal(adoptReady(base, ns), true)
  assert.equal(adoptReady(base, grant), true)
})
