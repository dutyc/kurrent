import { useState, useEffect, useCallback, useMemo, useRef } from 'react'
import { Link } from 'react-router-dom'
import {
  getAgentNvmeof,
  retryAgentNvmeof,
  getAgentNvmeofOperations,
  createNvmeofVolume,
  deleteNvmeofVolume,
  createNvmeofPort,
  deleteNvmeofPort,
  createNvmeofSubsystem,
  deleteNvmeofSubsystem,
  kickNvmeofSubsystem,
  createNvmeofNamespace,
  deleteNvmeofNamespace,
  createNvmeofHost,
  setNvmeofHostCredential,
  deleteNvmeofHost,
  grantNvmeofHost,
  revokeNvmeofHost,
  attachNvmeofPort,
  detachNvmeofPort,
  adoptNvmeofResource,
  discardNvmeofResource,
  setMasterTag,
  clearMasterTag,
} from '../api/client'
import {
  normalizeNvmeofView,
  ownerKind,
  ownerWorker,
  canAction,
  namespaceList,
  grantList,
  portLinkList,
  actualHostState,
  operationSteps,
  operationSummary,
} from '../api/nvmeof'
import { useI18n } from '../i18n'
import Button from '../components/Button'
import Badge from '../components/Badge'
import Input from '../components/Input'
import Select from '../components/Select'
import Card from '../components/Card'
import Modal from '../components/Modal'
import ConfirmAction from '../components/ConfirmAction'
import EmptyState from '../components/EmptyState'
import ErrorBanner from '../components/ErrorBanner'
import Toast, { ToastStack } from '../components/Toast'
import OperationsToolbar from '../components/OperationsToolbar'
import '../components/OperationsList.css'
import { statusLabel } from '../statusLabels'

function formatBytes(bytes) {
  if (bytes == null) return '—'
  if (!Number.isFinite(Number(bytes))) return String(bytes)
  const n = Number(bytes)
  const gb = n / 1024 ** 3
  if (gb >= 1) return `${gb.toFixed(1)} GB`
  const mb = n / 1024 ** 2
  if (mb >= 1) return `${mb.toFixed(0)} MB`
  const kb = n / 1024
  if (kb >= 1) return `${kb.toFixed(0)} KB`
  return `${n} B`
}

function formatTs(ts) {
  if (!ts) return '—'
  const d = new Date(ts)
  return Number.isNaN(d.getTime()) ? String(ts) : d.toLocaleString()
}

function formatOpValue(value, t) {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'boolean') {
    return value ? t('agentNvmeof.opValueYes') : t('agentNvmeof.opValueNo')
  }
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

const OP_FIELD_LABEL_KEYS = {
  host_count: 'agentNvmeof.opFieldHostCount',
  injected: 'agentNvmeof.opFieldInjected',
  sub_count: 'agentNvmeof.opFieldSubCount',
  worker_id: 'agentNvmeof.opFieldWorkerId',
}

const OP_DETAIL_EXCLUDE = new Set([
  'id', 'ts', 'op', 'status', 'actor', 'operation_id',
  'resource_kind', 'resource_id', 'trigger', 'error', 'change', 'steps', 'agent_id',
])

function stateVariant(state) {
  const map = {
    synced: 'ok', ok: 'ok', pending: 'warn', stale: 'warn', deleting: 'warn',
    error: 'error', failed: 'error', credential_missing: 'error', foreign: 'warn',
  }
  return map[String(state || '').toLowerCase()] || 'default'
}

function OwnerBadge({ owner, t }) {
  const kind = ownerKind(owner)
  const worker = ownerWorker(owner)
  const label = kind === 'system'
    ? (worker ? t('agentNvmeof.ownerSystem', { worker }) : t('agentNvmeof.ownerSystemProtected'))
    : kind === 'foreign'
      ? t('agentNvmeof.ownerForeign')
      : kind === 'operator'
        ? t('agentNvmeof.ownerOperator')
        : t('agentNvmeof.ownerUnknown')
  return <Badge variant={kind === 'system' ? 'installing' : 'default'}>{label}</Badge>
}

function ResourceMeta({ resource, t }) {
  const kind = ownerKind(resource.owner)
  return (
    <span className="nvmeof-meta">
      <Badge variant={stateVariant(resource.state)}>{resource.state || '—'}</Badge>
      <OwnerBadge owner={resource.owner} t={t} />
      {kind === 'system' && ownerWorker(resource.owner) && (
        <Link className="nvmeof-worker-link" to={`/workers/${encodeURIComponent(ownerWorker(resource.owner))}`}>
          {t('agentNvmeof.openWorker', { worker: ownerWorker(resource.owner) })}
        </Link>
      )}
      {resource.deleted && <Badge variant="warn">{t('agentNvmeof.deleting')}</Badge>}
    </span>
  )
}

function ResourceActions({ resource, view, ctx, t, onAction, onAdopt, onDiscard }) {
  const kind = resource?.kind
  const actions = []
  if (canAction(resource, 'kick') && kind === 'subsystem') {
    actions.push(
      <ConfirmAction
        key="kick"
        trigger={<Button variant="ghost">{t('agentNvmeof.kick')}</Button>}
        message={t('agentNvmeof.kickConfirm', { nqn: resource.id })}
        onConfirm={() => onAction(() => kickNvmeofSubsystem(ctx.agentId, resource.id), 'agentNvmeof.kickDone')}
      />
    )
  }
  if (canAction(resource, 'adopt')) {
    actions.push(
      <Button key="adopt" variant="secondary" onClick={() => onAdopt(resource)}>
        {t('agentNvmeof.adopt')}
      </Button>
    )
  }
  if (canAction(resource, 'discard')) {
    actions.push(
      <ConfirmAction
        key="discard"
        trigger={<Button variant="danger">{t('agentNvmeof.discard')}</Button>}
        message={t('agentNvmeof.discardConfirm', { kind: resource.kind, id: resource.id })}
        onConfirm={() => onDiscard(resource)}
      />
    )
  }
  if (canAction(resource, 'remove')) {
    let removeFn = null
    let message = t('agentNvmeof.deleteConfirm', { kind: resource.kind, id: resource.id })
    if (kind === 'volume') removeFn = () => deleteNvmeofVolume(ctx.agentId, resource.id)
    else if (kind === 'port') removeFn = () => deleteNvmeofPort(ctx.agentId, resource.id)
    else if (kind === 'subsystem') removeFn = () => deleteNvmeofSubsystem(ctx.agentId, resource.id)
    else if (kind === 'host') removeFn = () => deleteNvmeofHost(ctx.agentId, resource.id)
    else if (kind === 'namespace') {
      const [nqn, nsid] = [resource.spec?.nqn, resource.spec?.nsid]
      removeFn = () => deleteNvmeofNamespace(ctx.agentId, nqn, nsid)
    } else if (kind === 'grant') {
      removeFn = () => revokeNvmeofHost(ctx.agentId, resource.spec?.nqn, resource.spec?.hostnqn)
    } else if (kind === 'port_link') {
      removeFn = () => detachNvmeofPort(ctx.agentId, resource.spec?.port_id, resource.spec?.nqn)
    }
    if (removeFn) {
      actions.push(
        <ConfirmAction
          key="remove"
          trigger={<Button variant="danger">{t('agentNvmeof.delete')}</Button>}
          message={message}
          details={resource.error ? <div>{resource.error}</div> : undefined}
          onConfirm={() => onAction(removeFn, 'agentNvmeof.deleted')}
        />
      )
    }
  }
  return <span className="nvmeof-actions">{actions}</span>
}

export default function AgentNvmeof({ agentId, agent, masters = [], onRefresh }) {
  const { t } = useI18n()
  const [view, setView] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [tab, setTab] = useState('subsystems')
  const [toasts, setToasts] = useState([])
  const [modal, setModal] = useState(null)
  const [busy, setBusy] = useState(false)
  const [ops, setOps] = useState([])
  const [opsLoading, setOpsLoading] = useState(false)
  const [opsError, setOpsError] = useState(null)
  const [opsHasMore, setOpsHasMore] = useState(false)
  const emptyOpFilters = () => ({
    operation_id: '', resource_kind: '', resource_id: '', actor: '', status: '', op: '',
  })
  const [opFilters, setOpFilters] = useState(emptyOpFilters)
  const [opQuery, setOpQuery] = useState('')
  const [openOpIds, setOpenOpIds] = useState({})
  const agentIdRef = useRef(agentId)
  agentIdRef.current = agentId
  const loadSeq = useRef(0)
  const opsSeq = useRef(0)

  const pushToast = useCallback((tone, message, items = []) => {
    setToasts((prev) => [...prev, { id: `${Date.now()}-${Math.random()}`, tone, message, items }])
  }, [])
  const removeToast = (id) => setToasts((prev) => prev.filter((x) => x.id !== id))

  const load = useCallback(async () => {
    const targetId = agentId
    if (agentIdRef.current !== targetId) return
    const seq = ++loadSeq.current
    try {
      const data = await getAgentNvmeof(targetId)
      if (seq !== loadSeq.current || agentIdRef.current !== targetId) return
      setView(normalizeNvmeofView(data))
      setError(null)
    } catch (e) {
      if (seq === loadSeq.current && agentIdRef.current === targetId) setError(e.message)
    } finally {
      if (seq === loadSeq.current && agentIdRef.current === targetId) setLoading(false)
    }
  }, [agentId])

  const loadOps = useCallback(async (filters, query = '', { before = null, append = false } = {}) => {
    const targetId = agentId
    if (agentIdRef.current !== targetId) return
    const seq = ++opsSeq.current
    setOpsLoading(true)
    setOpsError(null)
    try {
      const params = { ...filters, order: 'desc', limit: 200 }
      if (query.trim()) params.q = query.trim()
      if (before != null) params.before = before
      const data = await getAgentNvmeofOperations(targetId, params)
      if (seq !== opsSeq.current || agentIdRef.current !== targetId) return
      const entries = data.entries || []
      setOps((prev) => (append ? [...prev, ...entries] : entries))
      setOpsHasMore(entries.length === 200)
    } catch (e) {
      if (seq === opsSeq.current && agentIdRef.current === targetId) setOpsError(e.message)
    } finally {
      if (seq === opsSeq.current && agentIdRef.current === targetId) setOpsLoading(false)
    }
  }, [agentId])

  useEffect(() => {
    setView(null)
    setError(null)
    setLoading(true)
    setModal(null)
    setBusy(false)
    setOps([])
    setOpsError(null)
    setOpsLoading(false)
    setOpsHasMore(false)
    setOpFilters(emptyOpFilters())
    setOpQuery('')
    setOpenOpIds({})
    load()
  }, [load])

  useEffect(() => {
    if (tab !== 'operations') return undefined
    ++opsSeq.current
    setOps([])
    setOpsHasMore(false)
    setOpsError(null)
    setOpsLoading(true)
    const timer = setTimeout(() => loadOps(opFilters, opQuery), 250)
    return () => {
      clearTimeout(timer)
      ++opsSeq.current
    }
  }, [tab, opFilters, opQuery, loadOps])

  const loadMoreOps = () => {
    if (!ops.length || opsLoading || !opsHasMore) return
    const oldest = ops[ops.length - 1]?.id
    if (oldest == null) return
    loadOps(opFilters, opQuery, { before: oldest, append: true })
  }

  const refreshCurrent = useCallback(() => {
    load()
    if (tab === 'operations') loadOps(opFilters, opQuery)
  }, [load, tab, loadOps, opFilters, opQuery])

  const runAction = async (fn, successKey) => {
    try {
      const res = await fn()
      refreshCurrent()
      if (onRefresh) onRefresh()
      if (res && res.status && res.status !== 'ok') {
        pushToast('error', t('agentNvmeof.actionIncomplete', {
          status: res.status, error: res.error || '—',
        }), res.operation_id ? [{ label: t('agentNvmeof.operation'), detail: res.operation_id }] : [])
      } else {
        pushToast('ok', t(successKey))
      }
    } catch (e) {
      pushToast('error', e.message)
    }
  }

  const handleRetry = async () => {
    try {
      const res = await retryAgentNvmeof(agentId)
      refreshCurrent()
      if (res.status === 'ok') pushToast('ok', t('agentNvmeof.retryDone'))
      else pushToast('error', t('agentNvmeof.retryFailed', { error: res.error || '—' }))
    } catch (e) {
      pushToast('error', e.message)
    }
  }

  const modalIncomplete = () => {
    if (!modal) return true
    if (modal.type === 'volume') {
      return modal.kind === 'master' ? !modal.master.trim() : !modal.size.trim()
    }
    if (modal.type === 'namespace') return !modal.volume || !String(modal.nsid || '').trim()
    if (modal.type === 'grant') return !modal.hostnqn
    if (modal.type === 'portlink') return !modal.port_id
    return false
  }

  const submitModal = async (e) => {
    e.preventDefault()
    if (!modal) return
    if (modalIncomplete()) {
      pushToast('error', t('agentNvmeof.select'))
      return
    }
    setBusy(true)
    try {
      let res
      if (modal.type === 'subsystem') {
        res = await createNvmeofSubsystem(agentId, modal.nqn.trim())
      } else if (modal.type === 'volume') {
        res = await createNvmeofVolume(agentId, {
          name: modal.name.trim(),
          size: modal.kind === 'empty' ? modal.size.trim() : '',
          master: modal.kind === 'master' ? modal.master.trim() : '',
        })
      } else if (modal.type === 'port') {
        res = await createNvmeofPort(agentId, {
          port_id: modal.port_id.trim(), trsvcid: modal.trsvcid.trim(),
          traddr: modal.traddr.trim(), adrfam: modal.adrfam,
        })
      } else if (modal.type === 'host') {
        res = await createNvmeofHost(agentId, {
          hostnqn: modal.hostnqn.trim(), secret: modal.secret.trim(),
          credential_source: 'local',
        })
      } else if (modal.type === 'credential') {
        res = await setNvmeofHostCredential(agentId, modal.hostnqn, modal.secret.trim())
      } else if (modal.type === 'namespace') {
        res = await createNvmeofNamespace(agentId, modal.nqn, {
          nsid: Number(modal.nsid), volume: modal.volume,
        })
      } else if (modal.type === 'grant') {
        res = await grantNvmeofHost(agentId, modal.nqn, modal.hostnqn)
      } else if (modal.type === 'portlink') {
        res = await attachNvmeofPort(agentId, modal.port_id, modal.nqn)
      } else if (modal.type === 'adopt') {
        const body = { kind: modal.resource.kind, id: modal.resource.id }
        if (modal.secret) body.secret = modal.secret.trim()
        res = await adoptNvmeofResource(agentId, body)
      } else if (modal.type === 'masterTag') {
        await setMasterTag(agentId, modal.name, modal.os.trim(), modal.os_version.trim(), modal.remark.trim())
      }
      setModal(null)
      refreshCurrent()
      if (onRefresh) onRefresh()
      if (res && res.status && res.status !== 'ok') {
        pushToast('error', t('agentNvmeof.actionIncomplete', {
          status: res.status, error: res.error || '—',
        }), res.operation_id ? [{ label: t('agentNvmeof.operation'), detail: res.operation_id }] : [])
      } else {
        pushToast('ok', t('agentNvmeof.saved'))
      }
    } catch (err) {
      pushToast('error', err.message)
    } finally {
      setBusy(false)
    }
  }

  const handleAdopt = (resource) => {
    if (resource.kind === 'host') {
      setModal({ type: 'adopt', resource, secret: '' })
    } else {
      runAction(() => adoptNvmeofResource(agentId, { kind: resource.kind, id: resource.id }),
        'agentNvmeof.adopted')
    }
  }

  const handleDiscard = (resource) => {
    runAction(() => discardNvmeofResource(agentId, { kind: resource.kind, id: resource.id }),
      'agentNvmeof.discarded')
  }

  const handleClearMasterTag = async (name) => {
    try {
      await clearMasterTag(agentId, name)
      if (onRefresh) onRefresh()
      pushToast('ok', t('agentNvmeof.saved'))
    } catch (e) {
      pushToast('error', e.message)
    }
  }

  const canWrite = view?.permissions?.can_write === true
  const viewCtx = useMemo(() => ({ agentId }), [agentId])

  if (loading) return <p className="page-loading">{t('common.loading')}</p>
  if (error && !view) return <ErrorBanner message={error} onRetry={load} />
  if (!view) return <EmptyState message={t('agentNvmeof.empty')} />

  const { node, resources } = view
  const reachable = Boolean(node.reachable)
  const nqnOptions = resources.subsystems
    .filter((s) => !s.deleted && ownerKind(s.owner) === 'operator')
    .map((s) => ({ value: s.id, label: s.id }))
  const volumeOptions = resources.volumes
    .filter((v) => !v.deleted && ownerKind(v.owner) === 'operator')
    .map((v) => ({ value: v.id, label: v.id }))
  const hostOptions = resources.hosts
    .filter((h) => !h.deleted && ownerKind(h.owner) === 'operator')
    .map((h) => ({ value: h.id, label: h.id }))
  const portOptions = resources.ports
    .filter((p) => !p.deleted && !p.foreign && ownerKind(p.owner) !== 'foreign'
      && (ownerKind(p.owner) === 'operator' || p.protected))
    .map((p) => ({ value: p.id, label: p.protected ? `${p.id} (${t('agentNvmeof.protected')})` : p.id }))
  const seenErrors = new Set(node.last_error ? [node.last_error] : [])
  const resourceErrors = []
  for (const r of Object.values(resources).flat()) {
    if (!r.error || r.deleted || seenErrors.has(r.error)) continue
    seenErrors.add(r.error)
    resourceErrors.push(r)
  }
  const operatorSubsystems = resources.subsystems.filter((s) => !s.deleted && ownerKind(s.owner) === 'operator')

  const tabs = [
    ['subsystems', t('agentNvmeof.tabSubsystems'), resources.subsystems.length],
    ['ports', t('agentNvmeof.tabPorts'), resources.ports.length],
    ['hosts', t('agentNvmeof.tabHosts'), resources.hosts.length],
    ['sessions', t('agentNvmeof.tabSessions'), view.sessions.length],
    ['volumes', t('agentNvmeof.tabVolumes'), resources.volumes.length],
    ['operations', t('agentNvmeof.tabOperations'), null],
  ]

  const updateModal = (key) => (e) =>
    setModal((prev) => ({ ...prev, [key]: e.target.value }))

  return (
    <div className="nvmeof-workspace">
      <ToastStack>
        {toasts.map((item) => (
          <Toast key={item.id} tone={item.tone} message={item.message}
            items={item.items} onClose={() => removeToast(item.id)} />
        ))}
      </ToastStack>

      {!reachable && (
        <div className="nvmeof-banner nvmeof-banner-warn">
          <strong>{t('agentNvmeof.staleTitle')}</strong>
          <span>{t('agentNvmeof.staleHint', { at: formatTs(node.observed_at) })}</span>
        </div>
      )}
      {node.last_error && (
        <div className="nvmeof-banner nvmeof-banner-error">
          <strong>{t('agentNvmeof.lastError')}</strong>
          <span>{node.last_error}</span>
        </div>
      )}
      {error && (
        <div className="nvmeof-banner nvmeof-banner-error">
          <strong>{t('agentNvmeof.lastError')}</strong>
          <span>{error}</span>
        </div>
      )}
      {resourceErrors.map((r) => (
        <div key={`${r.kind}:${r.id}`} className="nvmeof-banner nvmeof-banner-error">
          <strong>{r.kind}: {r.id}</strong>
          <span>{r.error}</span>
        </div>
      ))}

      <Card className="detail-card nvmeof-node-card">
        <div className="nvmeof-node-grid">
          <div><span className="nvmeof-k">{t('agentNvmeof.desiredRevision')}</span><span>{node.desired_revision ?? 0}</span></div>
          <div><span className="nvmeof-k">{t('agentNvmeof.observedRevision')}</span><span>{node.observed_revision ?? 0}</span></div>
          <div><span className="nvmeof-k">{t('agentNvmeof.observedAt')}</span><span>{formatTs(node.observed_at)}</span></div>
          <div><span className="nvmeof-k">{t('agentNvmeof.lastSyncAt')}</span><span>{formatTs(node.last_sync_at)}</span></div>
          <div><span className="nvmeof-k">{t('agentNvmeof.nextRetryAt')}</span><span>{node.next_retry_at ? formatTs(node.next_retry_at) : '—'}</span></div>
          <div><span className="nvmeof-k">{t('agentNvmeof.retryCount')}</span><span>{node.retry_count ?? 0}</span></div>
          <div><span className="nvmeof-k">{t('agentNvmeof.syncState')}</span>
            <span>
              <Badge variant={node.synced ? 'ok' : node.stale ? 'warn' : 'warn'}>
                {node.synced ? t('agentNvmeof.synced') : node.stale ? t('agentNvmeof.stale') : t('agentNvmeof.pending')}
              </Badge>
            </span>
          </div>
          <div><span className="nvmeof-k">{t('agentNvmeof.executor')}</span>
            <span>{node.executor?.cache_loaded ? t('agentNvmeof.cacheLoaded') : t('agentNvmeof.cacheEmpty')}
              {' · '}{t('agentNvmeof.appliedRevision', { rev: node.executor?.applied_revision ?? 0 })}</span>
          </div>
        </div>
        <div className="nvmeof-node-actions">
          <Button variant="ghost" onClick={refreshCurrent}>{t('agentNvmeof.refresh')}</Button>
          <Button variant="secondary" onClick={handleRetry} disabled={!canWrite || !reachable}>
            {t('agentNvmeof.retry')}
          </Button>
        </div>
      </Card>

      <div className="agent-tabs">
        {tabs.map(([key, label, count]) => (
          <button key={key} className={`agent-tab${tab === key ? ' active' : ''}`}
            onClick={() => setTab(key)}>
            {label}{count != null ? ` (${count})` : ''}
          </button>
        ))}
      </div>

      {tab === 'subsystems' && (
        <>
          <div className="luns-toolbar">
            <span className="luns-meta">{t('agentNvmeof.subsystemsHint')}</span>
            {canWrite && (
              <Button variant="primary" onClick={() => setModal({ type: 'subsystem', nqn: '' })}>
                {t('agentNvmeof.createSubsystem')}
              </Button>
            )}
          </div>
          {resources.subsystems.length === 0 ? (
            <EmptyState message={t('agentNvmeof.noSubsystems')} />
          ) : resources.subsystems.map((sub) => {
            const nsList = namespaceList(view, sub.id)
            const grants = grantList(view, sub.id)
            const links = portLinkList(view, sub.id)
            const actual = sub.actual || {}
            const writableOperator = canWrite && ownerKind(sub.owner) === 'operator' && !sub.deleted
            const controllers = actual.controllers || []
            return (
              <Card key={`${sub.owner}-${sub.id}`} className="nvmeof-card">
                <div className="nvmeof-card-head">
                  <div className="nvmeof-title">
                    <span className="nvmeof-id">{sub.id}</span>
                    <ResourceMeta resource={sub} t={t} />
                  </div>
                  <ResourceActions resource={sub} view={view} ctx={viewCtx} t={t}
                    onAction={runAction} onAdopt={handleAdopt} onDiscard={handleDiscard} />
                </div>
                {sub.error && <p className="nvmeof-error">{sub.error}</p>}
                <div className="nvmeof-subsection">
                  <div className="nvmeof-subhead">
                    <span>{t('agentNvmeof.namespaces')}</span>
                    {writableOperator && (
                      <Button variant="ghost" disabled={volumeOptions.length === 0}
                        onClick={() => setModal({
                          type: 'namespace', nqn: sub.id,
                          nsid: String((nsList.reduce((m, n) => Math.max(m, Number(n.spec?.nsid || 0)), 0) || 0) + 1),
                          volume: volumeOptions[0]?.value || '',
                        })}>
                        {t('agentNvmeof.addNamespace')}
                      </Button>
                    )}
                  </div>
                  {nsList.length === 0 ? <p className="page-muted">{t('agentNvmeof.noNamespaces')}</p> : (
                    <div className="nvmeof-table-wrap">
                      <table className="nvmeof-table">
                        <thead><tr><th>NSID</th><th>{t('agentNvmeof.volume')}</th><th>{t('agentNvmeof.state')}</th><th /></tr></thead>
                        <tbody>
                          {nsList.map((ns) => (
                            <tr key={`${ns.owner}-${ns.id}`}>
                              <td>{ns.spec?.nsid}</td>
                              <td>{ns.spec?.volume || '—'}</td>
                              <td><ResourceMeta resource={ns} t={t} /></td>
                              <td><ResourceActions resource={ns} view={view} ctx={viewCtx} t={t}
                                onAction={runAction} onAdopt={handleAdopt} onDiscard={handleDiscard} /></td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
                <div className="nvmeof-subsection">
                  <div className="nvmeof-subhead">
                    <span>{t('agentNvmeof.ports')}</span>
                    {writableOperator && (
                      <Button variant="ghost" disabled={portOptions.length === 0}
                        onClick={() => setModal({ type: 'portlink', nqn: sub.id, port_id: portOptions[0]?.value || '' })}>
                        {t('agentNvmeof.attachPort')}
                      </Button>
                    )}
                  </div>
                  {links.length === 0 ? <p className="page-muted">{t('agentNvmeof.noPortLinks')}</p> : (
                    <div className="nvmeof-chip-list">
                      {links.map((l) => (
                        <span key={`${l.owner}-${l.id}`} className="nvmeof-chip">
                          {l.spec?.port_id}
                          <ResourceMeta resource={l} t={t} />
                          <ResourceActions resource={l} view={view} ctx={viewCtx} t={t}
                            onAction={runAction} onAdopt={handleAdopt} onDiscard={handleDiscard} />
                        </span>
                      ))}
                    </div>
                  )}
                </div>
                <div className="nvmeof-subsection">
                  <div className="nvmeof-subhead">
                    <span>{t('agentNvmeof.grants')}</span>
                    {writableOperator && (
                      <Button variant="ghost" disabled={hostOptions.length === 0}
                        onClick={() => setModal({ type: 'grant', nqn: sub.id, hostnqn: hostOptions[0]?.value || '' })}>
                        {t('agentNvmeof.grantHost')}
                      </Button>
                    )}
                  </div>
                  {grants.length === 0 ? <p className="page-muted">{t('agentNvmeof.noGrants')}</p> : (
                    <div className="nvmeof-chip-list">
                      {grants.map((g) => (
                        <span key={`${g.owner}-${g.id}`} className="nvmeof-chip">
                          {g.spec?.hostnqn}
                          <ResourceMeta resource={g} t={t} />
                          <ResourceActions resource={g} view={view} ctx={viewCtx} t={t}
                            onAction={runAction} onAdopt={handleAdopt} onDiscard={handleDiscard} />
                        </span>
                      ))}
                    </div>
                  )}
                </div>
                {controllers.length > 0 && (
                  <div className="nvmeof-subsection">
                    <div className="nvmeof-subhead"><span>{t('agentNvmeof.controllers')}</span></div>
                    <span className="page-muted">
                      {controllers.map((c) => (typeof c === 'string' ? c : c.id)).join(', ')}
                    </span>
                  </div>
                )}
              </Card>
            )
          })}
        </>
      )}

      {tab === 'ports' && (
        <>
          <div className="luns-toolbar">
            <span className="luns-meta">{t('agentNvmeof.portsHint')}</span>
            {canWrite && (
              <Button variant="primary" onClick={() => setModal({ type: 'port', port_id: '', trsvcid: '', traddr: '0.0.0.0', adrfam: 'ipv4' })}>
                {t('agentNvmeof.createPort')}
              </Button>
            )}
          </div>
          {resources.ports.length === 0 ? <EmptyState message={t('agentNvmeof.noPorts')} /> : (
            <div className="luns-list">
              <div className="luns-header nvmeof-ports-header">
                <span>ID</span><span>{t('agentNvmeof.portTrsvcid')}</span><span>{t('agentNvmeof.portTraddr')}</span>
                <span>{t('agentNvmeof.attachedSubsystems')}</span><span>{t('agentNvmeof.state')}</span><span />
              </div>
              {resources.ports.map((p) => (
                <div key={`${p.owner}-${p.id}`} className="luns-row nvmeof-ports-row">
                  <span>{p.id}{p.protected ? ` · ${t('agentNvmeof.protected')}` : ''}</span>
                  <span>{p.spec?.trsvcid || p.actual?.trsvcid || '—'}</span>
                  <span>{p.spec?.traddr || p.actual?.traddr || '—'} ({p.spec?.adrfam || p.actual?.adrfam || 'ipv4'})</span>
                  <span>{(p.actual?.subsystems || []).join(', ') || '—'}</span>
                  <span><ResourceMeta resource={p} t={t} /></span>
                  <span><ResourceActions resource={p} view={view} ctx={viewCtx} t={t}
                    onAction={runAction} onAdopt={handleAdopt} onDiscard={handleDiscard} /></span>
                </div>
              ))}
            </div>
          )}
        </>
      )}

      {tab === 'hosts' && (
        <>
          <div className="luns-toolbar">
            <span className="luns-meta">{t('agentNvmeof.hostsHint')}</span>
            {canWrite && (
              <Button variant="primary" onClick={() => setModal({ type: 'host', hostnqn: '', secret: '' })}>
                {t('agentNvmeof.createHost')}
              </Button>
            )}
          </div>
          {resources.hosts.length === 0 ? <EmptyState message={t('agentNvmeof.noHosts')} /> : (
            <div className="luns-list">
              <div className="luns-header nvmeof-hosts-header">
                <span>{t('agentNvmeof.hostnqn')}</span><span>{t('agentNvmeof.credentialSource')}</span>
                <span>{t('agentNvmeof.credentialState')}</span><span>{t('agentNvmeof.grants')}</span>
                <span>{t('agentNvmeof.state')}</span><span />
              </div>
              {resources.hosts.map((h) => {
                const actual = actualHostState(view, h.id)
                const grantText = actual.grants.length
                  ? actual.grants.map((g) => `${g.nqn}${g.tls ? ' ✓TLS' : ''}${g.dhchap ? ' ✓DHHC' : ''}`).join(' · ')
                  : '—'
                return (
                  <div key={`${h.owner}-${h.id}`} className="luns-row nvmeof-hosts-row">
                    <span>{h.id}</span>
                    <span>{h.credential_source || h.spec?.credential_source || '—'}
                      {h.credential_generation ? ` · gen ${h.credential_generation}` : ''}</span>
                    <span>{actual.dhchap ? t('agentNvmeof.credentialPresent') : t('agentNvmeof.credentialAbsent')}</span>
                    <span>{grantText}</span>
                    <span><ResourceMeta resource={h} t={t} /></span>
                    <span className="nvmeof-actions">
                      {canAction(h, 'set_credential') && (
                        <Button variant="ghost"
                          onClick={() => setModal({ type: 'credential', hostnqn: h.id, secret: '' })}>
                          {t('agentNvmeof.setCredential')}
                        </Button>
                      )}
                      <ResourceActions resource={h} view={view} ctx={viewCtx} t={t}
                        onAction={runAction} onAdopt={handleAdopt} onDiscard={handleDiscard} />
                    </span>
                  </div>
                )
              })}
            </div>
          )}
        </>
      )}

      {tab === 'sessions' && (
        <>
          <div className="luns-toolbar">
            <span className="luns-meta">{t('agentNvmeof.sessionsHint')}</span>
          </div>
          {view.sessions.length === 0 ? <EmptyState message={t('agentNvmeof.noSessions')} /> : (
            <div className="luns-list">
              {view.sessions.map((s, idx) => (
                <div key={`${s.subsystem}-${s.controller}-${idx}`} className="luns-row nvmeof-sessions-row">
                  <span>{s.subsystem}</span>
                  <span>{t('agentNvmeof.controller', { id: s.controller })}</span>
                  <span className="nvmeof-actions">
                    {canWrite && (
                      <ConfirmAction
                        trigger={<Button variant="ghost" disabled={!reachable}>{t('agentNvmeof.kick')}</Button>}
                        message={t('agentNvmeof.kickConfirm', { nqn: s.subsystem })}
                        onConfirm={() => runAction(() => kickNvmeofSubsystem(agentId, s.subsystem), 'agentNvmeof.kickDone')}
                      />
                    )}
                  </span>
                </div>
              ))}
            </div>
          )}
        </>
      )}

      {tab === 'volumes' && (
        <>
          <div className="luns-toolbar">
            <span className="luns-meta">{t('agentNvmeof.volumesHint')}</span>
            {canWrite && (
              <Button variant="primary" onClick={() => setModal({ type: 'volume', name: '', kind: 'empty', size: '40G', master: masters[0]?.name || '' })}>
                {t('agentNvmeof.createVolume')}
              </Button>
            )}
          </div>
          {resources.volumes.length === 0 ? <EmptyState message={t('agentNvmeof.noVolumes')} /> : (
            <div className="luns-list">
              <div className="luns-header nvmeof-volumes-header">
                <span>{t('agentNvmeof.volume')}</span><span>{t('agentNvmeof.volumeSource')}</span>
                <span>{t('agentNvmeof.volumeActual')}</span><span>{t('agentNvmeof.state')}</span><span />
              </div>
              {resources.volumes.map((v) => (
                <div key={`${v.owner}-${v.id}`} className="luns-row nvmeof-volumes-row">
                  <span>{v.id}</span>
                  <span>{v.spec?.master ? t('agentNvmeof.fromMaster', { master: v.spec.master }) : t('agentNvmeof.sizeSpec', { size: v.spec?.size || '—' })}</span>
                  <span>{formatBytes(v.actual?.size)} · {formatBytes(v.actual?.allocated_bytes)}</span>
                  <span><ResourceMeta resource={v} t={t} /></span>
                  <span><ResourceActions resource={v} view={view} ctx={viewCtx} t={t}
                    onAction={runAction} onAdopt={handleAdopt} onDiscard={handleDiscard} /></span>
                </div>
              ))}
            </div>
          )}
          <div className="nvmeof-subsection">
            <div className="nvmeof-subhead"><span>{t('agentNvmeof.masters')}</span></div>
            <p className="page-muted">{t('agentNvmeof.mastersHint')}</p>
            {masters.length === 0 ? <p className="page-muted">{t('agentLuns.noMasters')}</p> : (
              <div className="nvmeof-table-wrap">
                <table className="nvmeof-table">
                  <thead><tr><th>{t('agentNvmeof.masterName')}</th><th>{t('agentNvmeof.volumeSize')}</th><th>{t('agentNvmeof.masterTag')}</th><th>{t('agentNvmeof.state')}</th><th /></tr></thead>
                  <tbody>
                    {masters.map((m) => (
                      <tr key={m.name}>
                        <td>{m.name}</td>
                        <td>{formatBytes(m.size)}</td>
                        <td>{[m.os, m.os_version].filter(Boolean).join(' ') || t('agentLuns.masterUntagged')}</td>
                        <td>{m.gpt === '512' ? <Badge variant="degraded">{t('agentLuns.masterGpt512')}</Badge> : '—'}</td>
                        <td className="nvmeof-actions">
                          {canWrite && (
                            <>
                              <Button variant="ghost"
                                onClick={() => setModal({
                                  type: 'masterTag', name: m.name, os: m.os || '',
                                  os_version: m.os_version || '', remark: m.remark || '',
                                })}>
                                {m.os ? t('agentLuns.editTag') : t('agentLuns.tag')}
                              </Button>
                              {m.os && (
                                <ConfirmAction
                                  trigger={<Button variant="danger">{t('agentLuns.clearTag')}</Button>}
                                  message={t('agentNvmeof.clearMasterTagConfirm', { name: m.name })}
                                  onConfirm={() => handleClearMasterTag(m.name)}
                                />
                              )}
                            </>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </>
      )}

      {tab === 'operations' && (
        <div className="nvmeof-ops">
          <OperationsToolbar
            query={opQuery}
            onQueryChange={setOpQuery}
            searchPlaceholder={t('agentNvmeof.opSearchPlaceholder')}
            filters={opFilters}
            onFilterChange={(key, value) => setOpFilters((prev) => ({ ...prev, [key]: value }))}
            statusOptions={['pending', 'ok', 'partial', 'failed', 'skipped']}
            resourceKindOptions={['volume', 'port', 'subsystem', 'namespace', 'host', 'grant', 'port_link']}
            extraFields={[
              { key: 'operation_id', label: t('agentNvmeof.opOperationId'), name: 'agent_ops_operation_id' },
              { key: 'op', label: t('agentNvmeof.opName'), name: 'agent_ops_op' },
              { key: 'resource_id', label: t('agentNvmeof.opResourceId'), name: 'agent_ops_resource_id' },
              { key: 'actor', label: t('agentNvmeof.opActor'), name: 'agent_ops_actor' },
            ]}
            onClearAll={() => {
              setOpFilters(emptyOpFilters())
              setOpQuery('')
            }}
          />
          {opsError ? (
            <ErrorBanner message={opsError} onRetry={() => loadOps(opFilters, opQuery)} />
          ) : opsLoading && ops.length === 0 ? (
            <p className="page-loading">{t('common.loading')}</p>
          ) : ops.length === 0 ? (
            <EmptyState message={t('agentNvmeof.noOperations')} />
          ) : (
            <div className="ops-list agent-ops-list">
              <div className="ops-list-head" aria-hidden="true">
                <span className="oe-id">{t('operations.colId')}</span>
                <span className="oe-ts">{t('operations.colTime')}</span>
                <span className="oe-op">{t('operations.filterOp')}</span>
                <span className="oe-resource">{t('operations.colResource')}</span>
                <span className="oe-actor">{t('operations.filterActor')}</span>
                <span className="oe-status">{t('operations.filterStatus')}</span>
                <span />
              </div>
              {ops.map((entry) => {
                const steps = operationSteps(entry)
                const summary = operationSummary(entry)
                const open = !!openOpIds[entry.id]
                const toggle = () => setOpenOpIds((prev) => ({ ...prev, [entry.id]: !prev[entry.id] }))
                const resourceLabel = entry.resource_kind || entry.resource_id
                  ? [entry.resource_kind, entry.resource_id].filter(Boolean).join(': ')
                  : '—'
                const detailFields = []
                if (entry.operation_id) detailFields.push([t('agentNvmeof.opOperationId'), entry.operation_id])
                if (entry.trigger) detailFields.push([t('agentNvmeof.opTriggerLabel'), entry.trigger])
                if (entry.resource_kind) detailFields.push([t('operations.filterResourceKind'), entry.resource_kind])
                if (entry.resource_id) detailFields.push([t('operations.filterResourceId'), entry.resource_id])
                if (entry.actor) detailFields.push([t('agentNvmeof.opActor'), entry.actor])
                for (const [key, value] of Object.entries(entry)) {
                  if (OP_DETAIL_EXCLUDE.has(key) || value === null || value === undefined || value === '') continue
                  const labelKey = OP_FIELD_LABEL_KEYS[key]
                  detailFields.push([labelKey ? t(labelKey) : key, formatOpValue(value, t)])
                }
                return (
                  <div key={entry.id} className={`ops-entry${open ? ' expanded' : ''}`}>
                    <button
                      type="button"
                      className="ops-entry-header"
                      onClick={toggle}
                      aria-expanded={open}
                      title={t('operations.toggleDetails')}
                    >
                      <span className="oe-id">#{entry.id}</span>
                      <span className="oe-ts">{formatTs(entry.ts)}</span>
                      <span className="oe-op">
                        <span className="oe-op-name" title={entry.op}>{entry.op}</span>
                        {entry.operation_id && (
                          <span className="oe-op-id" title={entry.operation_id}>{entry.operation_id}</span>
                        )}
                      </span>
                      <span className="oe-resource" title={resourceLabel}>{resourceLabel}</span>
                      <span className="oe-actor" title={entry.actor || '—'}>{entry.actor || '—'}</span>
                      <span className="oe-status">
                        <Badge>{statusLabel(t, entry.status)}</Badge>
                      </span>
                      <span className="oe-chev" aria-hidden="true">{open ? '▾' : '▸'}</span>
                    </button>
                    {open && (
                      <div className="ops-entry-detail agent-ops-detail">
                        {entry.error && <div className="nvmeof-error agent-ops-error">{entry.error}</div>}
                        {detailFields.length > 0 && (
                          <div className="agent-ops-fields">
                            {detailFields.map(([label, value], index) => (
                              <span key={`${label}-${index}`} className="oed-item">
                                <span className="oed-key">{label}</span>
                                <span className="oed-val">{value}</span>
                              </span>
                            ))}
                          </div>
                        )}
                        {entry.change && (
                          <section className="agent-ops-section">
                            <h4 className="agent-ops-section-title">{t('agentNvmeof.opChange')}</h4>
                            <pre className="agent-ops-json">{JSON.stringify(entry.change, null, 2)}</pre>
                          </section>
                        )}
                        {steps.length > 0 && (
                          <section className="agent-ops-section">
                            <div className="agent-ops-section-head">
                              <h4 className="agent-ops-section-title">{t('agentNvmeof.opSteps', { count: steps.length })}</h4>
                              {summary && (
                                <span className="agent-ops-summary">
                                  {summary.failed
                                    ? t('agentNvmeof.opSummaryFailed', {
                                        ok: summary.ok,
                                        total: summary.total,
                                        failed: summary.failed,
                                      })
                                    : t('agentNvmeof.opSummary', {
                                        ok: summary.ok,
                                        total: summary.total,
                                      })}
                                </span>
                              )}
                            </div>
                            <div className="agent-ops-table-wrap">
                              <table className="nvmeof-table agent-ops-steps">
                                <thead>
                                  <tr>
                                    <th scope="col">{t('agentNvmeof.opStepKind')}</th>
                                    <th scope="col">{t('agentNvmeof.opStepId')}</th>
                                    <th scope="col">{t('agentNvmeof.opStepAction')}</th>
                                    <th scope="col">{t('agentNvmeof.state')}</th>
                                    <th scope="col">{t('agentNvmeof.opStepError')}</th>
                                  </tr>
                                </thead>
                                <tbody>
                                  {steps.map((s, i) => (
                                    <tr key={i}>
                                      <td>{s.kind}</td>
                                      <td className="agent-ops-step-id">{s.id}</td>
                                      <td>{s.action}</td>
                                      <td><Badge>{statusLabel(t, s.status)}</Badge></td>
                                      <td>{s.error || '—'}</td>
                                    </tr>
                                  ))}
                                </tbody>
                              </table>
                            </div>
                          </section>
                        )}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          )}
          {opsHasMore && (
            <div className="nvmeof-actions">
              <Button variant="ghost" onClick={loadMoreOps} disabled={opsLoading}>
                {opsLoading ? t('agentNvmeof.loading') : t('agentNvmeof.loadMore')}
              </Button>
            </div>
          )}
        </div>
      )}

      {modal && (
        <Modal
          title={t(`agentNvmeof.modal_${modal.type}`)}
          closable={!busy}
          onClose={() => !busy && setModal(null)}
          footer={
            <>
              <Button type="submit" form="nvmeof-modal-form" disabled={busy}>
                {busy ? t('agentNvmeof.saving') : t('agentNvmeof.save')}
              </Button>
              <Button variant="ghost" onClick={() => setModal(null)} disabled={busy}>
                {t('agentNvmeof.cancel')}
              </Button>
            </>
          }
        >
          <form id="nvmeof-modal-form" onSubmit={submitModal} className="nvmeof-modal-form">
            {modal.type === 'subsystem' && (
              <Input label="NQN" name="nqn" value={modal.nqn} onChange={updateModal('nqn')}
                placeholder="nqn.2026-07.com.example:subsystem-01" required />
            )}
            {modal.type === 'volume' && (
              <>
                <Input label={t('agentNvmeof.volume')} name="name" value={modal.name}
                  onChange={updateModal('name')} required />
                <Select label={t('agentNvmeof.volumeSource')} name="volume_kind" value={modal.kind}
                  onChange={(e) => {
                    const kind = e.target.value
                    setModal((prev) => ({
                      ...prev,
                      kind,
                      master: prev.master || masters[0]?.name || '',
                    }))
                  }}
                  options={[
                    { value: 'empty', label: t('agentNvmeof.emptyVolume') },
                    { value: 'master', label: t('agentNvmeof.masterClone') },
                  ]} />
                {modal.kind === 'master' ? (
                  <Select label={t('agentNvmeof.master')} name="master" value={modal.master}
                    onChange={updateModal('master')} required
                    placeholder={t('agentNvmeof.select')}
                    options={masters.map((m) => ({ value: m.name, label: m.name }))} />
                ) : (
                  <Input label={t('agentNvmeof.volumeSize')} name="size" value={modal.size}
                    onChange={updateModal('size')} placeholder="40G" required />
                )}
              </>
            )}
            {modal.type === 'port' && (
              <>
                <Input label={t('agentNvmeof.portId')} name="port_id" value={modal.port_id}
                  onChange={updateModal('port_id')} required />
                <Input label={t('agentNvmeof.portTrsvcid')} name="trsvcid" value={modal.trsvcid}
                  onChange={updateModal('trsvcid')} placeholder="4421" required />
                <Input label={t('agentNvmeof.portTraddr')} name="traddr" value={modal.traddr}
                  onChange={updateModal('traddr')} />
                <Select label={t('agentNvmeof.portAdrfam')} name="adrfam" value={modal.adrfam}
                  onChange={(e) => {
                    const adrfam = e.target.value
                    setModal((prev) => ({
                      ...prev,
                      adrfam,
                      traddr: adrfam === 'ipv6' ? '::' : '0.0.0.0',
                    }))
                  }}
                  options={[{ value: 'ipv4', label: 'ipv4' }, { value: 'ipv6', label: 'ipv6' }]} />
              </>
            )}
            {modal.type === 'host' && (
              <>
                <Input label={t('agentNvmeof.hostnqn')} name="hostnqn" value={modal.hostnqn}
                  onChange={updateModal('hostnqn')} required />
                <Input label={t('agentNvmeof.secretWriteOnly')} name="secret" value={modal.secret}
                  onChange={updateModal('secret')} type="password" required />
              </>
            )}
            {modal.type === 'credential' && (
              <>
                <p className="page-muted">{t('agentNvmeof.credentialHint', { hostnqn: modal.hostnqn })}</p>
                <Input label={t('agentNvmeof.secretWriteOnly')} name="secret" value={modal.secret}
                  onChange={updateModal('secret')} type="password" required />
              </>
            )}
            {modal.type === 'namespace' && (
              <>
                <Input label="NSID" name="nsid" value={modal.nsid} onChange={updateModal('nsid')}
                  type="number" min="1" required />
                <Select label={t('agentNvmeof.volume')} name="volume" value={modal.volume}
                  onChange={updateModal('volume')} required
                  placeholder={t('agentNvmeof.select')}
                  options={volumeOptions} />
              </>
            )}
            {modal.type === 'grant' && (
              <Select label={t('agentNvmeof.hostnqn')} name="hostnqn" value={modal.hostnqn}
                onChange={updateModal('hostnqn')} required
                placeholder={t('agentNvmeof.select')}
                options={hostOptions} />
            )}
            {modal.type === 'portlink' && (
              <Select label={t('agentNvmeof.portId')} name="port_id" value={modal.port_id}
                onChange={updateModal('port_id')} required
                placeholder={t('agentNvmeof.select')}
                options={portOptions} />
            )}
            {modal.type === 'adopt' && (
              <>
                <p className="page-muted">{t('agentNvmeof.adoptHostHint', { hostnqn: modal.resource.id })}</p>
                <Input label={t('agentNvmeof.secretWriteOnly')} name="secret" value={modal.secret}
                  onChange={updateModal('secret')} type="password" required />
              </>
            )}
            {modal.type === 'masterTag' && (
              <>
                <Input label={t('agentNvmeof.os')} name="os" value={modal.os} onChange={updateModal('os')} required />
                <Input label={t('agentNvmeof.osVersion')} name="os_version" value={modal.os_version}
                  onChange={updateModal('os_version')} />
                <Input label={t('agentNvmeof.remark')} name="remark" value={modal.remark}
                  onChange={updateModal('remark')} />
              </>
            )}
          </form>
        </Modal>
      )}
    </div>
  )
}
