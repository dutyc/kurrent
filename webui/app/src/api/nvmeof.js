// NVMe-oF 节点资源投影与动作权限（纯函数，便于单测）。

const KINDS = ['subsystems', 'namespaces', 'ports', 'port_links', 'hosts', 'grants', 'volumes']

export function normalizeNvmeofView(data) {
  const resources = data?.resources || {}
  const out = {
    backend: data?.backend || '',
    capabilities: data?.capabilities || {},
    node: data?.node || {},
    sessions: Array.isArray(data?.sessions) ? data.sessions : [],
    resources: {},
    counts: {},
  }
  for (const kind of KINDS) {
    const items = Array.isArray(resources[kind]) ? [...resources[kind]] : []
    items.sort((a, b) => String(a.id || '').localeCompare(String(b.id || '')))
    out.resources[kind] = items
    out.counts[kind] = items.length
  }
  return out
}

export function ownerKind(owner) {
  const value = String(owner || '')
  if (value === 'operator') return 'operator'
  if (value === 'foreign') return 'foreign'
  if (value.startsWith('system')) return 'system'
  return 'unknown'
}

export function ownerWorker(owner) {
  const value = String(owner || '')
  return value.startsWith('system:') ? value.slice('system:'.length) : ''
}

export function isProtectedPort(resource) {
  return Boolean(resource?.protected || (resource?.kind === 'port' && resource?.owner === 'system'))
}

// 每个资源的可用动作；写权限 + 归属 + 节点可达共同决定。
export function resourceActions(resource, { canWrite = false, reachable = true } = {}) {
  const kind = ownerKind(resource?.owner)
  const foreign = Boolean(resource?.foreign) || kind === 'foreign'
  const system = kind === 'system'
  const operator = kind === 'operator' && !foreign
  const writable = canWrite && reachable
  return {
    edit: writable && operator && !resource?.deleted,
    remove: writable && operator && !resource?.deleted && !isProtectedPort(resource),
    adopt: writable && foreign && !resource?.deleted,
    discard: writable && foreign && !resource?.deleted && !isProtectedPort(resource),
    kick: writable && Boolean(resource?.kind === 'subsystem') && !resource?.deleted,
    setCredential: writable && operator && !resource?.deleted && resource?.kind === 'host' &&
      (resource?.credential_source || resource?.spec?.credential_source || 'local') === 'local',
    recover: reachable && system,
    readOnlyNote: system ? 'system' : foreign ? 'foreign' : '',
  }
}


export function adoptReady(view, resource) {
  const kind = resource?.kind
  if (kind !== 'namespace' && kind !== 'grant' && kind !== 'port_link') return true
  const activeOperator = (list, id) => (view?.resources?.[list] || [])
    .some((r) => r.id === id && !r.deleted && ownerKind(r.owner) === 'operator')
  const spec = resource?.spec || {}
  if (kind === 'namespace') {
    return activeOperator('subsystems', spec.nqn) && activeOperator('volumes', spec.volume)
  }
  if (kind === 'grant') {
    return activeOperator('subsystems', spec.nqn) && activeOperator('hosts', spec.hostnqn)
  }
  if (!activeOperator('subsystems', spec.nqn)) return false
  const port = (view?.resources?.ports || []).find((r) => r.id === spec.port_id)
  if (!port || port.deleted) return false
  return isProtectedPort(port) || ownerKind(port.owner) === 'operator'
}

export function namespaceList(view, nqn) {
  return (view?.resources?.namespaces || []).filter((r) => r.spec?.nqn === nqn)
}

export function grantList(view, nqn) {
  return (view?.resources?.grants || []).filter((r) => r.spec?.nqn === nqn)
}

export function portLinkList(view, nqn) {
  return (view?.resources?.port_links || []).filter((r) => r.spec?.nqn === nqn)
}

export function subsystemActual(view, nqn) {
  const row = (view?.resources?.subsystems || []).find((r) => r.id === nqn)
  return row?.actual || null
}

export function actualHostState(view, hostnqn) {
  const host = (view?.resources?.hosts || []).find((r) => r.id === hostnqn)
  const actual = host?.actual || {}
  const grants = []
  for (const sub of view?.resources?.subsystems || []) {
    for (const h of sub.actual?.hosts || []) {
      const hn = typeof h === 'string' ? h : h.hostnqn
      if (hn === hostnqn) grants.push({
        nqn: sub.id,
        dhchap: Boolean(h?.dhchap_configured),
        tls: Boolean(h?.tls_psk_present),
      })
    }
  }
  return {
    dhchap: Boolean(actual.dhchap_configured),
    grants,
  }
}

export function operationSteps(entry) {
  return Array.isArray(entry?.steps) ? entry.steps : []
}

export function operationSummary(entry) {
  const steps = operationSteps(entry)
  if (!steps.length) return ''
  const ok = steps.filter((s) => s.status === 'ok').length
  const failed = steps.filter((s) => s.status === 'failed').length
  return `${ok}/${steps.length} ok${failed ? `, ${failed} failed` : ''}`
}

export const NVMEOF_KINDS = KINDS
