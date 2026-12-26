import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  evidenceParts, formatAdrfam, relativeAge, relativeLabel, formatTsas, secureBootCauseKeys,
} from './bootStatus.js'

const NOW = Date.parse('2026-10-23T23:07:50+08:00')

test('相对时间与 TLS 标识格式化', () => {
  assert.deepEqual(relativeAge('2026-10-23T23:07:20+08:00', NOW), { value: 0, unit: 'minute' })
  assert.deepEqual(relativeAge('2026-10-23T21:07:50+08:00', NOW), { value: 2, unit: 'hour' })
  assert.deepEqual(relativeAge('2026-10-20T23:07:50+08:00', NOW), { value: 3, unit: 'day' })
  assert.equal(relativeAge('not-a-date', NOW), null)
  assert.equal(formatTsas('tls1.3'), 'TLS 1.3')
  assert.equal(formatTsas('plain'), 'plain')
  assert.equal(formatTsas(null), '')
  assert.equal(formatAdrfam('ipv6'), 'IPv6')
  assert.equal(formatAdrfam('IPv4'), 'IPv4')
  assert.equal(formatAdrfam(''), '')
})

test('dataPlane 证据展示地址族与数据面端口（IPv6）', () => {
  const t = (key) => key
  const check = {
    id: 'dataPlane',
    status: 'normal',
    detail: {
      total: 2,
      ready: 2,
      port: { adrfam: 'ipv6', trsvcid: '4421', tsas: 'tls1.3' },
    },
  }
  const parts = evidenceParts(check, t, 'en-US', NOW)
  assert.deepEqual(parts.map((part) => part.text), [
    'assets.evidence.agentsReady',
    'IPv6',
    'TLS 1.3',
    '4421',
  ])
})

test('report 证据从服务端时间戳计算相对年龄', () => {
  const t = (key) => key
  const check = {
    id: 'report',
    status: 'normal',
    detail: {
      mac: '52:54:00:50:00:04',
      worker: 'worker-01',
      at: '2026-10-23T21:07:50+08:00',
      last_seen: '2026-10-23T21:07:50+08:00',
    },
  }
  const parts = evidenceParts(check, t, 'zh-CN', NOW)
  assert.deepEqual(parts.map((part) => part.text), [
    '52:54:00:50:00:04',
    'worker-01',
    new Intl.RelativeTimeFormat('zh-CN', { numeric: 'auto' }).format(-2, 'hour'),
  ])
  assert.equal(relativeLabel(null, t, 'zh-CN'), null)
})

test('secureBoot 降级原因覆盖全部不一致字段', () => {
  const good = {
    manifestMatches: true,
    signerPresent: true,
    noshellMatches: true,
    portMatches: true,
    controllerMatches: true,
    caPresent: true,
    caMatches: true,
  }
  assert.deepEqual(secureBootCauseKeys(good), [])
  assert.deepEqual(secureBootCauseKeys({
    ...good,
    manifestMatches: false,
    signerPresent: false,
    noshellMatches: false,
    portMatches: false,
    controllerMatches: false,
    caMatches: false,
  }), [
    'assets.cause.secureBootManifest',
    'assets.cause.secureBootSigner',
    'assets.cause.secureBootNoshell',
    'assets.cause.secureBootPort',
    'assets.cause.secureBootController',
    'assets.cause.secureBootCaMismatch',
  ])
  assert.deepEqual(secureBootCauseKeys({ ...good, caPresent: false }), [
    'assets.cause.secureBootCa',
  ])
})

test('空态与服务证据分段仍然非空对象', () => {
  const t = (key) => key
  const unknown = evidenceParts({ id: 'workers', status: 'unknown', detail: { empty: true } }, t, 'zh-CN')
  assert.deepEqual(unknown, [{ text: 'assets.evidence.noWorkers', mono: false }])
  const service = evidenceParts({
    id: 'service',
    status: 'normal',
    detail: { total: 3, ok: 3, verified: 3, menuStatus: 'ok' },
  }, t, 'zh-CN')
  assert.ok(service.length === 2 && service.every((part) => typeof part.text === 'string' && part.text))
})
