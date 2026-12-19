import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  agentSummary,
  attestationFailures,
  chainSummary,
  deviceSummary,
  windowModel,
  workerSummary,
} from '../api/dashboardStatus'
import { useI18n } from '../i18n'
import Card from '../components/Card'
import Badge from '../components/Badge'
import Divider from '../components/Divider'
import ErrorBanner from '../components/ErrorBanner'
import Button from '../components/Button'
import { statusLabel } from '../statusLabels'
import { useControlPlaneStatus } from '../useControlPlaneStatus'
import { useBootChecks } from '../useBootChecks'
import './Dashboard.css'

const OVERALL_VARIANT = { normal: 'ok', degraded: 'degraded', blocked: 'error', unknown: 'default' }
const OP_VARIANT = { ok: 'ok', started: 'degraded', error: 'error', failed: 'error', rejected: 'error', denied: 'error' }

function chainText(chain, t) {
  if (!chain) return ''
  if (chain.overall === 'unknown') return t('dashboard.chainUnknown')
  const parts = [t('dashboard.chainChecks', { count: chain.counted })]
  if (chain.failed > 0) parts.push(t('dashboard.chainFailed', { count: chain.failed }))
  if (chain.firmwares.length > 0) {
    parts.push(t('dashboard.chainFirmware', { items: chain.firmwares.join(' · ') }))
  }
  return parts.join(' · ')
}

function windowSub(win, t) {
  if (!win) return null
  const quota = win.max === null
    ? t('dashboard.quotaUnlimited', { admitted: win.admitted })
    : t('dashboard.quota', { admitted: win.admitted, max: win.max })
  if (win.open) return quota
  if (win.ttl === null) return t('dashboard.windowNever')
  return `${t('dashboard.windowLast', { ttl: win.ttl })} · ${quota}`
}

function formatTime(ts, locale) {
  const at = new Date(ts)
  return Number.isNaN(at.getTime())
    ? String(ts)
    : at.toLocaleString(locale, {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
      })
}

export default function Dashboard() {
  const { t, locale } = useI18n()
  const [now, setNow] = useState(() => Date.now())
  const {
    snapshot,
    serverErrors,
    requestError,
    checkedAt,
    loading,
    refreshing,
    refresh,
  } = useControlPlaneStatus()
  const {
    result: checksResult,
    requestError: checksError,
    refresh: refreshChecks,
  } = useBootChecks()
  const refreshAll = () => {
    refresh()
    refreshChecks()
  }
  const errors = [
    requestError && { key: 'common.statusLoadFailed', message: requestError },
    checksError && { key: 'common.statusLoadFailed', message: checksError },
    serverErrors.boot_assets && { key: 'dashboard.failedAssets', message: serverErrors.boot_assets },
    serverErrors.workers && { key: 'dashboard.failedWorkers', message: serverErrors.workers },
    serverErrors.devices && { key: 'dashboard.failedDevices', message: serverErrors.devices },
    serverErrors.agents && { key: 'dashboard.failedAgents', message: serverErrors.agents },
    serverErrors.enrollment_window && { key: 'dashboard.failedWindow', message: serverErrors.enrollment_window },
    serverErrors.recent_operations && { key: 'dashboard.failedOps', message: serverErrors.recent_operations },
  ].filter(Boolean)

  const result = checksResult
  const chain = chainSummary(result)
  const workers = snapshot?.workers ? workerSummary(snapshot.workers) : null
  const devices = snapshot?.devices ? deviceSummary(snapshot.devices) : null
  const agents = snapshot?.agents ? agentSummary(snapshot.agents) : null
  const win = snapshot ? windowModel(snapshot.window, now) : null
  const windowOpen = Boolean(snapshot?.window?.open)
  const windowClosesMs = windowOpen ? Date.parse(snapshot?.window?.closes_at || '') : NaN

  useEffect(() => {
    if (!windowOpen || !Number.isFinite(windowClosesMs)) return undefined
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [windowOpen, windowClosesMs])

  const windowExpired = windowOpen && Number.isFinite(windowClosesMs) && windowClosesMs <= now
  useEffect(() => {
    if (windowExpired) refresh()
  }, [windowExpired, refresh])
  const attestation = snapshot?.devices ? attestationFailures(snapshot.devices) : null
  const portDown = agents ? agents.portDown : null
  const winSub = windowSub(win, t)
  const ops = snapshot?.ops ?? null

  return (
    <div>
      <div className="dash-head">
        <h2 className="page-title">{t('dashboard.title')}</h2>
        <div className="dash-actions">
          <span className="dash-checked">
            {loading && !checkedAt
              ? t('dashboard.refreshing')
              : checkedAt && t('dashboard.updatedAt', { time: checkedAt.toLocaleTimeString(locale) })}
          </span>
          <Button variant="ghost" onClick={refreshAll} disabled={refreshing}>
            {refreshing ? t('dashboard.refreshing') : t('dashboard.refresh')}
          </Button>
        </div>
      </div>

      {errors.length > 0 && (
        <ErrorBanner
          message={errors.map((error) => t(error.key, { message: error.message })).join(' · ')}
          onRetry={refreshAll}
        />
      )}
      {loading && !result && <p className="page-loading">{t('common.loading')}</p>}

      {result && (
        <div className="dash-chain">
          <Badge variant={OVERALL_VARIANT[chain.overall]}>
            {t(`assets.overall.${chain.overall}`)}
          </Badge>
          <span className="dash-chain-stage">{t('dashboard.chainStage')}</span>
          <span className="dash-chain-text">{chainText(chain, t)}</span>
          <Link className="dash-chain-go" to="/boot">{t('dashboard.viewChain')}</Link>
        </div>
      )}

      <div className="stat-grid">
        <Card className="stat-card">
          <span className="stat-value">{workers ? `${workers.ready}/${workers.total}` : '—'}</span>
          <span className="stat-label">{t('dashboard.workerReady')}</span>
          {workers && (
            <span className="stat-sub">{t('dashboard.workerNotReady', { n: workers.notReady })}</span>
          )}
        </Card>

        <Card className="stat-card">
          <span className="stat-value">{devices ? devices.total : '—'}</span>
          <span className="stat-label">{t('dashboard.devicePool')}</span>
          {devices && (
            <span className="stat-sub">
              {t('dashboard.deviceBreakdown', {
                pooled: devices.pooled,
                bound: devices.bound,
                revoked: devices.revoked,
              })}
            </span>
          )}
        </Card>

        <Card className="stat-card">
          <span className="stat-value">
            {win?.open ? win.minutes : '—'}
            {win?.open && <span className="stat-unit">{t('dashboard.minutes')}</span>}
          </span>
          <span className="stat-label-row">
            <span className="stat-label">{t('dashboard.registration')}</span>
            {win && (
              <Badge variant={win.open ? 'ok' : 'degraded'}>
                {win.open ? t('dashboard.windowOpen') : t('dashboard.windowClosed')}
              </Badge>
            )}
          </span>
          {winSub && <span className="stat-sub">{winSub}</span>}
        </Card>

        <Card className="stat-card">
          <span className="stat-value">{agents ? `${agents.healthy}/${agents.total}` : '—'}</span>
          <span className="stat-label">{t('dashboard.storageNodes')}</span>
          {agents && (
            <span className="stat-sub">
              {t('dashboard.tlsReady', { ready: agents.tlsReady, total: agents.tlsTotal })}
            </span>
          )}
        </Card>
      </div>

      {snapshot && (
        <div className="dash-anoms">
          <Link to="/devices" className={attestation > 0 ? 'hot' : ''}>
            {t('dashboard.anomAttestation', { count: attestation ?? '—' })}
          </Link>
          <Link to="/agents" className={portDown > 0 ? 'hot' : ''}>
            {t('dashboard.anomPort', { count: portDown ?? '—' })}
          </Link>
        </div>
      )}

      <Divider>{t('dashboard.recentOps')}</Divider>

      {loading && !ops ? (
        <p className="page-loading">{t('common.loading')}</p>
      ) : ops && ops.length === 0 ? (
        <p className="page-muted">{t('dashboard.noOps')}</p>
      ) : ops && (
        <>
          <div className="dash-ops-list">
            {ops.map((op) => {
              const workerExists = op.worker_id && snapshot?.workers?.some((w) => w.worker_id === op.worker_id)
              return (
                <div key={op.id} className="dash-ops-row">
                  <span className="dash-ops-id">#{op.id}</span>
                  <span className="dash-ops-ts">{formatTime(op.ts, locale)}</span>
                  <span className="dash-ops-type">{op.op}</span>
                  <Badge variant={OP_VARIANT[op.status] || 'default'}>
                    {statusLabel(t, op.status)}
                  </Badge>
                  {op.worker_id && (
                    workerExists ? (
                      <Link to={`/workers/${op.worker_id}`} className="dash-ops-link">
                        {t('dashboard.workerRef', { id: op.worker_id })}
                      </Link>
                    ) : (
                      <span className="dash-ops-worker-gone" title={t('dashboard.workerGone')}>
                        {t('dashboard.workerRef', { id: op.worker_id })}
                      </span>
                    )
                  )}
                </div>
              )
            })}
          </div>
          <div className="dash-ops-more">
            <Link to="/operations">{t('dashboard.viewAll')}</Link>
          </div>
        </>
      )}
    </div>
  )
}
