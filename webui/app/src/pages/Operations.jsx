import { useState, useEffect, useCallback, useRef } from 'react'
import { getOperations } from '../api/client'
import { useI18n } from '../i18n'
import Button from '../components/Button'
import Badge from '../components/Badge'
import EmptyState from '../components/EmptyState'
import Input from '../components/Input'
import Select from '../components/Select'
import './Operations.css'

export default function Operations() {
  const { t } = useI18n()
  const [entries, setEntries] = useState([])
  const [filter, setFilter] = useState('all')
  const [cursor, setCursor] = useState(0)
  const [hasMore, setHasMore] = useState(true)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [filters, setFilters] = useState({
    agent_id: '', resource_kind: '', resource_id: '', actor: '', status: '', op: '',
  })
  const [appliedFilters, setAppliedFilters] = useState({
    agent_id: '', resource_kind: '', resource_id: '', actor: '', status: '', op: '',
  })
  const loadSeq = useRef(0)

  // 分类：带 worker_id 归 worker；带 agent/agent_id 归 agent；其余归 other
  const catOf = (op) =>
    op.worker_id ? 'worker' : (op.agent || op.agent_id) ? 'agent' : 'other'

  const load = useCallback(async (since = 0, append = false, activeFilters = {}) => {
    const seq = ++loadSeq.current
    setLoading(true)
    setError(null)
    try {
      const data = await getOperations(since, 50, null, null, activeFilters)
      if (seq !== loadSeq.current) return
      const newEntries = data.entries || []
      const reversed = [...newEntries].reverse()
      if (append) {
        setEntries((prev) => [...reversed, ...prev])
      } else {
        setEntries(reversed)
      }
      const nextCursor = data.next_cursor ?? since + newEntries.length
      setCursor(nextCursor)
      setHasMore(newEntries.length === 50)
    } catch (e) {
      if (seq === loadSeq.current) setError(e.message)
    } finally {
      if (seq === loadSeq.current) setLoading(false)
    }
  }, [])

  useEffect(() => {
    load(0, false, {})
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const loadMore = () => {
    if (cursor > 0) load(cursor, true, appliedFilters)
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

  const EXCLUDE_KEYS = ['id', 'ts', 'op', 'status', 'client']

  // 各分类计数（按当前已加载条目统计）
  const counts = { worker: 0, agent: 0, other: 0 }
  for (const op of entries) counts[catOf(op)]++

  const TABS = [
    { key: 'all', label: t('operations.catAll') },
    { key: 'worker', label: `${t('operations.catWorker')} (${counts.worker})` },
    { key: 'agent', label: `${t('operations.catAgent')} (${counts.agent})` },
    { key: 'other', label: `${t('operations.catOther')} (${counts.other})` },
  ]
  const filtered = filter === 'all' ? entries : entries.filter((op) => catOf(op) === filter)

  return (
    <div>
      <h2 className="page-title">{t('operations.title')}</h2>

      {error && <p className="page-error">{error}</p>}

      <div className="ops-filters">
        <Input label={t('operations.filterAgent')} name="ops_agent"
          value={filters.agent_id}
          onChange={(e) => setFilters((p) => ({ ...p, agent_id: e.target.value }))} />
        <Select label={t('operations.filterResourceKind')} name="ops_kind"
          value={filters.resource_kind}
          onChange={(e) => setFilters((p) => ({ ...p, resource_kind: e.target.value }))}
          options={[
            { value: '', label: t('operations.filterAll') },
            ...['volume', 'port', 'subsystem', 'namespace', 'host', 'grant', 'port_link']
              .map((k) => ({ value: k, label: k })),
          ]} />
        <Input label={t('operations.filterResourceId')} name="ops_resource"
          value={filters.resource_id}
          onChange={(e) => setFilters((p) => ({ ...p, resource_id: e.target.value }))} />
        <Input label={t('operations.filterActor')} name="ops_actor"
          value={filters.actor}
          onChange={(e) => setFilters((p) => ({ ...p, actor: e.target.value }))} />
        <Select label={t('operations.filterStatus')} name="ops_status"
          value={filters.status}
          onChange={(e) => setFilters((p) => ({ ...p, status: e.target.value }))}
          options={[
            { value: '', label: t('operations.filterAll') },
            ...['pending', 'ok', 'partial', 'failed', 'skipped']
              .map((v) => ({ value: v, label: v })),
          ]} />
        <Input label={t('operations.filterOp')} name="ops_op"
          value={filters.op}
          onChange={(e) => setFilters((p) => ({ ...p, op: e.target.value }))} />
        <Button onClick={() => {
          setAppliedFilters(filters)
          load(0, false, filters)
        }}>{t('operations.applyFilters')}</Button>
        <Button variant="ghost" onClick={() => {
          const empty = { agent_id: '', resource_kind: '', resource_id: '', actor: '', status: '', op: '' }
          setFilters(empty)
          setAppliedFilters(empty)
          load(0, false, empty)
        }}>{t('operations.clearFilters')}</Button>
      </div>

      {loading && entries.length === 0 ? (
        <p className="page-loading">{t('common.loading')}</p>
      ) : entries.length === 0 ? (
        <EmptyState message={t('operations.noOps')} />
      ) : (
        <>
          <div className="ops-tabs">
            {TABS.map(({ key, label }) => (
              <button
                key={key}
                className={`ops-tab${filter === key ? ' active' : ''}`}
                onClick={() => setFilter(key)}
              >
                {label}
              </button>
            ))}
          </div>

          {filtered.length === 0 ? (
            <EmptyState message={t('operations.noOps')} />
          ) : (
            <div className="ops-list">
              {filtered.map((op) => {
                const detailKeys = Object.keys(op).filter(
                  (k) => !EXCLUDE_KEYS.includes(k)
                )
                return (
                  <div key={op.id} className="ops-entry">
                    <div className="ops-entry-header">
                      <span className="oe-id">#{op.id}</span>
                      <span className="oe-ts">{formatTs(op.ts)}</span>
                      <span className="oe-op">{op.op}</span>
                      <Badge>{op.status}</Badge>
                      <span className="oe-client">{op.client}</span>
                    </div>
                    {detailKeys.length > 0 && (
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
        </>
      )}

      {hasMore && entries.length > 0 && (
        <div className="ops-load-more">
          <Button variant="ghost" onClick={loadMore} disabled={loading}>
            {loading ? t('operations.loading') : t('operations.loadMore')}
          </Button>
          <span className="ops-cursor">cursor={cursor}</span>
        </div>
      )}
    </div>
  )
}
