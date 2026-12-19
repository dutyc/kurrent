// 证书台账分组：接口按序列号返回证书，页面按身份聚合。
// 节点按 agent_id 分组，每种证书（agent / nvmet-host）优先取最新有效证书作为当前身份；
// 有效证书全部失效时才展示最新一张用于呈现吊销/过期原因。
// 用户按 CN 分组，同样优先取最新有效证书（users 域每类只有一个证书种类）。

const parseTs = (ts) => {
  const time = Date.parse(ts || '')
  return Number.isFinite(time) ? time : null
}

export function certState(cert, now = Date.now()) {
  if (cert.revoked_at) return 'revoked'
  if (typeof cert.expired === 'boolean') return cert.expired ? 'expired' : 'ok'
  const expires = parseTs(cert.expires_at)
  return expires !== null && expires <= now ? 'expired' : 'ok'
}

function latest(certs) {
  return certs.reduce((best, cert) => {
    if (!best) return cert
    const a = parseTs(cert.created_at) ?? 0
    const b = parseTs(best.created_at) ?? 0
    if (a !== b) return a > b ? cert : best
    return String(cert.serial) > String(best.serial) ? cert : best
  }, null)
}

function currentCert(certs, now) {
  const active = certs.filter((cert) => certState(cert, now) === 'ok')
  return latest(active.length > 0 ? active : certs)
}

function revocableSerials(certs) {
  return certs.filter((cert) => !cert.revoked_at).map((cert) => cert.serial)
}

function summarize(certs, now) {
  const states = certs.map((cert) => certState(cert, now))
  const activeCount = states.filter((state) => state === 'ok').length
  let status = 'ok'
  if (activeCount === 0) {
    status = states.includes('revoked') ? 'revoked' : 'expired'
  } else if (activeCount < certs.length) {
    status = 'partial'
  }
  const active = certs.filter((_, index) => states[index] === 'ok')
  const pool = active.length > 0 ? active : certs
  const expiry = pool.reduce((best, cert) => {
    const time = parseTs(cert.expires_at)
    if (time === null) return best
    return !best || time > best.time ? { time, ts: cert.expires_at } : best
  }, null)
  const revoked = certs.find((cert) => cert.revoked_at)
  return {
    status,
    activeCount,
    total: certs.length,
    activeKinds: [...new Set(active.map((cert) => cert.kind).filter(Boolean))],
    expiresAt: expiry ? expiry.ts : '',
    reason: revoked ? revoked.reason || '' : '',
  }
}

const byName = (a, b) => a.localeCompare(b)

export function groupUserCerts(entries, now = Date.now()) {
  const groups = new Map()
  for (const cert of entries || []) {
    const cn = cert.cn || ''
    if (!groups.has(cn)) groups.set(cn, { cn, groups: [], certs: [] })
    const group = groups.get(cn)
    group.certs.push(cert)
    if (Array.isArray(cert.groups)) group.groups = cert.groups
  }
  return [...groups.values()]
    .map((group) => {
      const current = currentCert(group.certs, now)
      return {
        cn: group.cn,
        groups: group.groups,
        certs: [current],
        serials: revocableSerials(group.certs),
        ...summarize([current], now),
      }
    })
    .sort((a, b) => byName(a.cn, b.cn))
}

export function groupComponentCerts(entries, now = Date.now()) {
  // 每台节点有两类组件（agent / nvmet-host），各自持有 client + serving 两张证书；
  // CN 前缀区分组件，按 (CN, kind) 取最新有效证书（全部失效时取最新一张），
  // 共 2~4 张当前证书。
  const groups = new Map()
  for (const cert of entries || []) {
    const agentId = cert.agent_id || cert.cn || ''
    if (!groups.has(agentId)) groups.set(agentId, { agentId, byKey: new Map(), all: [] })
    const group = groups.get(agentId)
    group.all.push(cert)
    const key = `${cert.cn || ''}|${cert.kind || 'unknown'}`
    if (!group.byKey.has(key)) group.byKey.set(key, [])
    group.byKey.get(key).push(cert)
  }
  return [...groups.values()]
    .map((group) => {
      const certs = [...group.byKey.values()].map((list) => currentCert(list, now))
      const entries = [...group.all].sort((a, b) =>
        String(a.cn || '').localeCompare(String(b.cn || '')) ||
        String(a.kind || '').localeCompare(String(b.kind || '')) ||
        String(b.created_at || '').localeCompare(String(a.created_at || ''))
      )
      return {
        agentId: group.agentId,
        kinds: [...new Set(certs.map((cert) => cert.kind).filter(Boolean))].sort(),
        certs,
        entries,
        serials: revocableSerials(group.all),
        ...summarize(certs, now),
      }
    })
    .sort((a, b) => byName(a.agentId, b.agentId))
}

export function groupControlCerts(entries, now = Date.now()) {
  const groups = new Map()
  for (const cert of entries || []) {
    const cn = cert.cn || ''
    if (!groups.has(cn)) groups.set(cn, [])
    groups.get(cn).push(cert)
  }
  return [...groups.entries()]
    .map(([cn, certs]) => {
      const current = currentCert(certs, now)
      return {
        cn,
        certs: [current],
        serials: revocableSerials(certs),
        ...summarize([current], now),
      }
    })
    .sort((a, b) => byName(a.cn, b.cn))
}
