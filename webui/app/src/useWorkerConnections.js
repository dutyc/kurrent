import { useCallback, useEffect, useRef, useState } from 'react'
import { getWorkerConnectionStatus } from './api/client'

export const WORKER_CONNECTION_POLL_MS = 5000

export function useWorkerConnections({ intervalMs = WORKER_CONNECTION_POLL_MS } = {}) {
  const [result, setResult] = useState(null)
  const [requestError, setRequestError] = useState('')
  const [checkedAt, setCheckedAt] = useState(null)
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
        const response = await getWorkerConnectionStatus({ etag: stateRef.current.etag })
        if (!mountedRef.current) return
        if (response.notModified) {
          if (response.etag) stateRef.current.etag = response.etag
        } else {
          const data = response.data && typeof response.data === 'object' ? response.data : null
          stateRef.current.result = data
          stateRef.current.etag = response.etag || ''
          if (data) setResult(data)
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
        if (mountedRef.current) setRefreshing(false)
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

  return { result, requestError, checkedAt, refreshing, refresh }
}
