import { formatAdrfam, formatTsas } from './api/bootStatus.js'

export function statusLabel(t, value) {
  if (!value) return '—'
  const key = `common.status.${value}`
  const label = t(key)
  return label === key ? String(value) : label
}

export function readinessLabel(t, value) {
  const v = value || 'idle'
  const key = `common.readiness.${v}`
  const label = t(key)
  return label === key ? v : label
}

export function agentHealthLabel(t, value) {
  if (!value) return t('agents.health.unknown')
  const key = `agents.health.${value}`
  const label = t(key)
  return label === key ? String(value) : label
}

export function formatDataPlanePort(port) {
  if (!port) return ''
  const family = formatAdrfam(port.adrfam)
  const endpoint = family && port.traddr ? `${family} ${port.traddr}` : ''
  return [endpoint, port.trsvcid, formatTsas(port.tsas)].filter(Boolean).join(' · ')
}
