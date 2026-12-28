import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  extractDetail,
  getComponentCerts,
  getWorkerBootDiagnostic,
  generateWorkerCredential,
  getWorkerConnectionStatus,
  getWorkerDiskStatus,
  batchDeleteWorkerDisks,
  batchDeleteWorkers,
  batchSetWorkerDefaultBoot,
  issueBootstrapToken,
  revokeComponentCert,
  revokeUserCert,
  getOperations,
  getAgentNvmeofOperations,
  getControlPlaneStatus,
  getBootChecks,
  createWorker,
} from './client.js'
import { deriveEncryptionPosture } from './posture.js'

// extractDetail 与 CLI detailOf（cli/api.go）同语义：[object Object] 回归的锚点。

test('字符串 detail 直用', () => {
  assert.equal(extractDetail({ detail: 'worker not found: worker-04' }), 'worker not found: worker-04')
})

test('FastAPI 422 数组映射为 "field.path: msg"', () => {
  const payload = { detail: [
    { loc: ['body', 'iqn'], msg: 'field required', type: 'missing' },
    { loc: ['body', 'size'], msg: 'must be a string', type: 'string_type' },
  ] }
  assert.equal(extractDetail(payload), 'iqn: field required; size: must be a string')
})

test('{agent, error} 契约提取 error（Agent 代理错误透传族）', () => {
  const payload = { detail: { agent: 'storage-lio-01', error: 'iqn base mismatch: ...' } }
  assert.equal(extractDetail(payload), 'iqn base mismatch: ...')
})

test('对象 detail 无字符串 error 字段 → JSON 文本', () => {
  assert.equal(
    extractDetail({ detail: { agents: [], error: 123 } }),
    '{"agents":[],"error":123}',
  )
})

test('顶层 error 键（非 detail 结构）直用', () => {
  assert.equal(extractDetail({ error: 'boom' }), 'boom')
})

test('空对象 → ""（调用侧回退到 HTTP 状态，不显示 "{}"）', () => {
  assert.equal(extractDetail({}), '')
})

test('无已知字段的响应体 → 原样 JSON', () => {
  assert.equal(extractDetail({ foo: 1 }), '{"foo":1}')
})

test('畸形输入不崩（loc 非数组 / 元素非对象 / 非对象 payload）', () => {
  assert.equal(extractDetail({ detail: [{ loc: 'body.iqn', msg: 'bad' }] }), 'bad')
  assert.equal(extractDetail({ detail: ['plain string element'] }), 'plain string element')
  assert.equal(extractDetail(null), '')
  assert.equal(extractDetail('oops'), '')
})

test('generateWorkerCredential：POST /workers/<id>/credential/generate，不在本地生成', async () => {
  const calls = await captureRequest(() => generateWorkerCredential('worker 01'))
  assert.equal(calls[0].url, '/api/cp/workers/worker%2001/credential/generate')
  assert.equal(calls[0].options.method, 'POST')
  assert.equal(calls[0].options.body, undefined)
})

// 引导加密姿态（段 2.5）：结论只认 /boot-vars 投影，port/credential 仅用于归因。
// 变异验证锚点——把结论来源改成「只看 credentialExists」或「只看 port.ready」时，
// 对应「端口未就绪」/「无密钥」两例必须变红，证明测试在测投影这个 oracle。

const NVME_DISK = { hasNvmeofDisk: true, backend: 'nvmet' }
const TLS_PORT_OK = { trsvcid: '4421', tsas: 'tls1.3', ready: true }
const TLS_PORT_DOWN = { trsvcid: '4421', tsas: 'tls1.3', ready: false }
const PROJECTION_ON = { nvmeof_tls_psk_configured: true, nvmeof_tls_port: '4421', nvmeof_tls_psk: '<redacted>' }

test('加密生效：投影含两键（与 port/credential 状态无关的唯一下结论来源）', () => {
  assert.deepEqual(
    deriveEncryptionPosture({
      ...NVME_DISK,
      port: TLS_PORT_OK,
      credentialExists: true,
      bootVars: PROJECTION_ON,
    }),
    { state: 'encrypted', reason: null },
  )
})

test('将拒绝引导·端口未就绪：投影为空 + port.ready=false（即使有密钥）', () => {
  assert.deepEqual(
    deriveEncryptionPosture({
      ...NVME_DISK,
      port: TLS_PORT_DOWN,
      credentialExists: true,
      bootVars: {},
    }),
    { state: 'refused', reason: 'port_not_ready' },
  )
})

test('将拒绝引导·无密钥：投影为空 + 端口就绪但 credentialExists=false', () => {
  assert.deepEqual(
    deriveEncryptionPosture({
      ...NVME_DISK,
      port: TLS_PORT_OK,
      credentialExists: false,
      bootVars: {},
    }),
    { state: 'refused', reason: 'no_credential' },
  )
})

test('不适用：非 nvmet 后端（stgt/lio 走 iSCSI）', () => {
  assert.deepEqual(
    deriveEncryptionPosture({
      hasNvmeofDisk: true,
      backend: 'lio',
      port: null,
      credentialExists: true,
      bootVars: { base_iqn: 'iqn.2024-01.local' },
    }),
    { state: 'n/a', reason: null },
  )
})

test('不适用：该 Worker 无 NVMe-oF 盘（hasNvmeofDisk=false）', () => {
  assert.deepEqual(
    deriveEncryptionPosture({ hasNvmeofDisk: false, backend: undefined, bootVars: {} }),
    { state: 'n/a', reason: null },
  )
})

test('归因不越权：两端布尔都满足却投影为空 → 如实报 projection_empty，不编造原因', () => {
  assert.deepEqual(
    deriveEncryptionPosture({
      ...NVME_DISK,
      port: TLS_PORT_OK,
      credentialExists: true,
      bootVars: {},
    }),
    { state: 'refused', reason: 'projection_empty' },
  )
})

test('不可用：投影未取回（null）不得伪装成「加密未生效」', () => {
  assert.deepEqual(
    deriveEncryptionPosture({
      ...NVME_DISK,
      port: TLS_PORT_OK,
      credentialExists: true,
      bootVars: null,
    }),
    { state: 'unavailable', reason: null },
  )
})

test('诊断拒绝原因：no_credential 归因为无认证密钥，不落入 projection_empty', () => {
  assert.deepEqual(
    deriveEncryptionPosture({
      ...NVME_DISK,
      port: TLS_PORT_OK,
      credentialExists: true,
      bootVars: { available: false, denial_reason: 'no_credential' },
    }),
    { state: 'refused', reason: 'no_credential' },
  )
})

test('诊断拒绝原因：backend/resources 未就绪归因为不可用，不编造投影为空', () => {
  for (const denial_reason of ['backend_unavailable', 'system_resources_unavailable', 'agent_unavailable']) {
    assert.deepEqual(
      deriveEncryptionPosture({
        ...NVME_DISK,
        port: TLS_PORT_OK,
        credentialExists: true,
        bootVars: { available: false, denial_reason },
      }),
      { state: 'unavailable', reason: null },
    )
  }
})

test('诊断拒绝原因：数据面地址或地址族错误归因为拒绝引导', () => {
  for (const denial_reason of ['invalid_storager_ip', 'data_plane_family_mismatch']) {
    assert.deepEqual(
      deriveEncryptionPosture({
        ...NVME_DISK,
        port: TLS_PORT_OK,
        credentialExists: true,
        bootVars: { available: false, denial_reason },
      }),
      { state: 'refused', reason: denial_reason },
    )
  }
})

test('不可用：节点后端未知（未登记 / 能力未取回）', () => {
  assert.deepEqual(
    deriveEncryptionPosture({
      hasNvmeofDisk: true,
      backend: undefined,
      port: undefined,
      credentialExists: true,
      bootVars: {},
    }),
    { state: 'unavailable', reason: null },
  )
})

test('不可用：凭据请求失败（credentialExists=undefined）不得归因为投影为空', () => {
  assert.deepEqual(
    deriveEncryptionPosture({
      ...NVME_DISK,
      port: TLS_PORT_OK,
      credentialExists: undefined,
      bootVars: {},
    }),
    { state: 'unavailable', reason: null },
  )
})

test('加密结论兼容旧投影字段但优先诊断布尔标志', () => {
  assert.deepEqual(
    deriveEncryptionPosture({
      ...NVME_DISK,
      port: TLS_PORT_OK,
      credentialExists: undefined,
      bootVars: { nvmeof_tls_psk_configured: true, nvmeof_tls_port: '4421' },
    }),
    { state: 'encrypted', reason: null },
  )
})

// 证书台账请求形状：吊销走 DELETE + reason 查询参数；列表不误用写方法。

async function captureRequest(fn) {
  const calls = []
  const original = globalThis.fetch
  globalThis.fetch = async (url, options) => {
    calls.push({ url, options })
    return { ok: true, json: async () => [] }
  }
  try {
    await fn()
  } finally {
    globalThis.fetch = original
  }
  return calls
}

test('revokeUserCert：DELETE /pki/users/<cn>?reason=...', async () => {
  const calls = await captureRequest(() => revokeUserCert('alice', 'key_compromise'))
  assert.equal(calls[0].options.method, 'DELETE')
  assert.equal(calls[0].url, '/api/cp/pki/users/alice?reason=key_compromise')
})

test('revokeComponentCert：节点 ID 编码后走 DELETE + reason', async () => {
  const calls = await captureRequest(() => revokeComponentCert('node a/b', 'superseded'))
  assert.equal(calls[0].options.method, 'DELETE')
  assert.equal(calls[0].url, '/api/cp/pki/components/node%20a%2Fb?reason=superseded')
})

test('revokeComponentCert：传 serial 时按单张证书记录吊销', async () => {
  const calls = await captureRequest(() => revokeComponentCert('node-01', 'key_compromise', '0a1b'))
  assert.equal(calls[0].options.method, 'DELETE')
  assert.equal(
    calls[0].url,
    '/api/cp/pki/components/node-01?reason=key_compromise&serial=0a1b',
  )
})

test('getOperations：before 透传到查询串', async () => {
  const calls = await captureRequest(() =>
    getOperations(0, 50, null, 'desc', { status: 'failed' }, 120))
  assert.equal(calls[0].url, '/api/cp/operations?since=0&limit=50&order=desc&before=120&status=failed')
})

test('getAgentNvmeofOperations：筛选与 q 透传到查询串', async () => {
  const calls = await captureRequest(() =>
    getAgentNvmeofOperations('a1b2c3d4e5f6', {
      status: 'failed', resource_kind: 'volume', q: 'needle', order: 'desc', limit: 200,
    }))
  assert.equal(
    calls[0].url,
    '/api/cp/agents/a1b2c3d4e5f6/nvmeof/operations?status=failed&resource_kind=volume&q=needle&order=desc&limit=200',
  )
})

test('getControlPlaneStatus：发送 If-None-Match 并处理 304', async () => {
  const calls = []
  const originalFetch = globalThis.fetch
  globalThis.fetch = async (url, options) => {
    calls.push({ url, options })
    if (calls.length === 1) {
      return {
        ok: true,
        status: 200,
        headers: { get: (name) => (name.toLowerCase() === 'etag' ? '"rev-1"' : null) },
        json: async () => ({ revision: 'rev-1', workers: [] }),
      }
    }
    return {
      ok: false,
      status: 304,
      headers: { get: (name) => (name.toLowerCase() === 'etag' ? '"rev-1"' : null) },
    }
  }
  try {
    const first = await getControlPlaneStatus()
    assert.equal(first.notModified, false)
    assert.equal(first.etag, '"rev-1"')
    assert.deepEqual(first.data, { revision: 'rev-1', workers: [] })
    assert.equal(calls[0].url, '/api/cp/status')
    assert.equal(calls[0].options.cache, 'no-store')

    const second = await getControlPlaneStatus({ etag: first.etag })
    assert.equal(second.notModified, true)
    assert.equal(second.data, null)
    assert.equal(second.etag, '"rev-1"')
    assert.equal(calls[1].options.headers['If-None-Match'], '"rev-1"')
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('getBootChecks：发送 If-None-Match 并处理 304', async () => {
  const calls = []
  const originalFetch = globalThis.fetch
  globalThis.fetch = async (url, options) => {
    calls.push({ url, options })
    if (calls.length === 1) {
      return {
        ok: true,
        status: 200,
        headers: { get: (name) => (name.toLowerCase() === 'etag' ? '"boot-1"' : null) },
        json: async () => ({ revision: 'boot-1', checks: [], overall: 'unknown' }),
      }
    }
    return {
      ok: false,
      status: 304,
      headers: { get: (name) => (name.toLowerCase() === 'etag' ? '"boot-1"' : null) },
    }
  }
  try {
    const first = await getBootChecks()
    assert.equal(first.notModified, false)
    assert.equal(first.etag, '"boot-1"')
    assert.equal(calls[0].url, '/api/cp/boot-checks')
    assert.equal(calls[0].options.cache, 'no-store')

    const second = await getBootChecks({ etag: first.etag })
    assert.equal(second.notModified, true)
    assert.equal(second.data, null)
    assert.equal(second.etag, '"boot-1"')
    assert.equal(calls[1].options.headers['If-None-Match'], '"boot-1"')
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('getWorkerConnectionStatus：发送 If-None-Match 并处理 304', async () => {
  const calls = []
  const originalFetch = globalThis.fetch
  globalThis.fetch = async (url, options) => {
    calls.push({ url, options })
    if (calls.length === 1) {
      return {
        ok: true,
        status: 200,
        headers: { get: (name) => (name.toLowerCase() === 'etag' ? '"conn-1"' : null) },
        json: async () => ({
          revision: 'conn-1',
          summary: { total: 1, online: 1, offline: 0, unknown: 0, unconfigured: 0 },
          workers: [{ worker_id: 'a1b2c3d4e5f6', state: 'online' }],
        }),
      }
    }
    return {
      ok: false,
      status: 304,
      headers: { get: (name) => (name.toLowerCase() === 'etag' ? '"conn-1"' : null) },
    }
  }
  try {
    const first = await getWorkerConnectionStatus()
    assert.equal(first.notModified, false)
    assert.equal(first.etag, '"conn-1"')
    assert.equal(first.data.summary.online, 1)
    assert.equal(calls[0].url, '/api/cp/workers/connection-status')
    assert.equal(calls[0].options.cache, 'no-store')

    const second = await getWorkerConnectionStatus({ etag: first.etag })
    assert.equal(second.notModified, true)
    assert.equal(second.data, null)
    assert.equal(second.etag, '"conn-1"')
    assert.equal(calls[1].options.headers['If-None-Match'], '"conn-1"')
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('结构化错误 detail 保留 code/params 与人类可读 error', async () => {
  const originalFetch = globalThis.fetch
  globalThis.fetch = async () => ({
    ok: false,
    status: 409,
    statusText: 'Conflict',
    json: async () => ({
      detail: {
        error: 'device not in pool, register first: aa:bb:cc:dd:ee:ff',
        code: 'device_not_registered',
        params: { mac: 'aa:bb:cc:dd:ee:ff' },
      },
    }),
  })
  try {
    await assert.rejects(
      () => createWorker({ hostname: 'node-01' }),
      (err) => {
        assert.equal(err.status, 409)
        assert.equal(err.message, 'device not in pool, register first: aa:bb:cc:dd:ee:ff')
        assert.equal(err.code, 'device_not_registered')
        assert.deepEqual(err.params, { mac: 'aa:bb:cc:dd:ee:ff' })
        return true
      }
    )
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('getComponentCerts：GET /pki/components', async () => {
  const calls = await captureRequest(() => getComponentCerts())
  assert.equal(calls[0].options.method, 'GET')
  assert.equal(calls[0].url, '/api/cp/pki/components')
})

test('getWorkerBootDiagnostic：GET /workers/<id>/boot-diagnostic', async () => {
  const calls = await captureRequest(() => getWorkerBootDiagnostic('worker 01'))
  assert.equal(calls[0].options.method, 'GET')
  assert.equal(calls[0].url, '/api/cp/workers/worker%2001/boot-diagnostic')
})

test('issueBootstrapToken：省略 agent_id 时由控制面分配，显式传入用于恢复已有身份', async () => {
  let calls = await captureRequest(() => issueBootstrapToken())
  assert.equal(calls[0].options.method, 'POST')
  assert.equal(calls[0].url, '/api/cp/pki/tokens')
  assert.deepEqual(JSON.parse(calls[0].options.body), { usage: 'bootstrap' })

  calls = await captureRequest(() => issueBootstrapToken('7f3a9c2b10de'))
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    usage: 'bootstrap',
    agent_id: '7f3a9c2b10de',
  })
})

test('getWorkerDiskStatus：GET /workers/<id>/disks/status（id 编码）', async () => {
  const calls = await captureRequest(() => getWorkerDiskStatus('worker 1'))
  assert.equal(calls[0].options.method, 'GET')
  assert.equal(calls[0].url, '/api/cp/workers/worker%201/disks/status')
})

test('batchDeleteWorkerDisks：POST /workers/luns/disk/batch-delete', async () => {
  const calls = await captureRequest(() => batchDeleteWorkerDisks({ workers: ['w1'], delete_file: true }))
  assert.equal(calls[0].options.method, 'POST')
  assert.equal(calls[0].url, '/api/cp/workers/luns/disk/batch-delete')
  assert.deepEqual(JSON.parse(calls[0].options.body), { workers: ['w1'], delete_file: true })
})

test('batchDeleteWorkers：默认不清理缺失挂载且不删盘', async () => {
  const calls = await captureRequest(() => batchDeleteWorkers(['w1']))
  assert.equal(calls[0].options.method, 'POST')
  assert.equal(calls[0].url, '/api/cp/workers/delete/batch')
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    worker_ids: ['w1'],
    delete_disk: false,
    ignore_missing_target: false,
  })
})

test('batchDeleteWorkers：显式选项透传', async () => {
  const calls = await captureRequest(() => batchDeleteWorkers(['w1', 'w2'], true, true))
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    worker_ids: ['w1', 'w2'],
    delete_disk: true,
    ignore_missing_target: true,
  })
})

test('batchSetWorkerDefaultBoot：PUT /workers/default-disk/batch', async () => {
  const calls = await captureRequest(() => batchSetWorkerDefaultBoot({ workers: ['w1'], os: 'ubuntu' }))
  assert.equal(calls[0].options.method, 'PUT')
  assert.equal(calls[0].url, '/api/cp/workers/default-disk/batch')
  assert.deepEqual(JSON.parse(calls[0].options.body), { workers: ['w1'], os: 'ubuntu' })
})
