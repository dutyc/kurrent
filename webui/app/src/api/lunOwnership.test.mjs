import { test } from 'node:test'
import assert from 'node:assert/strict'
import { indexLunOwnership } from './lunOwnership.js'

test('indexLunOwnership maps iqn/nqn aliases and master uses from server payload', () => {
  const { bindingByIqn, boundByMaster } = indexLunOwnership({
    agent_id: 'a1b2c3d4e5f6',
    bindings: [
      {
        iqn: 'iqn.2026-12.com.hexchora:worker-01.ubuntu.tag',
        nqn: 'nqn.2026-12.com.hexchora:worker-01.ubuntu.tag',
        aliases: ['iqn.2026-12.com.hexchora:worker-01.ubuntu.tag', 'nqn.2026-12.com.hexchora:worker-01.ubuntu.tag'],
        worker_id: 'worker-01', kind: 'disk',
        os: 'ubuntu', os_version: '24.04', os_tag: 'tag', remark: 'lab',
      },
      {
        iqn: 'iqn.2026-12.com.hexchora:cd.one',
        nqn: '',
        aliases: ['iqn.2026-12.com.hexchora:cd.one'],
        worker_id: 'worker-02', kind: 'cd',
        os: '', os_version: '', os_tag: '', remark: '',
      },
    ],
    master_uses: { 'ubuntu.img': ['worker-01', 'worker-03'] },
  })
  assert.equal(bindingByIqn['nqn.2026-12.com.hexchora:worker-01.ubuntu.tag'].worker_id, 'worker-01')
  assert.equal(bindingByIqn['iqn.2026-12.com.hexchora:worker-01.ubuntu.tag'].os_version, '24.04')
  assert.equal(bindingByIqn['iqn.2026-12.com.hexchora:cd.one'].kind, 'cd')
  assert.deepEqual(boundByMaster['ubuntu.img'], ['worker-01', 'worker-03'])
})

test('indexLunOwnership tolerates empty or missing ownership', () => {
  assert.deepEqual(indexLunOwnership(null), { bindingByIqn: {}, boundByMaster: {} })
  assert.deepEqual(indexLunOwnership({ bindings: [], master_uses: {} }), { bindingByIqn: {}, boundByMaster: {} })
})
