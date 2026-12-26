// 引导链展示 helper：相对时间、TLS 标识与证据分段。
// 领域判定由控制面 GET /boot-checks 给出，前端不做状态聚合或路径探测。

const MINUTE = 60_000
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR

export function relativeAge(iso, now = Date.now()) {
  const at = Date.parse(iso)
  if (!Number.isFinite(at)) return null
  const diff = Math.max(0, now - at)
  if (diff < MINUTE) return { value: 0, unit: 'minute' }
  if (diff < HOUR) return { value: Math.round(diff / MINUTE), unit: 'minute' }
  if (diff < DAY) return { value: Math.round(diff / HOUR), unit: 'hour' }
  return { value: Math.round(diff / DAY), unit: 'day' }
}

export function formatTsas(value) {
  if (!value) return ''
  const match = /^tls\s*(\d+(?:\.\d+)?)$/i.exec(String(value))
  return match ? `TLS ${match[1]}` : String(value)
}

export function formatAdrfam(value) {
  const raw = String(value || '').trim().toLowerCase()
  if (raw === 'ipv6') return 'IPv6'
  if (raw === 'ipv4') return 'IPv4'
  return String(value || '')
}

export function relativeLabel(age, t, locale) {
  if (!age) return null
  if (age.value === 0) return t('assets.evidence.justNow')
  return new Intl.RelativeTimeFormat(locale, { numeric: 'auto' }).format(-age.value, age.unit)
}

export function secureBootCauseKeys(detail) {
  const value = detail || {}
  const keys = []
  if (!value.manifestMatches) keys.push('assets.cause.secureBootManifest')
  if (!value.signerPresent) keys.push('assets.cause.secureBootSigner')
  if (!value.noshellMatches) keys.push('assets.cause.secureBootNoshell')
  if (!value.portMatches) keys.push('assets.cause.secureBootPort')
  if (!value.controllerMatches) keys.push('assets.cause.secureBootController')
  if (!value.caPresent) keys.push('assets.cause.secureBootCa')
  else if (!value.caMatches) keys.push('assets.cause.secureBootCaMismatch')
  return keys
}

export function evidenceParts(check, t, locale, now = Date.now()) {
  const detail = check.detail || {}
  const parts = []
  const push = (text, mono = false) => {
    if (text === undefined || text === null || text === '') return
    parts.push({ text: String(text), mono })
  }

  if (check.status === 'unknown') {
    if (check.id === 'workers' && detail.empty) push(t('assets.evidence.noWorkers'))
    else if (check.id === 'report' && detail.reason === 'no-report') {
      push(t('assets.evidence.noReport'))
    } else push(t('assets.evidence.unknown'))
    return parts
  }

  switch (check.id) {
    case 'firmware': {
      if (!detail.declared) {
        push(t('assets.evidence.firmwareUndeclared'))
        break
      }
      const items = detail.firmwares?.length
        ? detail.firmwares
        : [{ file: detail.file, capsPresent: detail.capsPresent, capsTotal: detail.capsTotal }]
      const summary = items
        .filter((it) => it.file)
        .map((it) => (it.capsTotal ? `${it.file} (${it.capsPresent}/${it.capsTotal})` : it.file))
        .join(' · ')
      push(summary, true)
      if (detail.version) push(`iPXE ${detail.version}`)
      break
    }
    case 'service':
      if (detail.total) {
        push(
          detail.verified
            ? t('assets.evidence.retrieved', { ok: detail.ok, total: detail.total })
            : t('assets.evidence.retrievedUnverified')
        )
      }
      push(
        detail.menuStatus === 'ok'
          ? t('assets.evidence.menuOk')
          : t('assets.evidence.menuUnavailable')
      )
      break
    case 'dataPlane':
      if (!detail.total) {
        push(t('assets.evidence.noAgents'))
        break
      }
      push(t('assets.evidence.agentsReady', { ready: detail.ready, total: detail.total }))
      if (detail.port?.adrfam) push(formatAdrfam(detail.port.adrfam))
      if (detail.port?.tsas) push(formatTsas(detail.port.tsas))
      if (detail.port?.trsvcid) push(detail.port.trsvcid, true)
      break
    case 'workers':
      if (!detail.total) push(t('assets.evidence.noWorkers'))
      else push(t('assets.evidence.workersReady', { ready: detail.ready, total: detail.total }))
      break
    case 'secureBoot':
      push(detail.file, true)
      if (detail.port) push(`TLS ${detail.port}`)
      if (detail.signer) push(detail.signer)
      break
    case 'report': {
      if (detail.reason === 'no-report') {
        push(t('assets.evidence.noReport'))
        break
      }
      push(detail.mac, true)
      if (detail.worker) push(detail.worker)
      const at = detail.at || detail.last_seen
      push(relativeLabel(at ? relativeAge(at, now) : null, t, locale))
      break
    }
    default:
      break
  }
  return parts
}
