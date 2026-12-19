import { test } from 'node:test'
import assert from 'node:assert/strict'
import { bootVarsScript, menuOptionsFromAssets } from './bootVars.js'

test('bootVarsScript 只返回服务端 ipxe 字符串', () => {
  assert.equal(bootVarsScript({ ipxe: '#!ipxe\nset x 1' }), '#!ipxe\nset x 1')
  assert.equal(bootVarsScript({ disk_nqn: 'nqn.x', base_iqn: 'iqn.y' }), '')
  assert.equal(bootVarsScript(null), '')
})

test('menuOptionsFromAssets 只消费服务端菜单选项', () => {
  assert.deepEqual(menuOptionsFromAssets({
    menu: { options: [{ value: 'config', label: 'Config' }, { value: 'shell', label: 'Shell' }] },
  }), [
    { value: 'config', label: 'Config' },
    { value: 'shell', label: 'Shell' },
  ])
  assert.deepEqual(menuOptionsFromAssets({ menu: { options: 'config,shell' } }), [])
  assert.deepEqual(menuOptionsFromAssets({ menu: { options: [{ value: '' }, null, { value: 'reboot' }] } }), [
    { value: 'reboot', label: 'reboot' },
  ])
  assert.deepEqual(menuOptionsFromAssets(null), [])
})
