// NVMe-oF 节点资源投影与动作权限（纯函数，便于单测）。

const KINDS = ['subsystems', 'namespaces', 'ports', 'port_links', 'hosts', 'grants', 'volumes']

export function normalizeNvmeofView(data) {
  const resources = data?.resources || {}
  const out = {
    backend: data?.backend || '',
    capabilities: data?.capabilities || {},
    node: data?.node || {},
    permissions: { can_write: data?.permissions?.can_write === true },
    sessions: Array.isArray(data?.sessions) ? data.sessions : [],
    resources: {},
    counts: {},
  }
  for (const kind of KINDS) {
    const items = Array.isArray(resources[kind])
      ? resources[kind].map((item) => ({
        ...item,
        allowed_actions: Array.isArray(item?.allowed_actions) ? item.allowed_actions : [],
        blocked_actions: item?.blocked_actions && typeof item.blocked_actions === 'object'
          ? item.blocked_actions : {},
      }))
      : []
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

export function canAction(resource, action) {
  return Array.isArray(resource?.allowed_actions) && resource.allowed_actions.includes(action)
}

export function blockedReason(resource, action) {
  return resource?.blocked_actions?.[action] || ''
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
