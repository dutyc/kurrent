import { useState, useEffect, useCallback, useRef } from 'react'
import { getOperations } from '../api/client'
import { useI18n } from '../i18n'
import Button from '../components/Button'
import Badge from '../components/Badge'
import EmptyState from '../components/EmptyState'
import ErrorBanner from '../components/ErrorBanner'
import OperationsToolbar from '../components/OperationsToolbar'
import '../components/OperationsList.css'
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
    ++loadSeq.current
    setEntries([])
    setBeforeCursor(null)
    setHasMore(false)
    setLoading(true)
    setError(null)
    const timer = setTimeout(() => load(null, false, filters, query, filter), 250)
    return () => clearTimeout(timer)
  }, [filters, query, filter, load])

  const loadMore = () => {
    if (loading || beforeCursor == null) return
    load(beforeCursor, true, filters, query, filter)
  }

  const emptyFilters = { agent_id: '', resource_kind: '', resource_id: '', actor: '', status: '', op: '' }
  const clearAll = () => {
    setQuery('')
    setFilters(emptyFilters)
  }
  const activeCount = Object.values(filters).filter(Boolean).length + (query.trim() ? 1 : 0)
  const statusOptions = ['pending', 'ok', 'partial', 'failed', 'skipped']
  const resourceKindOptions = ['volume', 'port', 'subsystem', 'namespace', 'host', 'grant', 'port_link']
  const extraFields = [
    { key: 'agent_id', label: t('operations.filterAgent'), name: 'ops_agent' },
    { key: 'op', label: t('operations.filterOp'), name: 'ops_op' },
    { key: 'resource_id', label: t('operations.filterResourceId'), name: 'ops_resource' },
    { key: 'actor', label: t('operations.filterActor'), name: 'ops_actor' },
  ]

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

      <OperationsToolbar
        query={query}
        onQueryChange={setQuery}
        searchPlaceholder={t('operations.searchPlaceholder')}
        filters={filters}
        onFilterChange={(key, value) => setFilters((prev) => ({ ...prev, [key]: value }))}
        statusOptions={statusOptions}
        resourceKindOptions={resourceKindOptions}
        extraFields={extraFields}
        onClearAll={clearAll}
      />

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
        error ? null : (
          <EmptyState
            message={activeCount > 0 || filter !== 'all' ? t('operations.noMatch') : t('operations.noOps')}
          />
        )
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
