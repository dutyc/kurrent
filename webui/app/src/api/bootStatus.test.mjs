import { test } from 'node:test'
import assert from 'node:assert/strict'

import { evidenceParts, relativeAge, relativeLabel, formatTsas } from './bootStatus.js'

const NOW = Date.parse('2026-10-23T23:07:50+08:00')

test('相对时间与 TLS 标识格式化', () => {
  assert.deepEqual(relativeAge('2026-10-23T23:07:20+08:00', NOW), { value: 0, unit: 'minute' })
  assert.deepEqual(relativeAge('2026-10-23T21:07:50+08:00', NOW), { value: 2, unit: 'hour' })
  assert.deepEqual(relativeAge('2026-10-20T23:07:50+08:00', NOW), { value: 3, unit: 'day' })
  assert.equal(relativeAge('not-a-date', NOW), null)
  assert.equal(formatTsas('tls1.3'), 'TLS 1.3')
  assert.equal(formatTsas('plain'), 'plain')
  assert.equal(formatTsas(null), '')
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
