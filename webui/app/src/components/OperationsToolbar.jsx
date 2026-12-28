import { useEffect, useRef, useState } from 'react'
import { useI18n } from '../i18n'
import { statusLabel } from '../statusLabels'
import Button from './Button'
import Input from './Input'
import './OperationsToolbar.css'

export default function OperationsToolbar({
  query,
  onQueryChange,
  searchPlaceholder,
  filters,
  onFilterChange,
  statusOptions = [],
  resourceKindOptions = [],
  extraFields = [],
  onClearAll,
}) {
  const { t } = useI18n()
  const [moreOpen, setMoreOpen] = useState(false)
  const moreRef = useRef(null)

  useEffect(() => {
    if (!moreOpen) return undefined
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

  const optionLabel = (label, value) =>
    t('operations.optionFormat', { label, value: value || t('operations.filterAll') })

  const activeChips = []
  if (query.trim()) {
    activeChips.push({
      key: 'q',
      label: t('operations.chipSearch', { value: query.trim() }),
      clear: () => onQueryChange(''),
    })
  }
  if (filters.status) {
    activeChips.push({
      key: 'status',
      label: optionLabel(t('operations.filterStatus'), statusLabel(t, filters.status)),
      clear: () => onFilterChange('status', ''),
    })
  }
  if (filters.resource_kind) {
    activeChips.push({
      key: 'resource_kind',
      label: optionLabel(t('operations.filterResourceKind'), filters.resource_kind),
      clear: () => onFilterChange('resource_kind', ''),
    })
  }
  for (const field of extraFields) {
    if (!filters[field.key]) continue
    activeChips.push({
      key: field.key,
      label: optionLabel(field.label, filters[field.key]),
      clear: () => onFilterChange(field.key, ''),
    })
  }
  const extraCount = extraFields.filter((field) => filters[field.key]).length
  const filtersEmpty = activeChips.length === 0

  return (
    <>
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
            onChange={(e) => onQueryChange(e.target.value)}
            placeholder={searchPlaceholder}
            aria-label={searchPlaceholder}
            autoComplete="off"
          />
          {query && (
            <button
              type="button"
              className="ops-search-clear"
              onClick={() => onQueryChange('')}
              aria-label={t('operations.clearSearch')}
            >
              ×
            </button>
          )}
        </div>
        <div className="ops-select-wrap">
          <select
            className="ops-select"
            value={filters.status || ''}
            onChange={(e) => onFilterChange('status', e.target.value)}
            aria-label={t('operations.filterStatus')}
          >
            <option value="">{optionLabel(t('operations.filterStatus'), '')}</option>
            {statusOptions.map((value) => (
              <option key={value} value={value}>
                {optionLabel(t('operations.filterStatus'), statusLabel(t, value))}
              </option>
            ))}
          </select>
          <span className="ops-select-arrow" aria-hidden="true">&#9660;</span>
        </div>
        <div className="ops-select-wrap">
          <select
            className="ops-select"
            value={filters.resource_kind || ''}
            onChange={(e) => onFilterChange('resource_kind', e.target.value)}
            aria-label={t('operations.filterResourceKind')}
          >
            <option value="">{optionLabel(t('operations.filterResourceKind'), '')}</option>
            {resourceKindOptions.map((value) => (
              <option key={value} value={value}>
                {optionLabel(t('operations.filterResourceKind'), value)}
              </option>
            ))}
          </select>
          <span className="ops-select-arrow" aria-hidden="true">&#9660;</span>
        </div>
        {extraFields.length > 0 && (
          <div className="ops-more-wrap" ref={moreRef}>
            <button
              type="button"
              className={`ops-more-btn${extraCount > 0 ? ' has-active' : ''}`}
              onClick={() => setMoreOpen((open) => !open)}
              aria-expanded={moreOpen}
              aria-haspopup="dialog"
            >
              {t('operations.moreFilters')}
              {extraCount > 0 && <span className="ops-filter-count">{extraCount}</span>}
            </button>
            {moreOpen && (
              <div className="ops-more-panel" role="dialog" aria-label={t('operations.moreFilters')}>
                <div className="ops-more-grid">
                  {extraFields.map((field) => (
                    <Input
                      key={field.key}
                      label={field.label}
                      name={field.name}
                      value={filters[field.key] || ''}
                      onChange={(e) => onFilterChange(field.key, e.target.value)}
                    />
                  ))}
                </div>
                <div className="ops-more-foot">
                  <button
                    type="button"
                    className="ops-more-reset"
                    onClick={onClearAll}
                    disabled={filtersEmpty}
                  >
                    {t('operations.resetFilters')}
                  </button>
                  <Button variant="ghost" className="ops-more-done" onClick={() => setMoreOpen(false)}>
                    {t('operations.done')}
                  </Button>
                </div>
              </div>
            )}
          </div>
        )}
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
          <button type="button" className="ops-clear-all" onClick={onClearAll}>
            {t('operations.clearFilters')}
          </button>
        </div>
      )}
    </>
  )
}
