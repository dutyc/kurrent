import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { evidenceParts } from '../api/bootStatus'
import { useI18n } from '../i18n'
import ErrorBanner from '../components/ErrorBanner'
import Button from '../components/Button'
import { statusLabel } from '../statusLabels'
import { useBootChecks } from '../useBootChecks'
import './BootChain.css'

function nodeReason(node, t) {
  if (node.health && node.health !== 'ok') {
    return t('assets.nodeReason.health', { health: statusLabel(t, node.health) })
  }
  if (!node.hasPort) return t('assets.nodeReason.noPort')
  return t('assets.nodeReason.portDown', { port: node.port || '—' })
}

function StateBadge({ status, t }) {
  return <span className={`boot-badge boot-badge-${status}`}>{t(`assets.status.${status}`)}</span>
}

function Evidence({ parts }) {
  return (
    <span className="boot-evidence">
      {parts.map((part, index) => (
        <span key={`${part.text}:${index}`}>
          {index > 0 && <span className="boot-sep">·</span>}
          {part.mono ? <code>{part.text}</code> : part.text}
        </span>
      ))}
    </span>
  )
}

function FirmwareCaps({ firmwares, t }) {
  return (
    <div className="boot-caps">
      {firmwares.map((firmware) => (
        <div className="boot-caps-group" key={firmware.file}>
          <div className="boot-caps-head">
            <code>{firmware.file}</code>
            <span className={`boot-file-state boot-file-${firmware.fileStatus}`}>
              {t(`assets.state.${firmware.fileStatus}`)}
            </span>
            {firmware.capsTotal > 0 && (
              <span className="boot-caps-count">
                {t('assets.evidence.firmwareCaps', {
                  present: firmware.capsPresent,
                  total: firmware.capsTotal,
                })}
              </span>
            )}
          </div>
          <ul className="boot-caps-list">
            {(firmware.capabilities || []).map((capability) => {
              const key = `assets.capabilities.${capability.id}`
              const translated = t(key)
              return (
                <li key={capability.id} className={capability.present ? 'boot-cap-ok' : 'boot-cap-missing'}>
                  <span className="boot-cap-mark" aria-hidden="true">{capability.present ? '✓' : '×'}</span>
                  {translated === key ? capability.label : translated}
                </li>
              )
            })}
          </ul>
        </div>
      ))}
    </div>
  )
}

function Detail({ check, t, locale }) {
  const detail = check.detail || {}
  const rows = []
  let fix = null
  const join = locale === 'zh-CN' ? '、' : ', '

  if (check.id === 'firmware') {
    if (!detail.declared) {
      rows.push(t('assets.cause.firmwareUndeclared'))
      fix = 'assets.fix.firmwareFile'
    } else {
      const items = detail.firmwares?.length ? detail.firmwares : [{
        file: detail.file,
        fileStatus: detail.fileStatus,
        hostPath: detail.hostPath,
        missing: detail.missing,
      }]
      let fileFix = false
      for (const it of items) {
        if (it.fileStatus === 'incomplete') {
          rows.push(t('assets.cause.firmwareCaps', {
            file: it.file,
            caps: (it.missing || []).join(join),
          }))
          continue
        }
        const key = {
          missing: 'firmwareMissing',
          empty: 'firmwareEmpty',
          rejected: 'firmwareRejected',
        }[it.fileStatus]
        if (key) {
          rows.push(t(`assets.cause.${key}`, { file: it.file, hostPath: it.hostPath }))
          fileFix = true
        }
      }
      if (rows.length) fix = fileFix ? 'assets.fix.firmwareFile' : 'assets.fix.firmwareCaps'
    }
  }

  if (check.id === 'service') {
    if (detail.issues?.length) {
      rows.push(
        <ul className="boot-issue-list" key="issues">
          {detail.issues.map((file) => (
            <li key={file.file}>
              <code>{file.file}</code>
              <span className={`boot-file-state boot-file-${file.status}`}>
                {t(`assets.state.${file.status}`)}
              </span>
              {file.host_path && <span className="boot-issue-path">{file.host_path}</span>}
            </li>
          ))}
        </ul>
      )
      fix = 'assets.fix.chainFile'
    }
    if (detail.menuStatus !== 'ok') {
      rows.push(t('assets.cause.menuUnavailable'))
      if (!fix) fix = 'assets.fix.menu'
    }
    if (detail.unreachable?.length) {
      rows.push(t('assets.cause.unreachable', { files: detail.unreachable.join(join) }))
      if (!fix) fix = 'assets.fix.static'
    }
    if (detail.probe_code) {
      const key = `assets.probe.${detail.probe_code}`
      const translated = t(key)
      if (translated !== key) rows.push(translated)
    }
  }

  if (check.id === 'dataPlane') {
    if (!detail.total) {
      rows.push(t('assets.cause.agentsNone'))
    } else {
      rows.push(
        <ul className="boot-issue-list" key="down">
          {detail.down.map((node) => (
            <li key={node.id}>
              <code>{node.id}</code>
              <span className="boot-issue-path">{nodeReason(node, t)}</span>
            </li>
          ))}
        </ul>
      )
    }
    fix = 'assets.fix.dataPlane'
  }

  if (check.id === 'workers') {
    const nodes = detail.notReady
      .map((worker) => {
        const label = t(`assets.readiness.${worker.readiness}`)
        return `${worker.id}（${label}）`
      })
      .join(join)
    rows.push(t(detail.ready === 0 ? 'assets.cause.workersNone' : 'assets.cause.workersPartial', {
      nodes,
    }))
    fix = 'assets.fix.workers'
  }

  if (check.id === 'secureBoot') {
    if (!detail.manifestMatches) rows.push(t('assets.cause.secureBootManifest'))
    if (!detail.portMatches) rows.push(t('assets.cause.secureBootPort'))
    if (!detail.caPresent) rows.push(t('assets.cause.secureBootCa'))
    else if (!detail.caMatches) rows.push(t('assets.cause.secureBootCaMismatch'))
    fix = 'assets.fix.secureBoot'
  }

  return (
    <div className="boot-detail">
      {rows.map((row, index) =>
        typeof row === 'string' ? (
          <p className="boot-cause" key={`cause:${index}`}>{row}</p>
        ) : (
          row
        )
      )}
      {fix && (
        <p className="boot-fix">
          <span className="boot-fix-label">{t('assets.fixLabel')}</span>
          {t(fix)}
          {fix === 'assets.fix.workers' && (
            <Link className="boot-fix-link" to="/workers">
              {t('assets.fixGo.workers')} →
            </Link>
          )}
          {fix === 'assets.fix.dataPlane' && (
            <Link className="boot-fix-link" to="/agents">
              {t('assets.fixGo.dataPlane')} →
            </Link>
          )}
        </p>
      )}
    </div>
  )
}

function hasDetailPanel(check) {
  if (check.status === 'blocked' || check.status === 'degraded') return true
  return check.status === 'unknown' && check.id === 'service' && Boolean(check.detail?.probe_code)
}

export default function BootChain() {
  const { t, locale } = useI18n()
  const { result, requestError, checkedAt, loading, refreshing, refresh } = useBootChecks()
  const [expanded, setExpanded] = useState(() => new Set())
  const initializedRef = useRef(false)
  const serverErrors = result?.errors || {}
  const errors = [
    requestError && { key: 'common.statusLoadFailed', message: requestError },
    serverErrors.boot_assets && { key: 'assets.loadFailed', message: serverErrors.boot_assets },
    serverErrors.agents && { key: 'assets.agentsFailed', message: serverErrors.agents },
    serverErrors.workers && { key: 'assets.workersFailed', message: serverErrors.workers },
    serverErrors.devices && { key: 'assets.devicesFailed', message: serverErrors.devices },
    serverErrors.probes && { key: 'assets.probesFailed', message: serverErrors.probes },
  ].filter(Boolean)

  useEffect(() => {
    if (!result || initializedRef.current) return
    initializedRef.current = true
    setExpanded(new Set(
      result.checks
        .filter((check) => hasDetailPanel(check))
        .map((check) => check.id)
    ))
  }, [result])

  const summary = result
    ? result.overall === 'unknown'
      ? t('assets.summary.unknown')
      : result.overall === 'normal'
        ? t('assets.summary.normal', { count: result.counted })
        : t(`assets.summary.${result.overall}`, {
          count: result.counted,
          failed: result.counted - result.normal,
        })
    : ''

  const toggleExpanded = (id) => {
    setExpanded((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  return (
    <div>
      <div className="boot-head">
        <h2 className="page-title">{t('assets.title')}</h2>
        <div className="boot-actions">
          <Button variant="ghost" onClick={() => refresh()} disabled={refreshing}>
            {refreshing ? t('common.refreshing') : t('assets.refresh')}
          </Button>
        </div>
      </div>

      {errors.length > 0 && (
        <ErrorBanner
          message={errors.map((error) => t(error.key, { message: error.message })).join(' · ')}
          onRetry={() => refresh()}
        />
      )}
      {loading && !result && <p className="page-loading">{t('common.loading')}</p>}

      {result && (
        <>
          <div className="boot-summary-strip">
            <StateBadge status={result.overall} t={t} />
            <span className="boot-summary-text">
              <strong>{t('assets.title')}</strong> · {summary}
            </span>
            {checkedAt && (
              <span className="boot-summary-time">
                {t('assets.checkedAt', { time: checkedAt.toLocaleTimeString(locale) })}
              </span>
            )}
          </div>

          <div className="boot-stats">
            <div className="boot-stat">
              <div className="boot-stat-label">{t('assets.stats.total')}</div>
              <div className="boot-stat-val">{result.counted}</div>
              <div className="boot-stat-sub">{t('assets.stats.totalSub')}</div>
            </div>
            <div className="boot-stat">
              <div className="boot-stat-label">{t('assets.stats.normal')}</div>
              <div className="boot-stat-val">{result.normal}</div>
              <div className="boot-stat-sub">{t('assets.stats.normalSub')}</div>
            </div>
            <div className="boot-stat">
              <div className="boot-stat-label">{t('assets.stats.failed')}</div>
              <div className="boot-stat-val">{result.counted - result.normal}</div>
              <div className="boot-stat-sub">{t('assets.stats.failedSub')}</div>
            </div>
          </div>

          <div className="boot-table">
            <div className="boot-table-head">
              <span>{t('assets.board.label')}</span>
              <span>{t('assets.table.check')}</span>
              <span>{t('assets.table.evidence')}</span>
              <span />
            </div>
            {result.checks.map((check) => {
              const detail = hasDetailPanel(check)
              const firmwareCaps = check.id === 'firmware' && Boolean(check.detail?.declared)
              const expandable = detail || firmwareCaps
              const open = expandable && expanded.has(check.id)
              const toggle = () => toggleExpanded(check.id)
              return (
                <div className={`boot-row boot-row-${check.status}${open ? ' open' : ''}`} key={check.id}>
                  <div
                    className={`boot-row-main${expandable ? ' boot-row-expandable' : ''}`}
                    {...(expandable ? {
                      role: 'button',
                      tabIndex: 0,
                      'aria-expanded': open,
                      title: t('assets.expandHint'),
                      onClick: toggle,
                      onKeyDown: (e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault()
                          toggle()
                        }
                      },
                    } : {})}
                  >
                    <StateBadge status={check.status} t={t} />
                    <div className="boot-check-name">{t(`assets.checks.${check.id}`)}</div>
                    <Evidence parts={evidenceParts(check, t, locale)} />
                    <span className="boot-chev">{expandable ? '›' : ''}</span>
                  </div>
                  {open && (
                    <div className="boot-row-detail">
                      {detail && <Detail check={check} t={t} locale={locale} />}
                      {firmwareCaps && (
                        <FirmwareCaps firmwares={check.detail.firmwares || []} t={t} />
                      )}
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        </>
      )}
    </div>
  )
}
