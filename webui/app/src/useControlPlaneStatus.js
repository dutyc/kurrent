import { useCallback, useEffect, useRef, useState } from 'react'
import { getControlPlaneStatus } from './api/client'
import { applyStatusSnapshot } from './statusSnapshot'

export const CONTROL_PLANE_STATUS_POLL_MS = 15000

export function useControlPlaneStatus({ intervalMs = CONTROL_PLANE_STATUS_POLL_MS } = {}) {
  const [snapshot, setSnapshot] = useState(null)
  const [serverErrors, setServerErrors] = useState({})
  const [requestError, setRequestError] = useState('')
  const [checkedAt, setCheckedAt] = useState(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(true)
  const stateRef = useRef({ snapshot: null, etag: '', serverErrors: {} })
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
    if (manual || !stateRef.current.snapshot) setRefreshing(true)
    const fetchOnce = async () => {
      try {
        const result = await getControlPlaneStatus({ etag: stateRef.current.etag })
        if (!mountedRef.current) return
        if (result.notModified) {
          if (result.etag) stateRef.current.etag = result.etag
        } else {
          const next = applyStatusSnapshot(stateRef.current.snapshot, result.data)
          stateRef.current.snapshot = next
          stateRef.current.etag = result.etag || ''
          stateRef.current.serverErrors = result.data?.errors || {}
          setSnapshot(next)
          setServerErrors(stateRef.current.serverErrors)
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

  return { snapshot, serverErrors, requestError, checkedAt, loading, refreshing, refresh }
}
