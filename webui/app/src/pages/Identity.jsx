import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  activateCaAuthority,
  decommissionCaAuthority,
  getAgents,
  getCaAuthorities,
  getComponentCerts,
  getControlCerts,
  getSessions,
  getTokens,
  getUserCerts,
  issueAdminToken,
  issueBootstrapToken,
  revokeComponentCert,
  revokeSession,
  revokeToken,
  revokeUserCert,
  rotateCaAuthority,
} from '../api/client'
import {
  certState,
  groupComponentCerts,
  groupControlCerts,
  groupUserCerts,
} from '../api/certs'
import {
  agentLabels,
  buildJoinCommand,
  controlPlaneUrlFromOrigin,
  nodeName,
  splitSessions,
  splitTokens,
  tokenPurpose,
} from '../api/identity'
import { useAuth } from '../auth'
import { useI18n } from '../i18n'
import Badge from '../components/Badge'
import Button from '../components/Button'
import CodeBlock from '../components/CodeBlock'
import EmptyState from '../components/EmptyState'
import ErrorBanner from '../components/ErrorBanner'
import Input from '../components/Input'
import Modal from '../components/Modal'
import Select from '../components/Select'
import Toast, { ToastStack } from '../components/Toast'
import './Identity.css'

const TABS = ['users', 'nodes', 'control', 'automation']

const STATUS_KEY = {
  ok: 'identity.statusOk',
  partial: 'identity.statusPartial',
  revoked: 'identity.statusRevoked',
  expired: 'identity.statusExpired',
}

const STATUS_VARIANT = {
  ok: 'ok',
  partial: 'partial',
  revoked: 'error',
  expired: 'default',
}

const REASONS = [
  { value: 'unspecified', key: 'identity.reasonUnspecified' },
  { value: 'key_compromise', key: 'identity.reasonKeyCompromise' },
  { value: 'superseded', key: 'identity.reasonSuperseded' },
  { value: 'cessation_of_operation', key: 'identity.reasonCessation' },
]

const SHORT_REASON_KEY = {
  key_compromise: 'identity.reasonShortKeyCompromise',
  superseded: 'identity.reasonShortSuperseded',
  cessation_of_operation: 'identity.reasonShortCessation',
  unspecified: 'identity.reasonShortUnspecified',
}

const PURPOSE_KEY = {
  admin: 'identity.tokenPurposeAdmin',
  readonly: 'identity.tokenPurposeReadonly',
  enroll: 'identity.tokenPurposeEnroll',
  bootstrap: 'identity.tokenBootstrap',
  derived: 'identity.tokenDerived',
}

const CA_KIND_KEY = {
  users: 'identity.caKindUsers',
  nodes: 'identity.caKindNodes',
  control: 'identity.caKindControl',
}

const formatDate = (ts) => {
  if (!ts) return '—'
  const date = new Date(ts)
  return Number.isNaN(date.getTime()) ? '—' : date.toISOString().slice(0, 10)
}

const formatTs = (ts) => {
  if (!ts) return '—'
  const date = new Date(ts)
  return Number.isNaN(date.getTime()) ? String(ts) : date.toLocaleString()
}

function CaRootsPanel({ authority, t, busy, onAction }) {
  if (!authority) return null
  const retiring = authority.retiring || []
  return (
    <div className="ident-group ca-roots">
      <div className="ident-group-head">
        <span className="ident-group-title">{t('identity.caRootsTitle')}</span>
        <span className="ident-group-count">{retiring.length + 1}</span>
        <span className="ident-group-note">{t('identity.caRootsNote')}</span>
      </div>
      <div className="ca-root-row">
        <Badge variant="ok">{t('identity.caActive')}</Badge>
        <span className="ca-root-kind">{t(CA_KIND_KEY[authority.kind])}</span>
        <span className="ca-root-id" title={authority.active.fingerprint}>
          {authority.active.id}
        </span>
        <span className="ca-root-meta">
          {authority.active.algorithm} · {t('identity.caExpires', { date: formatDate(authority.active.not_after) })}
        </span>
        <span className="ca-root-spacer" />
        <Button variant="ghost" disabled={busy} onClick={() => onAction({ type: 'rotate', kind: authority.kind })}>
          {t('identity.caRotate')}
        </Button>
      </div>
      {retiring.map((root) => (
        <div key={root.id} className="ca-root-row">
          <Badge variant="partial">{t('identity.caRetiring')}</Badge>
          <span className="ca-root-kind">{t(CA_KIND_KEY[authority.kind])}</span>
          <span className="ca-root-id" title={root.fingerprint}>{root.id}</span>
          <span className="ca-root-meta">
            {root.algorithm} · {t('identity.caSince', { date: formatDate(root.since) })}
          </span>
          <span className="ca-root-spacer" />
          <Button
            variant="ghost"
            disabled={busy}
            onClick={() => onAction({ type: 'activate', kind: authority.kind, root })}
          >
            {t('identity.caActivate')}
          </Button>
          <Button
            variant="danger"
            disabled={busy}
            onClick={() => onAction({ type: 'decommission', kind: authority.kind, root })}
          >
            {t('identity.caDecommission')}
          </Button>
        </div>
      ))}
    </div>
  )
}

/* 身份与访问：任务入口 + 按主体分栏的证书/令牌/会话台账。
   节点以控制面台账的 remark 显示，机器身份（agent_id）与令牌 ID 只作次级信息；
   接入新节点时身份由系统生成，join 命令直接携带，不让人手工输入名称。 */
export default function Identity() {
  const { t } = useI18n()
  const { identity } = useAuth()

  const [tab, setTab] = useState('users')
  const [users, setUsers] = useState([])
  const [nodes, setNodes] = useState([])
  const [control, setControl] = useState([])
  const [tokens, setTokens] = useState([])
  const [sessions, setSessions] = useState([])
  const [agents, setAgents] = useState([])
  const [authorities, setAuthorities] = useState([])
  const [caAction, setCaAction] = useState(null)
  const [caBusy, setCaBusy] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [toast, setToast] = useState(null)
  const [copiedKey, setCopiedKey] = useState('')

  const [revokeTarget, setRevokeTarget] = useState(null)
  const [expandedNodes, setExpandedNodes] = useState({})
  const [reason, setReason] = useState('unspecified')
  const [revokePhrase, setRevokePhrase] = useState('')
  const [revoking, setRevoking] = useState(false)
  const [caPhrase, setCaPhrase] = useState('')

  const [recoverTarget, setRecoverTarget] = useState(null)
  const [recoverCpUrl, setRecoverCpUrl] = useState('')
  const [recoverStoragerIp, setRecoverStoragerIp] = useState('')
  const [recoverIssued, setRecoverIssued] = useState(null)
  const [recoverIssuing, setRecoverIssuing] = useState(false)

  const [addNodeOpen, setAddNodeOpen] = useState(false)
  const [addNodeCpUrl, setAddNodeCpUrl] = useState('')
  const [addNodeStoragerIp, setAddNodeStoragerIp] = useState('')
  const [addNodeIssued, setAddNodeIssued] = useState(null)
  const [addNodeIssuing, setAddNodeIssuing] = useState(false)

  const [tokenTarget, setTokenTarget] = useState(null)
  const [revokingToken, setRevokingToken] = useState(false)
  const [sessionTarget, setSessionTarget] = useState(null)
  const [revokingSession, setRevokingSession] = useState(false)

  const [mgmtOpen, setMgmtOpen] = useState(false)
  const [mgmtIssued, setMgmtIssued] = useState(null)
  const [mgmtIssuing, setMgmtIssuing] = useState(false)


  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [userCerts, componentCerts, controlCerts, tokenList] = await Promise.all([
        getUserCerts(),
        getComponentCerts(),
        getControlCerts(),
        getTokens(),
      ])
      setUsers(Array.isArray(userCerts) ? userCerts : [])
      setNodes(Array.isArray(componentCerts) ? componentCerts : [])
      setControl(Array.isArray(controlCerts) ? controlCerts : [])
      setTokens(Array.isArray(tokenList) ? tokenList : [])
      setSessions(await getSessions().catch(() => []))
      setAgents(await getAgents(false).catch(() => []))
      setAuthorities(await getCaAuthorities().catch(() => []))
      return true
    } catch (e) {
      setError(e.message)
      return false
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    load()
  }, [load])

  const userRows = useMemo(() => groupUserCerts(users), [users])
  const nodeRows = useMemo(() => groupComponentCerts(nodes), [nodes])
  const controlRows = useMemo(() => groupControlCerts(control), [control])
  const labels = useMemo(() => agentLabels(agents), [agents])
  const { management: managementTokens, node: nodeTokens } = useMemo(
    () => splitTokens(tokens),
    [tokens]
  )
  const { user: userSessions, automation: automationSessions } = useMemo(
    () => splitSessions(sessions),
    [sessions]
  )
  const authoritiesByKind = useMemo(
    () => Object.fromEntries((authorities || []).map((item) => [item.kind, item])),
    [authorities]
  )

  useEffect(() => {
    setCaPhrase('')
  }, [caAction])

  const revokePhraseWord = t('identity.revokePhraseWord')
  const caPhraseWord = t('identity.decommissionPhraseWord')

  const runCaAction = async () => {
    if (!caAction) return
    if (caAction.type === 'decommission' && caPhrase.trim() !== caPhraseWord) return
    setCaBusy(true)
    try {
      const { type, kind, root } = caAction
      let updated
      if (type === 'rotate') updated = await rotateCaAuthority(kind)
      else if (type === 'activate') updated = await activateCaAuthority(kind, root.id)
      else updated = await decommissionCaAuthority(kind, root.id)
      setAuthorities((current) =>
        current.map((item) => (item.kind === updated.kind ? updated : item))
      )
      setCaAction(null)
      setToast({ tone: 'ok', message: t('identity.caDone') })
    } catch (e) {
      setToast({ tone: 'error', message: e.message })
    } finally {
      setCaBusy(false)
    }
  }

  const refresh = async () => {
    const ok = await load()
    if (ok) setToast({ tone: 'ok', message: t('identity.refreshed') })
  }

  const copy = async (key, text) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopiedKey(key)
      window.setTimeout(() => {
        setCopiedKey((current) => (current === key ? '' : current))
      }, 2000)
    } catch {
      setToast({ tone: 'error', message: t('identity.copyFailed') })
    }
  }

  const accessLabel = (groups) =>
    groups.includes('admin') ? t('identity.accessFull') : t('identity.accessReadonly')

  const reasonLabel = (reason) =>
    SHORT_REASON_KEY[reason] ? t(SHORT_REASON_KEY[reason]) : reason

  const statusBadge = (row) => (
    <span className="ident-status" data-label={t('identity.colStatus')}>
      <Badge variant={STATUS_VARIANT[row.status]}>{t(STATUS_KEY[row.status])}</Badge>
      {row.reason && (
        <span className="ident-status-sub">
          {row.status === 'partial'
            ? t('identity.partialReason', {
                n: row.total - row.activeCount,
                reason: reasonLabel(row.reason),
              })
            : reasonLabel(row.reason)}
        </span>
      )}
    </span>
  )

  const certStatusBadge = (cert) => {
    const state = certState(cert)
    return (
      <span className="ident-status" data-label={t('identity.colStatus')}>
        <Badge variant={STATUS_VARIANT[state]}>{t(STATUS_KEY[state])}</Badge>
        {state === 'revoked' && cert.reason && (
          <span className="ident-status-sub">{reasonLabel(cert.reason)}</span>
        )}
      </span>
    )
  }

  const selectTab = (next) => {
    setTab(next)
    window.requestAnimationFrame(() => {
      document.getElementById(`ident-tab-${next}`)?.focus()
    })
  }

  const onTabKeyDown = (event, index) => {
    if (event.key !== 'ArrowRight' && event.key !== 'ArrowLeft') return
    event.preventDefault()
    const delta = event.key === 'ArrowRight' ? 1 : -1
    selectTab(TABS[(index + delta + TABS.length) % TABS.length])
  }

  const toggleNode = (agentId) => {
    setExpandedNodes((prev) => ({ ...prev, [agentId]: !prev[agentId] }))
  }

  const openUserRevoke = (row) => {
    setReason('unspecified')
    setRevokePhrase('')
    setRevokeTarget({
      domain: 'users',
      name: row.cn,
      display: row.cn,
      row,
    })
  }

  const openNodeRevoke = (row, cert = null) => {
    setReason('unspecified')
    setRevokePhrase('')
    const display = nodeName(row.agentId, labels)
    setRevokeTarget({
      domain: 'nodes',
      name: row.agentId,
      display: cert ? `${display} · ${cert.cn} · ${cert.serial}` : display,
      row,
      serial: cert?.serial || null,
    })
  }

  const confirmRevoke = async () => {
    if (!revokeTarget) return
    if (revokePhrase.trim() !== revokePhraseWord) return
    setRevoking(true)
    try {
      if (revokeTarget.domain === 'users') {
        await revokeUserCert(revokeTarget.name, reason)
      } else {
        await revokeComponentCert(revokeTarget.name, reason, revokeTarget.serial)
      }
      setToast({
        tone: 'ok',
        message: t('identity.revokedToast', { name: revokeTarget.display }),
      })
      setRevokeTarget(null)
      setRevokePhrase('')
      await load()
    } catch (e) {
      setToast({ tone: 'error', message: e.message })
    } finally {
      setRevoking(false)
    }
  }

  const openRecovery = (row) => {
    setRecoverTarget(row)
    setRecoverCpUrl(controlPlaneUrlFromOrigin(window.location.origin))
    setRecoverStoragerIp('')
    setRecoverIssued(null)
    setCopiedKey('')
  }

  const issueRecoveryToken = async () => {
    if (!recoverTarget) return
    if (!recoverCpUrl.trim()) {
      setToast({ tone: 'error', message: t('identity.cpUrlRequired') })
      return
    }
    setRecoverIssuing(true)
    try {
      setRecoverIssued(await issueBootstrapToken(recoverTarget.agentId))
      await load()
    } catch (e) {
      setToast({ tone: 'error', message: e.message })
    } finally {
      setRecoverIssuing(false)
    }
  }

  const finishRecovery = async () => {
    setRecoverTarget(null)
    setRecoverIssued(null)
    await refresh()
  }

  const openAddNode = () => {
    setAddNodeCpUrl(controlPlaneUrlFromOrigin(window.location.origin))
    setAddNodeStoragerIp('')
    setAddNodeIssued(null)
    setCopiedKey('')
    setAddNodeOpen(true)
  }

  const issueAddNodeToken = async () => {
    if (!addNodeCpUrl.trim()) {
      setToast({ tone: 'error', message: t('identity.cpUrlRequired') })
      return
    }
    if (!addNodeStoragerIp.trim()) {
      setToast({ tone: 'error', message: t('identity.storagerIpRequired') })
      return
    }
    setAddNodeIssuing(true)
    try {
      setAddNodeIssued(await issueBootstrapToken())
      await load()
    } catch (e) {
      setToast({ tone: 'error', message: e.message })
    } finally {
      setAddNodeIssuing(false)
    }
  }

  const openTokenRevoke = (token, label) => {
    setTokenTarget({ token, label })
  }

  const confirmTokenRevoke = async () => {
    if (!tokenTarget) return
    setRevokingToken(true)
    try {
      await revokeToken(tokenTarget.token.token_id)
      setToast({ tone: 'ok', message: t('identity.tokenRevokedToast', { name: tokenTarget.label }) })
      setTokenTarget(null)
      await load()
    } catch (e) {
      setToast({ tone: 'error', message: e.message })
    } finally {
      setRevokingToken(false)
    }
  }

  const openSessionRevoke = (session) => {
    setSessionTarget(session)
  }

  const confirmSessionRevoke = async () => {
    if (!sessionTarget) return
    setRevokingSession(true)
    try {
      await revokeSession(sessionTarget.session_id)
      setToast({ tone: 'ok', message: t('identity.sessionRevokedToast', { user: sessionTarget.user }) })
      setSessionTarget(null)
      await load()
    } catch (e) {
      setToast({ tone: 'error', message: e.message })
    } finally {
      setRevokingSession(false)
    }
  }

  const openManagement = () => {
    setMgmtIssued(null)
    setCopiedKey('')
    setMgmtOpen(true)
  }

  const issueManagementToken = async () => {
    setMgmtIssuing(true)
    try {
      setMgmtIssued(await issueAdminToken())
      await load()
    } catch (e) {
      setToast({ tone: 'error', message: e.message })
    } finally {
      setMgmtIssuing(false)
    }
  }

  const recoverCommand =
    recoverTarget && recoverIssued
      ? buildJoinCommand({
        cpUrl: recoverCpUrl,
        token: recoverIssued.token,
        agentId: recoverTarget.agentId,
        storagerIp: recoverStoragerIp,
      })
      : ''
  const addNodeCommand = addNodeIssued
    ? buildJoinCommand({
      cpUrl: addNodeCpUrl,
      token: addNodeIssued.token,
      agentId: addNodeIssued.agent_id,
      storagerIp: addNodeStoragerIp,
    })
    : ''

  const showInitialLoading =
    loading && users.length === 0 && nodes.length === 0 && control.length === 0 && tokens.length === 0

  return (
    <div>
      <div className="page-header ident-header">
        <div className="ident-heading">
          <h2 className="page-title">{t('identity.title')}</h2>
          <p className="ident-subtitle">{t('identity.subtitle')}</p>
        </div>
        <div className="page-actions">
          <Button variant="ghost" onClick={refresh} disabled={loading}>
            {loading ? t('common.refreshing') : t('identity.refresh')}
          </Button>
          <Button
            variant="secondary"
            onClick={openAddNode}
            title={t('identity.taskAddNodeDesc')}
          >
            {t('identity.taskAddNode')}
          </Button>
        </div>
      </div>

      {error && <ErrorBanner message={error} onRetry={refresh} />}

      {showInitialLoading ? (
        <p className="page-loading">{t('common.loading')}</p>
      ) : (
        <>
          <div className="ident-tabs" role="tablist">
            {TABS.map((key, index) => {
              const count = {
                users: userRows.length,
                nodes: nodeRows.length,
                control: controlRows.length,
                automation: managementTokens.length,
              }[key]
              return (
                <button
                  key={key}
                  id={`ident-tab-${key}`}
                  type="button"
                  role="tab"
                  aria-selected={tab === key}
                  aria-controls={`ident-panel-${key}`}
                  tabIndex={tab === key ? 0 : -1}
                  className={`ident-tab${tab === key ? ' active' : ''}`}
                  onClick={() => setTab(key)}
                  onKeyDown={(event) => onTabKeyDown(event, index)}
                >
                  {t(`identity.tab${key[0].toUpperCase()}${key.slice(1)}`)}
                  <span className="ident-tab-count">{count}</span>
                </button>
              )
            })}
          </div>

          <section
            id="ident-panel-users"
            role="tabpanel"
            aria-labelledby="ident-tab-users"
            hidden={tab !== 'users'}
          >
            <CaRootsPanel
              authority={authoritiesByKind.users}
              t={t}
              busy={caBusy}
              onAction={setCaAction}
            />
            <div className="ident-group">
              <div className="ident-group-head">
                <span className="ident-group-title">{t('identity.usersCertsTitle')}</span>
                <span className="ident-group-count">{userRows.length}</span>
                <span className="ident-group-note">{t('identity.usersCertsNote')}</span>
              </div>
              {userRows.length === 0 ? (
                <EmptyState message={t('identity.emptyUsers')} />
              ) : (
                <div className="ident-table">
                  <div className="ident-row ident-row-users ident-row-head">
                    <span>{t('identity.colUser')}</span>
                    <span>{t('identity.colGroups')}</span>
                    <span>{t('identity.colAccess')}</span>
                    <span>{t('identity.colExpires')}</span>
                    <span>{t('identity.colStatus')}</span>
                    <span>{t('identity.colActions')}</span>
                  </div>
                  {userRows.map((row) => {
                    const self = identity?.name === row.cn
                    return (
                      <div key={row.cn} className="ident-row ident-row-users">
                        <span className="ident-name-block" data-label={t('identity.colUser')}>
                          <span className="ident-name">{row.cn}</span>
                          <span className="ident-cell-sub">
                            {self
                              ? t('identity.currentLogin')
                              : t('identity.issuedAt', { date: formatDate(row.certs[0]?.created_at) })}
                          </span>
                        </span>
                        <span data-label={t('identity.colGroups')}>{row.groups.join(', ') || '—'}</span>
                        <span data-label={t('identity.colAccess')}>{accessLabel(row.groups)}</span>
                        <span className="ident-date" data-label={t('identity.colExpires')}>{formatDate(row.expiresAt)}</span>
                        {statusBadge(row)}
                        <span className="ident-actions" data-label={t('identity.colActions')}>
                          {self ? (
                            <span className="ident-muted" title={t('identity.currentCertTitle')}>
                              {t('identity.currentCert')}
                            </span>
                          ) : row.activeCount > 0 ? (
                            <Button variant="danger" onClick={() => openUserRevoke(row)}>
                              {t('identity.revoke')}
                            </Button>
                          ) : (
                            <span className="ident-muted">—</span>
                          )}
                        </span>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>

            <div className="ident-group">
              <div className="ident-group-head">
                <span className="ident-group-title">{t('identity.sessionsTitle')}</span>
                <span className="ident-group-count">{userSessions.length}</span>
                <span className="ident-group-note">{t('identity.sessionsNote')}</span>
              </div>
              {userSessions.length === 0 ? (
                <EmptyState message={t('identity.emptySessions')} />
              ) : (
                <div className="ident-table">
                  <div className="ident-row ident-row-sessions ident-row-head">
                    <span>{t('identity.colUser')}</span>
                    <span>{t('identity.colLogin')}</span>
                    <span>{t('identity.colLastSeen')}</span>
                    <span>{t('identity.colExpires')}</span>
                    <span>{t('identity.colActions')}</span>
                  </div>
                  {userSessions.map((session) => (
                    <div key={session.session_id} className="ident-row ident-row-sessions">
                      <span className="ident-name-block" data-label={t('identity.colUser')}>
                        <span className="ident-name">{session.user}</span>
                        <span className="ident-cell-sub">{t('identity.sessionWebUi')}</span>
                      </span>
                      <span className="ident-date" data-label={t('identity.colLogin')}>{formatTs(session.created_at)}</span>
                      <span className="ident-date" data-label={t('identity.colLastSeen')}>{formatTs(session.last_seen)}</span>
                      <span className="ident-date" data-label={t('identity.colExpires')}>{formatTs(session.expires_at)}</span>
                      <span className="ident-actions" data-label={t('identity.colActions')}>
                        <Button variant="danger" onClick={() => openSessionRevoke(session)}>
                          {t('identity.revoke')}
                        </Button>
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </section>

          <section
            id="ident-panel-nodes"
            role="tabpanel"
            aria-labelledby="ident-tab-nodes"
            hidden={tab !== 'nodes'}
          >
            <CaRootsPanel
              authority={authoritiesByKind.nodes}
              t={t}
              busy={caBusy}
              onAction={setCaAction}
            />
            <div className="ident-group">
              <div className="ident-group-head">
                <span className="ident-group-title">{t('identity.nodeCertsTitle')}</span>
                <span className="ident-group-count">{nodeRows.length}</span>
                <span className="ident-group-note">{t('identity.nodeCertsNote')}</span>
              </div>
              {nodeRows.length === 0 ? (
                <EmptyState message={t('identity.emptyNodes')} />
              ) : (
                <div className="ident-table">
                  <div className="ident-row ident-row-nodes ident-row-head">
                    <span>{t('identity.colNode')}</span>
                    <span>{t('identity.colPurpose')}</span>
                    <span>{t('identity.colExpires')}</span>
                    <span>{t('identity.colStatus')}</span>
                    <span>{t('identity.colActions')}</span>
                  </div>
                  {nodeRows.map((row) => {
                    const label = nodeName(row.agentId, labels)
                    const registered = labels.has(row.agentId)
                    const entries = row.entries || row.certs || []
                    const expanded = !!expandedNodes[row.agentId]
                    const sub = [
                      label === row.agentId ? null : row.agentId,
                      registered ? null : t('identity.unregisteredNode'),
                    ].filter(Boolean).join(' · ')
                    return (
                      <div key={row.agentId} className="ident-node-block">
                        <div
                          className={`ident-row ident-row-nodes ident-node-summary${expanded ? ' expanded' : ''}`}
                          onClick={(event) => {
                            if (event.target.closest('button, a')) return
                            toggleNode(row.agentId)
                          }}
                        >
                          <span className="ident-name-block" data-label={t('identity.colNode')}>
                            <span className="ident-node-heading">
                              <button
                                type="button"
                                className="ident-node-toggle"
                                aria-expanded={expanded}
                                aria-controls={`ident-certs-${row.agentId}`}
                                title={
                                  expanded
                                    ? t('identity.collapseCertsTitle')
                                    : t('identity.expandCertsTitle')
                                }
                                onClick={() => toggleNode(row.agentId)}
                              >
                                <span aria-hidden="true">{expanded ? '▾' : '▸'}</span>
                                {t('identity.certsToggle', { n: entries.length })}
                              </button>
                              <span className={label === row.agentId ? 'ident-name ident-id' : 'ident-name'}>
                                {label}
                              </span>
                            </span>
                            {sub && <span className="ident-cell-sub">{sub}</span>}
                          </span>
                          <span data-label={t('identity.colPurpose')}>{t('identity.nodePurpose')}</span>
                          <span className="ident-date" data-label={t('identity.colExpires')}>{formatDate(row.expiresAt)}</span>
                          {statusBadge(row)}
                          <span className="ident-actions" data-label={t('identity.colActions')}>
                            {row.activeCount > 0 && (
                              <Button variant="danger" onClick={() => openNodeRevoke(row)}>
                                {t('identity.revokeAll')}
                              </Button>
                            )}
                            {row.status !== 'ok' && (
                              <Button variant="ghost" onClick={() => openRecovery(row)}>
                                {t('identity.recover')}
                              </Button>
                            )}
                          </span>
                        </div>
                        <div
                          id={`ident-certs-${row.agentId}`}
                          className="ident-cert-list"
                          hidden={!expanded}
                        >
                          <div className="ident-cert-row ident-cert-head">
                            <span>{t('identity.colCert')}</span>
                            <span>{t('identity.colSerial')}</span>
                            <span>{t('identity.colExpires')}</span>
                            <span>{t('identity.colStatus')}</span>
                            <span>{t('identity.colActions')}</span>
                          </div>
                          {entries.map((cert) => (
                            <div key={cert.serial} className="ident-cert-row">
                              <span className="ident-name-block" data-label={t('identity.colCert')}>
                                <span className="ident-name">{cert.cn}</span>
                                <span className="ident-cell-sub">{cert.kind}</span>
                              </span>
                              <span className="ident-cert-serial" data-label={t('identity.colSerial')}>
                                {cert.serial}
                              </span>
                              <span className="ident-date" data-label={t('identity.colExpires')}>
                                {formatDate(cert.expires_at)}
                              </span>
                              {certStatusBadge(cert)}
                              <span className="ident-actions" data-label={t('identity.colActions')}>
                                {!cert.revoked_at ? (
                                  <Button variant="danger" onClick={() => openNodeRevoke(row, cert)}>
                                    {t('identity.revokeCert')}
                                  </Button>
                                ) : (
                                  <span className="ident-muted">—</span>
                                )}
                              </span>
                            </div>
                          ))}
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>

            <div className="ident-group">
              <div className="ident-group-head">
                <span className="ident-group-title">{t('identity.nodeTokensTitle')}</span>
                <span className="ident-group-count">{nodeTokens.length}</span>
                <span className="ident-group-note">{t('identity.nodeTokensNote')}</span>
              </div>
              {nodeTokens.length === 0 ? (
                <EmptyState message={t('identity.emptyNodeTokens')} />
              ) : (
                <div className="ident-table">
                  <div className="ident-row ident-row-node-tokens ident-row-head">
                    <span>{t('identity.colNode')}</span>
                    <span>{t('identity.colPurpose')}</span>
                    <span>{t('identity.colExpires')}</span>
                    <span>{t('identity.colLastUsed')}</span>
                    <span>{t('identity.colActions')}</span>
                  </div>
                  {nodeTokens.map((token) => {
                    const purpose = tokenPurpose(token)
                    const name = nodeName(token.agent_id, labels)
                    const sub = [
                      name === token.agent_id ? null : token.agent_id,
                      token.token_id,
                    ].filter(Boolean).join(' · ')
                    return (
                      <div key={token.token_id} className="ident-row ident-row-node-tokens">
                        <span className="ident-name-block" data-label={t('identity.colNode')}>
                          <span className={name === token.agent_id ? 'ident-name ident-id' : 'ident-name'}>
                            {name}
                          </span>
                          <span className="ident-cell-sub">{sub}</span>
                        </span>
                        <span data-label={t('identity.colPurpose')}>{t(PURPOSE_KEY[purpose])}</span>
                        <span className="ident-date" data-label={t('identity.colExpires')}>{formatTs(token.expires_at)}</span>
                        <span className="ident-date" data-label={t('identity.colLastUsed')}>{formatTs(token.last_used_at)}</span>
                        <span className="ident-actions" data-label={t('identity.colActions')}>
                          <Button
                            variant="danger"
                            onClick={() => openTokenRevoke(token, `${name} · ${t(PURPOSE_KEY[purpose])}`)}
                          >
                            {t('identity.revoke')}
                          </Button>
                        </span>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          </section>

          <section
            id="ident-panel-control"
            role="tabpanel"
            aria-labelledby="ident-tab-control"
            hidden={tab !== 'control'}
          >
            <CaRootsPanel
              authority={authoritiesByKind.control}
              t={t}
              busy={caBusy}
              onAction={setCaAction}
            />
            <div className="ident-group">
              <div className="ident-group-head">
                <span className="ident-group-title">{t('identity.controlTitle')}</span>
                <span className="ident-group-count">{controlRows.length}</span>
                <span className="ident-group-note">{t('identity.controlNote')}</span>
              </div>
              {controlRows.length === 0 ? (
                <EmptyState message={t('identity.emptyControl')} />
              ) : (
                <div className="ident-table">
                  <div className="ident-row ident-row-control ident-row-head">
                    <span>{t('identity.colIdentity')}</span>
                    <span>{t('identity.colPurpose')}</span>
                    <span>{t('identity.colExpires')}</span>
                    <span>{t('identity.colStatus')}</span>
                    <span>{t('identity.colActions')}</span>
                  </div>
                  {controlRows.map((row) => (
                    <div key={row.cn} className="ident-row ident-row-control">
                      <span className="ident-name-block" data-label={t('identity.colIdentity')}>
                        <span className="ident-name">{row.cn}</span>
                        {row.status === 'ok' && (
                          <span className="ident-cell-sub">{t('identity.currentCert')}</span>
                        )}
                      </span>
                      <span data-label={t('identity.colPurpose')}>{t('identity.controlPurpose')}</span>
                      <span className="ident-date" data-label={t('identity.colExpires')}>{formatDate(row.expiresAt)}</span>
                      {statusBadge(row)}
                      <span data-label={t('identity.colActions')}>
                        <span className="ident-cli" title={t('identity.cliOnlyTitle')}>
                          {t('identity.cliOnly')}
                        </span>
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </section>

          <section
            id="ident-panel-automation"
            role="tabpanel"
            aria-labelledby="ident-tab-automation"
            hidden={tab !== 'automation'}
          >
            <div className="ident-panel-head">
              <div>
                <div className="ident-panel-title">{t('identity.autoPanelTitle')}</div>
                <p className="ident-panel-desc">{t('identity.autoPanelDesc')}</p>
              </div>
              <Button
                variant="primary"
                onClick={openManagement}
                title={t('identity.taskIssueTokenDesc')}
              >
                {t('identity.taskIssueToken')}
              </Button>
            </div>
            <div className="ident-group">
              <div className="ident-group-head">
                <span className="ident-group-title">{t('identity.autoTokensTitle')}</span>
                <span className="ident-group-count">{managementTokens.length}</span>
                <span className="ident-group-note">{t('identity.autoTokensNote')}</span>
              </div>
              {managementTokens.length === 0 ? (
                <EmptyState message={t('identity.emptyAutoTokens')} />
              ) : (
                <div className="ident-table">
                  <div className="ident-row ident-row-auto-tokens ident-row-head">
                    <span>{t('identity.colToken')}</span>
                    <span>{t('identity.colPurpose')}</span>
                    <span>{t('identity.colExpires')}</span>
                    <span>{t('identity.colLastUsed')}</span>
                    <span>{t('identity.colActions')}</span>
                  </div>
                  {managementTokens.map((token) => {
                    const purpose = tokenPurpose(token)
                    return (
                      <div key={token.token_id} className="ident-row ident-row-auto-tokens">
                        <span className="ident-name-block" data-label={t('identity.colToken')}>
                          <span className="ident-name">{token.token_id}</span>
                          <span className="ident-cell-sub">
                            token:{token.token_id} · {(token.groups || []).join(', ') || '—'}
                          </span>
                        </span>
                        <span data-label={t('identity.colPurpose')}>{t(PURPOSE_KEY[purpose])}</span>
                        <span className="ident-date" data-label={t('identity.colExpires')}>{formatTs(token.expires_at)}</span>
                        <span className="ident-date" data-label={t('identity.colLastUsed')}>{formatTs(token.last_used_at)}</span>
                        <span className="ident-actions" data-label={t('identity.colActions')}>
                          <Button
                            variant="danger"
                            onClick={() => openTokenRevoke(token, `token:${token.token_id}`)}
                          >
                            {t('identity.revoke')}
                          </Button>
                        </span>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>

            <div className="ident-group">
              <div className="ident-group-head">
                <span className="ident-group-title">{t('identity.autoSessionsTitle')}</span>
                <span className="ident-group-count">{automationSessions.length}</span>
                <span className="ident-group-note">{t('identity.autoSessionsNote')}</span>
              </div>
              {automationSessions.length === 0 ? (
                <EmptyState message={t('identity.emptyAutoSessions')} />
              ) : (
                <div className="ident-table">
                  <div className="ident-row ident-row-sessions ident-row-head">
                    <span>{t('identity.colSubject')}</span>
                    <span>{t('identity.colLogin')}</span>
                    <span>{t('identity.colLastSeen')}</span>
                    <span>{t('identity.colExpires')}</span>
                    <span>{t('identity.colActions')}</span>
                  </div>
                  {automationSessions.map((session) => (
                    <div key={session.session_id} className="ident-row ident-row-sessions">
                      <span className="ident-name-block" data-label={t('identity.colSubject')}>
                        <span className="ident-name">{session.user}</span>
                        <span className="ident-cell-sub">{t('identity.sessionAutomation')}</span>
                      </span>
                      <span className="ident-date" data-label={t('identity.colLogin')}>{formatTs(session.created_at)}</span>
                      <span className="ident-date" data-label={t('identity.colLastSeen')}>{formatTs(session.last_seen)}</span>
                      <span className="ident-date" data-label={t('identity.colExpires')}>{formatTs(session.expires_at)}</span>
                      <span className="ident-actions" data-label={t('identity.colActions')}>
                        <Button variant="danger" onClick={() => openSessionRevoke(session)}>
                          {t('identity.revoke')}
                        </Button>
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </section>
        </>
      )}

      {revokeTarget && (
        <Modal
          title={t('identity.revokeCertTitle')}
          closable={!revoking}
          onClose={() => {
            setRevokeTarget(null)
            setRevokePhrase('')
          }}
          footer={
            <>
              <Button
                variant="ghost"
                onClick={() => {
                  setRevokeTarget(null)
                  setRevokePhrase('')
                }}
                disabled={revoking}
              >
                {t('identity.cancel')}
              </Button>
              <Button
                variant="danger"
                onClick={confirmRevoke}
                disabled={revoking || revokePhrase.trim() !== revokePhraseWord}
              >
                {revoking ? t('identity.revoking') : t('identity.confirmRevoke')}
              </Button>
            </>
          }
        >
          <dl className="ident-target">
            <dt>{revokeTarget.domain === 'users' ? t('identity.targetUser') : t('identity.targetNode')}</dt>
            <dd>{revokeTarget.display}</dd>
            <dt>{t('identity.targetImpact')}</dt>
            <dd>
              {revokeTarget.domain === 'users'
                ? t('identity.targetAccessUsers')
                : revokeTarget.serial
                  ? t('identity.targetAccessNodeCert')
                  : t('identity.targetAccessNodes')}
            </dd>
            <dt>{t('identity.targetSerials')}</dt>
            <dd>{revokeTarget.serial || revokeTarget.row.serials.join(' · ') || '—'}</dd>
            <dt>{t('identity.targetIssuer')}</dt>
            <dd>
              {revokeTarget.domain === 'users'
                ? t('identity.issuerUsers')
                : t('identity.issuerNodes')}
            </dd>
          </dl>
          <p className="ident-consequence">
            {revokeTarget.domain === 'users'
              ? t('identity.impactUsers')
              : revokeTarget.serial
                ? t('identity.impactNodeCert')
                : t('identity.impactNodes')}
          </p>
          <Select
            label={t('identity.reason')}
            name="ident-revoke-reason"
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            options={REASONS.map((item) => ({ value: item.value, label: t(item.key) }))}
          />
          <Input
            label={t('identity.revokePhraseLabel', { phrase: revokePhraseWord })}
            name="ident-revoke-phrase"
            value={revokePhrase}
            onChange={(event) => setRevokePhrase(event.target.value)}
            placeholder={revokePhraseWord}
            autoComplete="off"
          />
        </Modal>
      )}

      {caAction && (
        <Modal
          title={
            caAction?.type === 'rotate'
              ? t('identity.caRotateTitle')
              : caAction?.type === 'activate'
                ? t('identity.caActivateTitle')
                : t('identity.caDecommissionTitle')
          }
          closable={!caBusy}
          onClose={() => !caBusy && setCaAction(null)}
          footer={
            <>
              <Button variant="ghost" onClick={() => setCaAction(null)} disabled={caBusy}>
                {t('identity.cancel')}
              </Button>
              <Button
                variant={caAction?.type === 'decommission' ? 'danger' : 'primary'}
                onClick={runCaAction}
                disabled={
                  caBusy ||
                  (caAction?.type === 'decommission' && caPhrase.trim() !== caPhraseWord)
                }
              >
                {caBusy ? t('identity.caWorking') : t('identity.caConfirm')}
              </Button>
            </>
          }
        >
          <p className="ident-hint">
            {caAction?.type === 'rotate'
              ? t('identity.caRotateMessage')
              : caAction?.type === 'activate'
                ? t('identity.caActivateMessage')
                : t('identity.caDecommissionMessage')}
          </p>
          {caAction?.root && (
            <dl className="ident-target">
              <dt>{t('identity.caRootId')}</dt>
              <dd className="td-mono">{caAction.root.id}</dd>
            </dl>
          )}
          {caAction?.type === 'decommission' && (
            <Input
              label={t('identity.decommissionPhraseLabel', { phrase: caPhraseWord })}
              name="ident-ca-phrase"
              value={caPhrase}
              onChange={(event) => setCaPhrase(event.target.value)}
              placeholder={caPhraseWord}
              autoComplete="off"
            />
          )}
        </Modal>
      )}

      {recoverTarget && (
        <Modal
          title={t('identity.recoverTitle')}
          width="580px"
          closable={!recoverIssuing}
          onClose={() => setRecoverTarget(null)}
          footer={
            <>
              <Button variant="ghost" onClick={() => setRecoverTarget(null)} disabled={recoverIssuing}>
                {t('identity.close')}
              </Button>
              <Button
                variant="primary"
                onClick={finishRecovery}
                disabled={!recoverIssued || loading}
              >
                {t('identity.refreshState')}
              </Button>
            </>
          }
        >
          <dl className="ident-target">
            <dt>{t('identity.targetNode')}</dt>
            <dd>
              {nodeName(recoverTarget.agentId, labels) === recoverTarget.agentId
                ? recoverTarget.agentId
                : `${nodeName(recoverTarget.agentId, labels)} · ${recoverTarget.agentId}`}
            </dd>
          </dl>
          <Input
            label={t('identity.cpUrl')}
            name="ident-recover-cp-url"
            value={recoverCpUrl}
            onChange={(event) => setRecoverCpUrl(event.target.value)}
          />
          <Input
            label={t('identity.storagerIp')}
            name="ident-recover-storager-ip"
            value={recoverStoragerIp}
            onChange={(event) => setRecoverStoragerIp(event.target.value)}
            placeholder={t('identity.storagerIpPlaceholder')}
          />
          <p className="ident-hint">{t('identity.storagerIpHint')}</p>
          <div className="ident-modal-action">
            <Button variant="primary" onClick={issueRecoveryToken} disabled={recoverIssuing}>
              {recoverIssuing
                ? t('identity.issuingToken')
                : recoverIssued
                  ? t('identity.reissueNodeToken')
                  : t('identity.issueNodeToken')}
            </Button>
          </div>
          {recoverIssued && (
            <>
              <div className="ident-recover-block">
                <div className="ident-recover-label">{t('identity.tokenLabel')}</div>
                <code className="ident-token">{recoverIssued.token}</code>
                <p className="ident-hint">
                  {t('identity.tokenExpires', { expires: formatTs(recoverIssued.expires_at) })}
                </p>
              </div>
              <div className="ident-recover-block">
                <div className="ident-recover-label">{t('identity.commandLabel')}</div>
                <CodeBlock code={recoverCommand} />
                <div className="ident-recover-actions">
                  <Button variant="ghost" onClick={() => copy('recover', recoverCommand)}>
                    {copiedKey === 'recover' ? t('identity.copied') : t('identity.copy')}
                  </Button>
                </div>
                <p className="ident-hint">{t('identity.recoverHint')}</p>
              </div>
            </>
          )}
        </Modal>
      )}

      {addNodeOpen && (
        <Modal
          title={t('identity.addNodeTitle')}
          width="580px"
          closable={!addNodeIssuing}
          onClose={() => setAddNodeOpen(false)}
          footer={
            <Button variant="ghost" onClick={() => setAddNodeOpen(false)} disabled={addNodeIssuing}>
              {t('identity.close')}
            </Button>
          }
        >
          <p className="ident-hint">{t('identity.addNodeIdentityHint')}</p>
          <Input
            label={t('identity.cpUrl')}
            name="ident-add-node-cp-url"
            value={addNodeCpUrl}
            onChange={(event) => setAddNodeCpUrl(event.target.value)}
          />
          <Input
            label={t('identity.storagerIp')}
            name="ident-add-node-storager-ip"
            value={addNodeStoragerIp}
            onChange={(event) => setAddNodeStoragerIp(event.target.value)}
            placeholder={t('identity.storagerIpPlaceholder')}
            required
          />
          <p className="ident-hint">{t('identity.storagerIpHint')}</p>
          <div className="ident-modal-action">
            <Button variant="primary" onClick={issueAddNodeToken} disabled={addNodeIssuing}>
              {addNodeIssuing ? t('identity.issuingToken') : t('identity.issueNodeToken')}
            </Button>
          </div>
          {addNodeIssued && (
            <>
              <div className="ident-recover-block">
                <div className="ident-recover-label">{t('identity.tokenLabel')}</div>
                <code className="ident-token">{addNodeIssued.token}</code>
                <p className="ident-hint">
                  {t('identity.tokenExpires', { expires: formatTs(addNodeIssued.expires_at) })}
                </p>
              </div>
              <div className="ident-recover-block">
                <div className="ident-recover-label">{t('identity.commandLabel')}</div>
                <CodeBlock code={addNodeCommand} />
                <div className="ident-recover-actions">
                  <Button variant="ghost" onClick={() => copy('add-node', addNodeCommand)}>
                    {copiedKey === 'add-node' ? t('identity.copied') : t('identity.copy')}
                  </Button>
                </div>
                <p className="ident-hint">{t('identity.addNodeHint')}</p>
              </div>
            </>
          )}
        </Modal>
      )}

      {tokenTarget && (
        <Modal
          title={t('identity.tokenRevokeTitle')}
          closable={!revokingToken}
          onClose={() => setTokenTarget(null)}
          footer={
            <>
              <Button variant="ghost" onClick={() => setTokenTarget(null)} disabled={revokingToken}>
                {t('identity.cancel')}
              </Button>
              <Button variant="danger" onClick={confirmTokenRevoke} disabled={revokingToken}>
                {revokingToken ? t('identity.revoking') : t('identity.confirmRevoke')}
              </Button>
            </>
          }
        >
          <p className="ident-consequence">
            {t('identity.tokenRevokeMessage', { name: tokenTarget.label })}
          </p>
        </Modal>
      )}

      {sessionTarget && (
        <Modal
          title={t('identity.sessionRevokeTitle')}
          closable={!revokingSession}
          onClose={() => setSessionTarget(null)}
          footer={
            <>
              <Button variant="ghost" onClick={() => setSessionTarget(null)} disabled={revokingSession}>
                {t('identity.cancel')}
              </Button>
              <Button variant="danger" onClick={confirmSessionRevoke} disabled={revokingSession}>
                {revokingSession ? t('identity.revoking') : t('identity.confirmRevoke')}
              </Button>
            </>
          }
        >
          <p className="ident-consequence">
            {t('identity.sessionRevokeMessage', { user: sessionTarget.user })}
          </p>
        </Modal>
      )}

      {mgmtOpen && (
        <Modal
          title={t('identity.managementTitle')}
          width="560px"
          closable={!mgmtIssuing}
          onClose={() => setMgmtOpen(false)}
          footer={
            mgmtIssued ? (
              <>
                <Button variant="ghost" onClick={() => copy('mgmt', mgmtIssued.token)}>
                  {copiedKey === 'mgmt' ? t('identity.copied') : t('identity.copy')}
                </Button>
                <Button variant="primary" onClick={() => setMgmtOpen(false)}>
                  {t('identity.saved')}
                </Button>
              </>
            ) : (
              <>
                <Button variant="ghost" onClick={() => setMgmtOpen(false)} disabled={mgmtIssuing}>
                  {t('identity.cancel')}
                </Button>
                <Button variant="primary" onClick={issueManagementToken} disabled={mgmtIssuing}>
                  {mgmtIssuing ? t('identity.generating') : t('identity.generate')}
                </Button>
              </>
            )
          }
        >
          {mgmtIssued ? (
            <div className="ident-recover-block">
              <div className="ident-recover-label">{t('identity.issuedTitle')}</div>
              <code className="ident-token">{mgmtIssued.token}</code>
              <p className="ident-hint">
                {t('identity.issuedHint', { expires: formatTs(mgmtIssued.expires_at) })}
              </p>
            </div>
          ) : (
            <p className="ident-consequence">{t('identity.managementIntro')}</p>
          )}
        </Modal>
      )}

      <ToastStack>
        {toast && (
          <Toast tone={toast.tone} message={toast.message} onClose={() => setToast(null)} />
        )}
      </ToastStack>
    </div>
  )
}
