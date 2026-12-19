import { useState, useEffect, useCallback, useRef } from 'react'
import { getOperations } from '../api/client'
import { useI18n } from '../i18n'
import Button from '../components/Button'
import Badge from '../components/Badge'
import EmptyState from '../components/EmptyState'
import ErrorBanner from '../components/ErrorBanner'
import Input from '../components/Input'
import { statusLabel } from '../statusLabels'
import './Operations.css'

export default function Operations() {
  const { t } = useI18n()
  const [entries, setEntries] = useState([])
  const [filter, setFilter] = useState('all')
  const [beforeCursor, setBeforeCursor] = useState(null)
  const [hasMore, setHasMore] = useState(true)
  const [expandedIds, setExpandedIds] = useState({})
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [filters, setFilters] = useState({
    agent_id: '', resource_kind: '', resource_id: '', actor: '', status: '', op: '',
  })
  const [query, setQuery] = useState('')
  const [moreOpen, setMoreOpen] = useState(false)
  const moreRef = useRef(null)
  const loadSeq = useRef(0)

  const load = useCallback(async (before = null, append = false, activeFilters = {}, activeQuery = '', activeCategory = 'all') => {
    const seq = ++loadSeq.current
    setLoading(true)
    setError(null)
    try {
      const queryFilters = {
        ...activeFilters,
        ...(activeCategory && activeCategory !== 'all' ? { category: activeCategory } : {}),
        ...(activeQuery.trim() ? { q: activeQuery.trim() } : {}),
      }
      const limit = 50
      const data = await getOperations(0, limit, null, 'desc', queryFilters, before)
      if (seq !== loadSeq.current) return
      const newEntries = data.entries || []
      if (append) {
        setEntries((prev) => [...prev, ...newEntries])
      } else {
        setEntries(newEntries)
      }
      const lastId = newEntries.length ? newEntries[newEntries.length - 1].id : null
      setBeforeCursor(lastId)
      setHasMore(newEntries.length === limit)
    } catch (e) {
      if (seq === loadSeq.current) setError(e.message)
    } finally {
      if (seq === loadSeq.current) setLoading(false)
    }
  }, [])

  useEffect(() => {
    const timer = setTimeout(() => load(null, false, filters, query, filter), 250)
    return () => clearTimeout(timer)
  }, [filters, query, filter, load])

  useEffect(() => {
    if (!moreOpen) return
    const onDown = (e) => {
      if (moreRef.current && !moreRef.current.contains(e.target)) setMoreOpen(false)
    }
    const onKey = (e) => {
      if (e.key === 'Escape') setMoreOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    window.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      window.removeEventListener('keydown', onKey)
    }
  }, [moreOpen])

  const loadMore = () => {
    if (beforeCursor != null) load(beforeCursor, true, filters, query, filter)
  }

  const emptyFilters = { agent_id: '', resource_kind: '', resource_id: '', actor: '', status: '', op: '' }
  const clearAll = () => {
    setQuery('')
    setFilters(emptyFilters)
  }
  const activeCount = Object.values(filters).filter(Boolean).length + (query.trim() ? 1 : 0)
  const extraCount = [filters.agent_id, filters.resource_id, filters.actor, filters.op].filter(Boolean).length
  const filtersEmpty = activeCount === 0

  const optionLabel = (label, value) =>
    t('operations.optionFormat', { label, value: value || t('operations.filterAll') })
  const filterValueLabel = (key, value) =>
    key === 'status' ? statusLabel(t, value) : value

  const activeChips = []
  if (query.trim()) {
    activeChips.push({
      key: 'q',
      label: t('operations.chipSearch', { value: query.trim() }),
      clear: () => setQuery(''),
    })
  }
  for (const [key, labelKey] of [
    ['status', 'filterStatus'],
    ['resource_kind', 'filterResourceKind'],
    ['agent_id', 'filterAgent'],
    ['resource_id', 'filterResourceId'],
    ['actor', 'filterActor'],
    ['op', 'filterOp'],
  ]) {
    if (!filters[key]) continue
    activeChips.push({
      key,
      label: optionLabel(t(`operations.${labelKey}`), filterValueLabel(key, filters[key])),
      clear: () => setFilters((p) => ({ ...p, [key]: '' })),
    })
  }

  const renderValue = (val) => {
    if (val === null || val === undefined) return '—'
    if (typeof val === 'object') return JSON.stringify(val)
    return String(val)
  }

  // 时间戳按浏览器本地时区展示；解析失败时回退原字符串
  const formatTs = (ts) => {
    const d = new Date(ts)
    return isNaN(d.getTime()) ? String(ts) : d.toLocaleString()
  }

  const EXCLUDE_KEYS = ['id', 'ts', 'op', 'status', 'client', 'actor']

  const TABS = [
    { key: 'all', label: t('operations.catAll') },
    { key: 'worker', label: t('operations.catWorker') },
    { key: 'agent', label: t('operations.catAgent') },
    { key: 'other', label: t('operations.catOther') },
  ]
  return (
    <div className="ops-page">
      <div className="page-header">
        <h2 className="page-title">{t('operations.title')}</h2>
        <div className="page-actions">
          <Button variant="ghost" onClick={() => load(null, false, filters, query, filter)} disabled={loading}>
            {loading ? t('common.refreshing') : t('common.refresh')}
          </Button>
        </div>
      </div>

      {error && <ErrorBanner message={error} onRetry={() => load(null, false, filters, query, filter)} />}

      <div className="ops-toolbar">
        <div className="ops-search-wrap">
          <svg className="ops-search-icon" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <circle cx="7" cy="7" r="4.5" stroke="currentColor" strokeWidth="1.4" />
            <path d="M10.5 10.5L14 14" stroke="currentColor" strokeWidth="1.4" />
          </svg>
          <input
            type="text"
            className="ops-search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={t('operations.searchPlaceholder')}
            aria-label={t('operations.searchPlaceholder')}
            autoComplete="off"
          />
          {query && (
            <button
              type="button"
              className="ops-search-clear"
              onClick={() => setQuery('')}
              aria-label={t('operations.clearSearch')}
            >
              ×
            </button>
          )}
        </div>
        <div className="ops-select-wrap">
          <select
            className="ops-select"
            value={filters.status}
            onChange={(e) => setFilters((p) => ({ ...p, status: e.target.value }))}
            aria-label={t('operations.filterStatus')}
          >
            {['', 'pending', 'ok', 'partial', 'failed', 'skipped'].map((v) => (
              <option key={v || 'all'} value={v}>
                {optionLabel(t('operations.filterStatus'), v ? statusLabel(t, v) : '')}
              </option>
            ))}
          </select>
          <span className="ops-select-arrow" aria-hidden="true">&#9660;</span>
        </div>
        <div className="ops-select-wrap">
          <select
            className="ops-select"
            value={filters.resource_kind}
            onChange={(e) => setFilters((p) => ({ ...p, resource_kind: e.target.value }))}
            aria-label={t('operations.filterResourceKind')}
          >
            {['', 'volume', 'port', 'subsystem', 'namespace', 'host', 'grant', 'port_link'].map((v) => (
              <option key={v || 'all'} value={v}>
                {optionLabel(t('operations.filterResourceKind'), v)}
              </option>
            ))}
          </select>
          <span className="ops-select-arrow" aria-hidden="true">&#9660;</span>
        </div>
        <div className="ops-more-wrap" ref={moreRef}>
          <button
            type="button"
            className={`ops-more-btn${extraCount > 0 ? ' has-active' : ''}`}
            onClick={() => setMoreOpen((o) => !o)}
            aria-expanded={moreOpen}
            aria-haspopup="dialog"
          >
            {t('operations.moreFilters')}
            {extraCount > 0 && <span className="ops-filter-count">{extraCount}</span>}
          </button>
          {moreOpen && (
            <div className="ops-more-panel" role="dialog" aria-label={t('operations.moreFilters')}>
              <div className="ops-more-grid">
                <Input label={t('operations.filterAgent')} name="ops_agent"
                  value={filters.agent_id}
                  onChange={(e) => setFilters((p) => ({ ...p, agent_id: e.target.value }))} />
                <Input label={t('operations.filterOp')} name="ops_op"
                  value={filters.op}
                  onChange={(e) => setFilters((p) => ({ ...p, op: e.target.value }))} />
                <Input label={t('operations.filterResourceId')} name="ops_resource"
                  value={filters.resource_id}
                  onChange={(e) => setFilters((p) => ({ ...p, resource_id: e.target.value }))} />
                <Input label={t('operations.filterActor')} name="ops_actor"
                  value={filters.actor}
                  onChange={(e) => setFilters((p) => ({ ...p, actor: e.target.value }))} />
              </div>
              <div className="ops-more-foot">
                <button type="button" className="ops-more-reset" onClick={clearAll} disabled={filtersEmpty}>
                  {t('operations.resetFilters')}
                </button>
                <Button variant="ghost" className="ops-more-done" onClick={() => setMoreOpen(false)}>
                  {t('operations.done')}
                </Button>
              </div>
            </div>
          )}
        </div>
      </div>

      {activeChips.length > 0 && (
        <div className="ops-active-filters">
          {activeChips.map((chip) => (
            <span className="ops-chip" key={chip.key}>
              {chip.label}
              <button
                type="button"
                onClick={chip.clear}
                aria-label={t('operations.removeFilter', { label: chip.label })}
              >
                ×
              </button>
            </span>
          ))}
          <button type="button" className="ops-clear-all" onClick={clearAll}>
            {t('operations.clearFilters')}
          </button>
        </div>
      )}

      <div className="ops-tabs" role="tablist" aria-label={t('operations.title')}>
        {TABS.map(({ key, label }) => (
          <button
            key={key}
            type="button"
            role="tab"
            aria-selected={filter === key}
            className={`ops-tab${filter === key ? ' active' : ''}`}
            onClick={() => setFilter(key)}
          >
            {label}
          </button>
        ))}
      </div>

      {loading && entries.length === 0 ? (
        <p className="page-loading">{t('common.loading')}</p>
      ) : entries.length === 0 ? (
        <EmptyState
          message={activeCount > 0 || filter !== 'all' ? t('operations.noMatch') : t('operations.noOps')}
        />
      ) : (
        <div className="ops-list">
          <div className="ops-list-head" aria-hidden="true">
            <span className="oe-id">{t('operations.colId')}</span>
            <span className="oe-ts">{t('operations.colTime')}</span>
            <span className="oe-op">{t('operations.filterOp')}</span>
            <span className="oe-actor">{t('operations.filterActor')}</span>
            <span className="oe-status">{t('operations.filterStatus')}</span>
            <span />
          </div>
          {entries.map((op) => {
            const detailKeys = Object.keys(op).filter(
              (k) => !EXCLUDE_KEYS.includes(k)
            )
            const open = !!expandedIds[op.id]
            const toggle = () => setExpandedIds((prev) => ({ ...prev, [op.id]: !prev[op.id] }))
            return (
              <div key={op.id} className={`ops-entry${open ? ' expanded' : ''}`}>
                <button
                  type="button"
                  className="ops-entry-header"
                  onClick={toggle}
                  aria-expanded={open}
                  title={t('operations.toggleDetails')}
                >
                  <span className="oe-id">#{op.id}</span>
                  <span className="oe-ts">{formatTs(op.ts)}</span>
                  <span className="oe-op">{op.op}</span>
                  <span className="oe-actor">{op.actor || op.client || '—'}</span>
                  <span className="oe-status">
                    <Badge>{statusLabel(t, op.status)}</Badge>
                  </span>
                  <span className="oe-chev" aria-hidden="true">{open ? '▾' : '▸'}</span>
                </button>
                {open && detailKeys.length > 0 && (
                  <div className="ops-entry-detail">
                    {detailKeys.map((k) => (
                      <span key={k} className="oed-item">
                        <span className="oed-key">{k}</span>
                        <span className="oed-val">{renderValue(op[k])}</span>
                      </span>
                    ))}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}

      {hasMore && entries.length > 0 && (
        <div className="ops-load-more">
          <Button variant="ghost" onClick={loadMore} disabled={loading}>
            {loading ? t('operations.loading') : t('operations.loadMore')}
          </Button>
        </div>
      )}
    </div>
  )
}
