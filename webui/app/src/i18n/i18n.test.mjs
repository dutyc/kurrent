import { test } from 'node:test'
import assert from 'node:assert/strict'

import en from './en-US.js'
import zh from './zh-CN.js'

function leafEntries(obj, prefix = '', out = new Map()) {
  for (const [key, value] of Object.entries(obj || {})) {
    const path = prefix ? `${prefix}.${key}` : key
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      leafEntries(value, path, out)
    } else {
      out.set(path, value)
    }
  }
  return out
}

test('en-US / zh-CN 键集合完全一致', () => {
  const enKeys = new Set(leafEntries(en).keys())
  const zhKeys = new Set(leafEntries(zh).keys())
  const missingInZh = [...enKeys].filter((key) => !zhKeys.has(key)).sort()
  const missingInEn = [...zhKeys].filter((key) => !enKeys.has(key)).sort()
  assert.deepEqual(missingInZh, [], 'zh-CN is missing keys from en-US')
  assert.deepEqual(missingInEn, [], 'en-US is missing keys from zh-CN')
})

test('占位文案不包含 host.docker.internal，并说明 IPv6 方括号形式', () => {
  for (const [locale, bundle] of [['en-US', en], ['zh-CN', zh]]) {
    const entries = leafEntries(bundle)
    for (const key of ['agents.baseUrlPlaceholder', 'agents.cpUrlPlaceholder']) {
      const value = String(entries.get(key) || '')
      assert.ok(!value.includes('host.docker.internal'), `${locale} ${key} still references host.docker.internal`)
      assert.ok(value.includes('[fd00:80::2]'), `${locale} ${key} should show the bracketed IPv6 form`)
    }
  }
})
