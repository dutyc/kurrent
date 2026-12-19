// 引导链状态聚合：纯函数，输入控制面四份台账与浏览器 HEAD 探测结果，输出五项检查。
// 只回答「现在能不能引导」，不展开脚本内容与菜单项。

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

async function head(path) {
  try {
    const res = await fetch(path, { method: 'HEAD', cache: 'no-store' })
    return res.ok
  } catch {
    return null
  }
}

export async function probePaths(paths) {
  const pairs = await Promise.all(paths.map(async (path) => [path, await head(path)]))
  return Object.fromEntries(pairs)
}

export function relativeLabel(age, t, locale) {
  if (!age) return null
  if (age.value === 0) return t('assets.evidence.justNow')
  return new Intl.RelativeTimeFormat(locale, { numeric: 'auto' }).format(-age.value, age.unit)
}

export function evidenceParts(check, t, locale) {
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
    case 'report':
      if (detail.reason === 'no-report') {
        push(t('assets.evidence.noReport'))
        break
      }
      push(detail.mac, true)
      if (detail.worker) push(detail.worker)
      push(relativeLabel(detail.age, t, locale))
      break
    default:
      break
  }
  return parts
}

function unknown(detail = {}) {
  return { status: 'unknown', detail }
}

function firmwareCheck(assets) {
  if (!assets) return unknown()
  const firmware = assets.firmware || []
  if (firmware.length === 0) {
    return { status: 'blocked', detail: { declared: false } }
  }
  const firmwares = firmware.map((item) => {
    const caps = item.capabilities || []
    return {
      file: item.file,
      tag: item.tag || null,
      label: item.label || null,
      fileStatus: item.status,
      version: item.version || null,
      hostPath: item.host_path || null,
      capsPresent: caps.filter((cap) => cap.present).length,
      capsTotal: caps.length,
      capabilities: caps.map((cap) => ({
        id: cap.id,
        label: cap.label || cap.id,
        present: !!cap.present,
      })),
      missing: caps.filter((cap) => !cap.present).map((cap) => cap.label || cap.id),
    }
  })
  const first = firmwares[0]
  const detail = {
    declared: true,
    firmwares,
    file: first.file,
    fileStatus: first.fileStatus,
    version: first.version,
    hostPath: first.hostPath,
    capsPresent: first.capsPresent,
    capsTotal: first.capsTotal,
    missing: first.missing,
  }
  if (firmwares.some((it) => it.fileStatus !== 'ok' && it.fileStatus !== 'incomplete')) {
    return { status: 'blocked', detail }
  }
  if (firmwares.some((it) => it.fileStatus === 'incomplete')) {
    return { status: 'degraded', detail }
  }
  return { status: 'normal', detail }
}

function serviceCheck(assets, probes) {
  if (!assets) return unknown()
  const chain = assets.stage2 || []
  const issues = chain.filter((file) => file.status !== 'ok')
  const paths = chain.map((file) => file.path)
  const results = probes ? paths.map((path) => probes[path]) : []
  const verified = results.filter((value) => value === true || value === false).length
  const ok = results.filter((value) => value === true).length
  const unreachable = paths.filter((path) => probes?.[path] === false)
  const detail = {
    total: chain.length,
    ok,
    verified,
    issues,
    unreachable,
    menuStatus: assets.menu?.status || 'unavailable',
    menuItems: assets.menu?.items || 0,
  }
  if (chain.length === 0 || issues.length > 0) return { status: 'blocked', detail }
  if (detail.menuStatus !== 'ok') return { status: 'degraded', detail }
  if (probes === null) return { status: 'unknown', detail }
  if (unreachable.length > 0) return { status: 'blocked', detail }
  return { status: 'normal', detail }
}

function dataPlaneCheck(agents) {
  if (!agents) return unknown()
  const nvmet = agents.filter(
    (agent) => agent.enabled !== false && agent.capabilities?.backend === 'nvmet'
  )
  const down = nvmet.filter(
    (agent) => agent.health !== 'ok' || agent.capabilities?.port?.ready !== true
  )
  const ready = nvmet.length - down.length
  const sample = nvmet.find((agent) => agent.capabilities?.port)?.capabilities.port || null
  const detail = {
    total: nvmet.length,
    ready,
    port: sample ? { trsvcid: sample.trsvcid || null, tsas: sample.tsas || null } : null,
    down: down.map((agent) => ({
      id: agent.id,
      health: agent.health || null,
      hasPort: Boolean(agent.capabilities?.port),
      portReady: agent.capabilities?.port?.ready === true,
      port: agent.capabilities?.port?.trsvcid || null,
    })),
  }
  if (nvmet.length === 0) return { status: 'blocked', detail }
  if (ready === 0) return { status: 'blocked', detail }
  if (down.length > 0) return { status: 'degraded', detail }
  return { status: 'normal', detail }
}

function workerCheck(workers) {
  if (!workers) return unknown()
  if (workers.length === 0) return unknown({ empty: true, total: 0, ready: 0, notReady: [] })
  const notReady = workers.filter((worker) => worker.readiness !== 'ready')
  const ready = workers.length - notReady.length
  const detail = {
    total: workers.length,
    ready,
    notReady: notReady.map((worker) => ({
      id: worker.worker_id,
      readiness: worker.readiness || 'idle',
    })),
  }
  if (ready === 0) return { status: 'blocked', detail }
  if (notReady.length > 0) return { status: 'degraded', detail }
  return { status: 'normal', detail }
}

function reportCheck(devices, now) {
  if (!devices) return unknown({ reason: 'load-failed' })
  const reported = devices
    .map((device) => ({ device, at: Date.parse(device.last_seen) }))
    .filter((entry) => Number.isFinite(entry.at))
  if (reported.length === 0) return unknown({ reason: 'no-report' })
  reported.sort((a, b) => b.at - a.at)
  const latest = reported[0].device
  return {
    status: 'normal',
    detail: {
      mac: latest.mac,
      worker: latest.bound_worker_id || null,
      at: latest.last_seen,
      age: relativeAge(latest.last_seen, now),
    },
  }
}

function secureBootCheck(assets) {
  const secureboot = assets?.secureboot
  // 可选档：没有签名产物时不占状态板（L1 部署不要求 Secure Boot）
  if (!secureboot?.present) return null
  const detail = {
    file: secureboot.artifact || 'snponly-sb.efi',
    status: secureboot.status,
    signer: secureboot.signer || null,
    manifestMatches: secureboot.manifest_matches === true,
    portMatches: secureboot.port_matches === true,
    caPresent: secureboot.boot_ca_present === true,
    caMatches: secureboot.boot_ca_matches === true,
    port: secureboot.boot_https_port || null,
    caSha256: secureboot.boot_ca_sha256 || null,
  }
  if (secureboot.status === 'ok') return { status: 'normal', detail }
  return { status: 'degraded', detail }
}

export function buildBootChecks({
  assets = null,
  agents = null,
  workers = null,
  devices = null,
  probes = null,
  now = Date.now(),
} = {}) {
  const service = serviceCheck(assets, probes)
  const checks = [
    { id: 'firmware', ...firmwareCheck(assets) },
    { id: 'service', ...service },
    { id: 'dataPlane', ...dataPlaneCheck(agents) },
    { id: 'workers', ...workerCheck(workers) },
    { id: 'report', ...reportCheck(devices, now) },
  ]
  const secureBoot = secureBootCheck(assets)
  if (secureBoot) checks.splice(1, 0, { id: 'secureBoot', ...secureBoot })
  const counted = checks.filter((check) => check.status !== 'unknown')
  const normal = counted.filter((check) => check.status === 'normal').length
  const servicePending = Boolean(assets) && probes === null && service.status === 'unknown'
  const overall = counted.some((check) => check.status === 'blocked')
    ? 'blocked'
    : counted.some((check) => check.status === 'degraded')
      ? 'degraded'
      : servicePending
        ? 'unknown'
        : counted.length > 0
          ? 'normal'
          : 'unknown'
  return { checks, overall, counted: counted.length, normal }
}
