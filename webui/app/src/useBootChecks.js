import { useCallback, useEffect, useRef, useState } from 'react'
import { getBootChecks } from './api/client'
import { applyBootChecksSnapshot } from './api/bootChecks'

export const BOOT_CHECKS_POLL_MS = 5000

export function useBootChecks({ intervalMs = BOOT_CHECKS_POLL_MS } = {}) {
  const [result, setResult] = useState(null)
  const [requestError, setRequestError] = useState('')
  const [checkedAt, setCheckedAt] = useState(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(true)
  const stateRef = useRef({ result: null, etag: '' })
  const mountedRef = useRef(true)
  const inFlightRef = useRef(null)
  const pendingRefreshRef = useRef(false)

  const run = useCallback(async ({ manual = false, queue = false } = {}) => {
    if (inFlightRef.current) {
      if (manual || queue) {
        pendingRefreshRef.current = true
        if (manual) setRefreshing(true)
      }
      return inFlightRef.current
    }
    if (manual || !stateRef.current.result) setRefreshing(true)
    const fetchOnce = async () => {
      try {
        const response = await getBootChecks({ etag: stateRef.current.etag })
        if (!mountedRef.current) return
        if (response.notModified) {
          if (response.etag) stateRef.current.etag = response.etag
        } else {
          const next = applyBootChecksSnapshot(response.data)
          stateRef.current.result = next
          stateRef.current.etag = response.etag || ''
          if (next) setResult(next)
        }
        setRequestError('')
        setCheckedAt(new Date())
      } catch (err) {
        if (!mountedRef.current) return
        setRequestError(err?.message || String(err))
      }
    }
    const task = (async () => {
      try {
        do {
          pendingRefreshRef.current = false
          await fetchOnce()
        } while (pendingRefreshRef.current && mountedRef.current)
      } finally {
        if (mountedRef.current) {
          setLoading(false)
          setRefreshing(false)
        }
      }
    })()
    inFlightRef.current = task
    try {
      await task
    } finally {
      if (inFlightRef.current === task) inFlightRef.current = null
    }
    return task
  }, [])

  const refresh = useCallback(() => run({ manual: true, queue: true }), [run])

  useEffect(() => {
    mountedRef.current = true
    run()
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') run()
    }, intervalMs)
    const onVisibility = () => {
      if (document.visibilityState === 'visible') run({ queue: true })
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      mountedRef.current = false
      clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [run, intervalMs])

  return { result, requestError, checkedAt, loading, refreshing, refresh }
}
