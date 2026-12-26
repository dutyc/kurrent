import { test } from 'node:test'
import assert from 'node:assert/strict'
import { formatDataPlanePort } from './statusLabels.js'

test('formatDataPlanePort includes address family and listen address', () => {
  assert.equal(
    formatDataPlanePort({ adrfam: 'ipv6', traddr: '::', trsvcid: '4421', tsas: 'tls1.3' }),
    'IPv6 :: · 4421 · TLS 1.3',
  )
  assert.equal(
    formatDataPlanePort({ adrfam: 'ipv4', traddr: '0.0.0.0', trsvcid: '4421', tsas: 'tls1.3' }),
    'IPv4 0.0.0.0 · 4421 · TLS 1.3',
  )
  assert.equal(formatDataPlanePort(null), '')
  assert.equal(formatDataPlanePort({ trsvcid: '4421', tsas: 'tls1.3' }), '4421 · TLS 1.3')
})
