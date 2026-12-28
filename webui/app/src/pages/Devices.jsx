import { useState, useEffect, useCallback, useRef } from 'react'
import { Link } from 'react-router-dom'
import {
  getDevices,
  createDevice,
  importDevices,
  unbindDevice,
  batchBindPreview,
  batchBind,
  getEnrollmentWindow,
  openEnrollmentWindow,
  closeEnrollmentWindow,
  getEnforcement,
  setEnforcement,
  approveDeviceBaseline,
  setDeviceBootFirmware,
  getWorkers,
  batchCreateWorkers,
  getOperations,
} from '../api/client'
import { useI18n } from '../i18n'
import { createWizardRequestGuard, emptyWizardPreview, switchedWizardMode } from '../api/devicesWizard'
import Button from '../components/Button'
import Input from '../components/Input'
import Select from '../components/Select'
import Badge from '../components/Badge'
import ConfirmAction from '../components/ConfirmAction'
import EmptyState from '../components/EmptyState'
import ErrorBanner from '../components/ErrorBanner'
import Modal from '../components/Modal'
import Toast, { ToastStack } from '../components/Toast'
import { readinessLabel } from '../statusLabels'
import { reasonLabel } from '../api/errorCodes'
import { chunkCounts } from '../api/workerCreate'
import './Devices.css'

const STATE_OPTIONS = (t) => [
  { value: 'all', label: t('devices.stateAll') },
  { value: 'pooled', label: t('devices.statePooled') },
  { value: 'bound', label: t('devices.stateBound') },
  { value: 'revoked', label: t('devices.stateRevoked') },
]

// 注册窗口 TTL 选项：上限来自声明 spec.registration.windowMaxTtlMinutes（随 GET 返回的 limits）
const TTL_VALUES = (max) => {
  const upper = Number.isFinite(max) && max > 0 ? max : DEFAULT_MAX_TTL_MINUTES
  const values = [5, 15, 30, 60].filter((v) => v <= upper)
  if (!values.includes(upper)) values.push(upper)
  return values.sort((a, b) => a - b)
}
const TTL_OPTIONS = (t, max) =>
  TTL_VALUES(max).map((v) => ({ value: String(v), label: t('devices.regWindow.ttlUnit', { n: v }) }))

// 缺省上限（limits 未加载时的回退，与 schema 默认值一致）
const DEFAULT_MAX_DEVICES_UPPER = 1000
const DEFAULT_MAX_TTL_MINUTES = 60

// 解析配对清单：每行 mac, worker_id[, manufacturer, product, serial, uuid]（逗号/制表符分隔，# 注释行忽略）
function parseManifestLines(text) {
  const lines = text
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith('#'))
  const pairs = []
  for (const line of lines) {
    const cols = line.split(/[,\t]/).map((c) => c.trim())
    if (cols.length < 2 || !cols[0] || !cols[1]) {
      throw new Error(`line: ${line}`)
    }
    pairs.push({
      mac: cols[0],
      worker_id: cols[1],
      manufacturer: cols[2] || undefined,
      product: cols[3] || undefined,
      serial: cols[4] || undefined,
      uuid: cols[5] || undefined,
    })
  }
  return pairs
}

// 解析 MAC/WorkerID 清单：每行一个，忽略空行与 # 注释
function parseColumnLines(text) {
  return text
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith('#'))
}

function readFile(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result || ''))
    reader.onerror = () => reject(new Error('file read failed'))
    reader.readAsText(file)
  })
}

export default function Devices() {
  const { t } = useI18n()
  const [devices, setDevices] = useState([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [stateFilter, setStateFilter] = useState('all')
  const [filter, setFilter] = useState('')
  const [expanded, setExpanded] = useState(null)
  const [copiedMac, setCopiedMac] = useState(null) // 复制反馈：当前已复制的 MAC

  // ===== 绑定记录（展开详情时按 mac 拉取审计） =====
  const [bindings, setBindings] = useState(null) // null = 未加载/加载中
  const [bindingsError, setBindingsError] = useState(null)

  // ===== 部署注册窗口（平台密钥写入 + TPM AK/指纹认领） + TPM 证明强制开关 =====
  const [regWindow, setRegWindow] = useState(null) // null = 未加载；{ open, opened_at, ttl_minutes, closes_at, remaining_seconds, max_devices, admitted, remaining_devices, quota_exhausted, platform_enrolled }
  const [openWindowModal, setOpenWindowModal] = useState(false)
  const [windowBusy, setWindowBusy] = useState(false)
  const [windowError, setWindowError] = useState(null)
  const [regWindowLoadError, setRegWindowLoadError] = useState(null)
  const [enforcementLoadError, setEnforcementLoadError] = useState(null)
  const [ttlChoice, setTtlChoice] = useState('30')
  const [maxChoice, setMaxChoice] = useState('') // 放行额度（台），'' = 不限
  const [countdown, setCountdown] = useState(0) // 本地逐秒递减的剩余秒数（以服务端 remaining_seconds 为基准）
  const [enforcement, setEnforcementState] = useState(null)
  const [enforcementBusy, setEnforcementBusy] = useState(false)
  const [mismatchOnly, setMismatchOnly] = useState(false)
  const [approveError, setApproveError] = useState(null) // { mac, message }
  const [firmwareBusy, setFirmwareBusy] = useState(null)
  const [firmwareError, setFirmwareError] = useState(null) // { mac, message }
  const windowLimits = regWindow?.limits || {}
  const maxDevicesUpper = windowLimits.max_devices ?? DEFAULT_MAX_DEVICES_UPPER
  const maxTtlMinutes = windowLimits.ttl_minutes_max ?? DEFAULT_MAX_TTL_MINUTES
  const windowStatusError = windowError || regWindowLoadError || enforcementLoadError
  const ttlValues = TTL_VALUES(maxTtlMinutes)
  const ttlValue = ttlValues.includes(Number(ttlChoice)) ? ttlChoice : String(ttlValues[ttlValues.length - 1])

  // ===== 注册 / 导入 =====
  const [showRegister, setShowRegister] = useState(false)
  const [registering, setRegistering] = useState(false)
  const [registerError, setRegisterError] = useState(null)
  const [regForm, setRegForm] = useState({ mac: '', uuid: '', manufacturer: '', product: '', serial: '', boot_firmware: 'snponly' })
  const [showImport, setShowImport] = useState(false)
  const [importing, setImporting] = useState(false)
  const [importText, setImportText] = useState('')
  const [importError, setImportError] = useState(null)
  const [importResult, setImportResult] = useState(null)

  // ===== 批量解绑 =====
  const [unbindMode, setUnbindMode] = useState(false)
  const [selected, setSelected] = useState([])
  const [anchor, setAnchor] = useState(null)
  const [unbinding, setUnbinding] = useState(false)
  const [unbindError, setUnbindError] = useState(null)
  const [toast, setToast] = useState(null)
  const [refreshing, setRefreshing] = useState(false)
  const [wizLoading, setWizLoading] = useState(false)
  const [drawerUnbindBusy, setDrawerUnbindBusy] = useState(false)
  const drawerRef = useRef(null)

  // ===== 绑定向导 =====
  const [wizardOpen, setWizardOpen] = useState(false)
  const [wizardMode, setWizardMode] = useState('graphical')
  const [manifestText, setManifestText] = useState('')
  const [preview, setPreview] = useState(null)
  const [manifestPairs, setManifestPairs] = useState(null) // 预览锁定的清单快照：执行只使用它
  const [result, setResult] = useState(null)
  const [wizardBusy, setWizardBusy] = useState(false)
  const [wizardError, setWizardError] = useState(null)
  // ===== 图形化顺序分配（向导数据独立于页面状态过滤） =====
  const [wizDevices, setWizDevices] = useState([])
  const [workers, setWorkers] = useState([])
  const [allocDevSel, setAllocDevSel] = useState([])
  const [allocWkSel, setAllocWkSel] = useState([])
  const [allocDevFilter, setAllocDevFilter] = useState('')
  const [allocWkFilter, setAllocWkFilter] = useState('')
  const [pendingAlloc, setPendingAlloc] = useState(null) // 锁定分配：{ macs, worker_ids, created }
  const [wizardAutoCreated, setWizardAutoCreated] = useState(0)
  const wizardReq = useRef(null)
  const wizardBodyRef = useRef(null)
  const wizardSheetRef = useRef(null)
  if (wizardReq.current === null) wizardReq.current = createWizardRequestGuard()

  const wizardHasWork =
    !result &&
    (wizardAutoCreated > 0 ||
      (wizardMode === 'manifest'
        ? manifestText.trim().length > 0
        : allocDevSel.length > 0 || allocWkSel.length > 0))
  const allocNeed = wizardMode === 'graphical' ? Math.max(0, allocDevSel.length - allocWkSel.length) : 0

  const devicesSeq = useRef(0)
  const bindingsSeq = useRef(0)

  const fetchDevices = useCallback(async () => {
    const seq = ++devicesSeq.current
    try {
      const data = await getDevices(stateFilter)
      if (seq !== devicesSeq.current) return
      setDevices(Array.isArray(data) ? data : [])
      setError(null)
    } catch (e) {
      if (seq === devicesSeq.current) setError(e.message)
    } finally {
      if (seq === devicesSeq.current) setLoading(false)
    }
  }, [stateFilter])

  useEffect(() => {
    fetchDevices()
    return () => {
      ++devicesSeq.current
    }
  }, [fetchDevices])

  const fetchRegistrationWindow = useCallback(async () => {
    try {
      const res = await getEnrollmentWindow()
      setRegWindow(res)
      setCountdown(res.open ? res.remaining_seconds : 0)
      setRegWindowLoadError(null)
    } catch (e) {
      setRegWindowLoadError(e.message)
    }
  }, [])

  const fetchEnforcement = useCallback(async () => {
    try {
      const res = await getEnforcement()
      setEnforcementState(res.enabled)
      setEnforcementLoadError(null)
    } catch (e) {
      setEnforcementLoadError(e.message)
    }
  }, [])

  const reloadAll = useCallback(async () => {
    setRefreshing(true)
    try {
      await Promise.all([fetchDevices(), fetchRegistrationWindow(), fetchEnforcement()])
    } finally {
      setRefreshing(false)
    }
  }, [fetchDevices, fetchRegistrationWindow, fetchEnforcement])

  // 复制 MAC 到剪贴板（1.5s 内显示 ✓ 反馈；剪贴板不可用时静默忽略）
  const copyMac = async (e, mac) => {
    e.stopPropagation()
    try {
      await navigator.clipboard.writeText(mac)
      setCopiedMac(mac)
      setTimeout(() => setCopiedMac((m) => (m === mac ? null : m)), 1500)
    } catch {
      /* 剪贴板不可用（非 HTTPS/权限拒绝）：忽略 */
    }
  }

  // 绑定记录：按事件类型过滤后取最新一页（desc 为最新在前），避免被其它审计挤出窗口
  const fetchBindings = useCallback(async (mac) => {
    const seq = ++bindingsSeq.current
    setBindings(null)
    setBindingsError(null)
    try {
      const [binds, unbinds] = await Promise.all([
        getOperations(0, 500, mac, 'desc', { op: 'device.bind' }),
        getOperations(0, 500, mac, 'desc', { op: 'device.unbind' }),
      ])
      if (seq !== bindingsSeq.current) return
      const entries = [...(binds.entries || []), ...(unbinds.entries || [])]
        .sort((a, b) => Number(b.id) - Number(a.id))
      setBindings(entries)
    } catch (e) {
      if (seq === bindingsSeq.current) setBindingsError(e.message)
    }
  }, [])

  useEffect(() => {
    fetchRegistrationWindow()
    fetchEnforcement()
  }, [fetchRegistrationWindow, fetchEnforcement])

  // 窗口开启期间每秒递减倒计时；归零后重新拉取（后端 TTL 到期懒计算关闭）
  useEffect(() => {
    if (!regWindow?.open) return undefined
    const iv = setInterval(() => setCountdown((c) => c - 1), 1000)
    return () => clearInterval(iv)
  }, [regWindow?.open])

  useEffect(() => {
    if (regWindow?.open && countdown <= 0) fetchRegistrationWindow()
  }, [countdown, regWindow?.open, fetchRegistrationWindow])

  // 统一窗口开启期间每 10s 重拉：已放行数与平台注册清单都会随设备上报增长
  useEffect(() => {
    if (!regWindow?.open) return undefined
    const iv = setInterval(() => {
      fetchRegistrationWindow()
      if (!unbindMode && !wizardOpen) fetchDevices()
    }, 10000)
    return () => clearInterval(iv)
  }, [regWindow?.open, fetchRegistrationWindow, fetchDevices, unbindMode, wizardOpen])

  // 开启部署注册窗口：一次授权覆盖平台密钥写入与设备认领（TTL 到期自动关闭；额度用尽即停）
  const handleOpenWindow = async () => {
    setWindowBusy(true)
    setWindowError(null)
    const maxDevices = maxChoice === '' ? null : Number(maxChoice)
    if (maxDevices !== null && (!Number.isInteger(maxDevices) || maxDevices < 1 || maxDevices > maxDevicesUpper)) {
      setWindowError(t('devices.regWindow.maxInvalid', { max: maxDevicesUpper }))
      setWindowBusy(false)
      return
    }
    try {
      const res = await openEnrollmentWindow(Number(ttlValue), maxDevices)
      setRegWindow(res)
      setCountdown(res.remaining_seconds || 0)
      setOpenWindowModal(false)
    } catch (e) {
      setWindowError(e.message)
    } finally {
      setWindowBusy(false)
    }
  }

  // 提前关闭部署注册窗口：窗口期外不再注册、认领或写入平台密钥
  const handleCloseWindow = async () => {
    setWindowBusy(true)
    setWindowError(null)
    try {
      await closeEnrollmentWindow()
      await fetchRegistrationWindow()  // 保留 limits（关闭后的表单按声明上限收敛）
      setCountdown(0)
    } catch (e) {
      setWindowError(e.message)
    } finally {
      setWindowBusy(false)
    }
  }

  // 切换 TPM 证明强制开关：开启后 /boot-vars 只向通过证明的已绑定设备下发
  const handleToggleEnforcement = async () => {    setEnforcementBusy(true)
    setWindowError(null)
    try {
      const res = await setEnforcement(!enforcement)
      setEnforcementState(res.enabled)
    } catch (e) {
      setWindowError(e.message)
    } finally {
      setEnforcementBusy(false)
    }
  }

  // 批准新平台基线：写入最近一次证明上报的 PCR 摘要，设备下次启动按新基线校验
  const handleApproveBaseline = async (mac) => {
    setApproveError(null)
    try {
      await approveDeviceBaseline(mac)
      await fetchDevices()
    } catch (e) {
      setApproveError({ mac, message: e.message })
    }
  }

  // 切换设备首跳固件（snponly / full）：已绑定时后端同步重投影 DHCP 标签
  const handleSetFirmware = async (mac, bootFirmware) => {
    setFirmwareBusy(mac)
    setFirmwareError(null)
    try {
      await setDeviceBootFirmware(mac, bootFirmware)
      await fetchDevices()
    } catch (e) {
      setFirmwareError({ mac, message: e.message })
    } finally {
      setFirmwareBusy(null)
    }
  }

  const handleCheck = (e, d) => {
    e.preventDefault()
    e.stopPropagation()
    if (e.shiftKey && anchor) {
      const idx1 = filtered.findIndex((x) => x.mac === anchor)
      const idx2 = filtered.findIndex((x) => x.mac === d.mac)
      if (idx1 >= 0 && idx2 >= 0) {
        const [lo, hi] = idx1 <= idx2 ? [idx1, idx2] : [idx2, idx1]
        const macs = filtered.slice(lo, hi + 1).map((x) => x.mac)
        setSelected((prev) => Array.from(new Set([...prev, ...macs])))
      }
    } else {
      setSelected((prev) =>
        prev.includes(d.mac) ? prev.filter((m) => m !== d.mac) : [...prev, d.mac]
      )
    }
    setAnchor(d.mac)
  }

  const closeDrawer = () => {
    ++bindingsSeq.current
    setExpanded(null)
    setBindings(null)
    setBindingsError(null)
    setDrawerUnbindBusy(false)
  }

  const openWizardForDevice = (mac) => {
    closeDrawer()
    openWizard()
    setAllocDevSel([mac])
  }

  const handleUnbindFromDrawer = async (mac) => {
    setDrawerUnbindBusy(true)
    try {
      await unbindDevice(mac)
      setToast({ tone: 'ok', message: t('devices.unbind.singleToast', { mac }) })
      closeDrawer()
      await fetchDevices()
    } catch (e) {
      setToast({ tone: 'error', message: e.message })
    } finally {
      setDrawerUnbindBusy(false)
    }
  }

  const toggleExpand = (d) => {
    if (expanded === d.mac) {
      closeDrawer()
      return
    }
    setExpanded(d.mac)
    fetchBindings(d.mac)
  }

  useEffect(() => {
    if (!expanded || wizardOpen || showRegister || showImport || openWindowModal) return undefined
    const onKey = (e) => {
      if (e.key === 'Escape') {
        if (document.querySelector('.confirm-overlay')) return
        closeDrawer()
        return
      }
      if (e.key !== 'Tab') return
      const panel = drawerRef.current
      if (!panel) return
      const items = panel.querySelectorAll(
        'button:not(:disabled), a[href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled)'
      )
      if (items.length === 0) return
      const first = items[0]
      const last = items[items.length - 1]
      const active = document.activeElement
      if (e.shiftKey) {
        if (active === first || active === panel || !panel.contains(active)) {
          e.preventDefault()
          last.focus()
        }
      } else if (active === last) {
        e.preventDefault()
        first.focus()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [expanded, wizardOpen, showRegister, showImport, openWindowModal])

  useEffect(() => {
    if (!expanded) return
    drawerRef.current?.focus()
  }, [expanded])

  const toggleUnbind = () => {
    const next = !unbindMode
    setUnbindMode(next)
    setSelected([])
    setAnchor(null)
    setUnbindError(null)
  }

  const handleUnbind = async () => {
    if (selected.length === 0) return
    setUnbinding(true)
    setUnbindError(null)
    const ok = []
    const failed = []
    for (const mac of selected) {
      try {
        await unbindDevice(mac)
        ok.push(mac)
      } catch (e) {
        failed.push({ mac, error: e.message })
      }
    }
    setToast({
      tone: failed.length > 0 ? 'error' : 'ok',
      message: t('devices.unbind.resultToast', { ok: ok.length, fail: failed.length }),
      items: failed.map((f) => ({ label: f.mac, detail: f.error || '' })),
    })
    setSelected([])
    setAnchor(null)
    setExpanded(null)
    setBindings(null)
    await fetchDevices()
    setUnbinding(false)
  }

  const handleRegister = async (e) => {
    e.preventDefault()
    setRegistering(true)
    setRegisterError(null)
    const body = { mac: regForm.mac.trim(), boot_firmware: regForm.boot_firmware }
    ;['uuid', 'manufacturer', 'product', 'serial'].forEach((k) => {
      if (regForm[k].trim()) body[k] = regForm[k].trim()
    })
    try {
      await createDevice(body)
      setRegForm({ mac: '', uuid: '', manufacturer: '', product: '', serial: '', boot_firmware: 'snponly' })
      setShowRegister(false)
      setToast({ tone: 'ok', message: t('devices.registeredToast', { mac: body.mac }) })
      await fetchDevices()
    } catch (err) {
      setRegisterError(err.message)
    } finally {
      setRegistering(false)
    }
  }

  const handleImport = async (e) => {
    e.preventDefault()
    const entries = parseColumnLines(importText).map((line) => {
      const cols = line.split(/[,\t]/).map((c) => c.trim())
      const entry = { mac: cols[0] }
      if (cols[1]) entry.uuid = cols[1]
      if (cols[2]) entry.manufacturer = cols[2]
      if (cols[3]) entry.product = cols[3]
      if (cols[4]) entry.serial = cols[4]
      return entry
    })
    if (entries.length === 0) {
      setImportError(t('devices.importEmpty'))
      return
    }
    setImporting(true)
    setImportError(null)
    setImportResult(null)
    try {
      const res = await importDevices(entries)
      setImportResult(res)
      setImportText('')
      setToast({
        tone: 'ok',
        message: t('devices.importedToast', { n: (res.created || []).length }),
      })
      await fetchDevices()
    } catch (err) {
      setImportError(err.message)
    } finally {
      setImporting(false)
    }
  }

  // ===== 绑定向导 =====
  // 向导数据：全量设备（不受页面状态过滤影响）+ Worker 列表
  const fetchWizardData = async () => {
    setWizLoading(true)
    try {
      const [devs, wks] = await Promise.all([getDevices('all'), getWorkers()])
      setWizDevices(Array.isArray(devs) ? devs : [])
      setWorkers(Array.isArray(wks) ? wks : [])
    } catch (e) {
      setWizardError(e.message)
    } finally {
      setWizLoading(false)
    }
  }

  const wizardBody = () => parseManifestLines(manifestText)

  const bumpWizardRequest = () => wizardReq.current.begin()

  const isCurrentWizardRequest = (seq) => wizardReq.current.isCurrent(seq)

  const applyWizardPreview = (state) => {
    setPreview(state.preview)
    setManifestPairs(state.manifestPairs)
    setPendingAlloc(state.pendingAlloc)
    setResult(state.result)
    setWizardError(state.wizardError)
  }

  const resetWizardPreview = () => {
    const seq = bumpWizardRequest()
    setWizardBusy(false)
    applyWizardPreview(emptyWizardPreview())
    return seq
  }

  const switchWizardMode = (mode) => {
    const state = switchedWizardMode(mode)
    bumpWizardRequest()
    setWizardBusy(false)
    setWizardMode(state.wizardMode)
    applyWizardPreview(state)
  }

  const openWizard = () => {
    if (unbindMode) {
      setUnbindMode(false)
      setSelected([])
      setAnchor(null)
      setUnbindError(null)
    }
    setWizardOpen(true)
    setWizardMode('graphical')
    setManifestText('')
    resetWizardPreview()
    setAllocDevSel([])
    setAllocWkSel([])
    setWizardAutoCreated(0)
    setAllocDevFilter('')
    setAllocWkFilter('')
    fetchWizardData()
  }

  const closeWizard = () => {
    setWizardOpen(false)
    resetWizardPreview()
  }

  useEffect(() => {
    if (!wizardOpen || showRegister || showImport) return undefined
    const onKey = (e) => {
      if (e.key === 'Escape' && !wizardBusy) {
        if (document.querySelector('.confirm-overlay')) return
        if (!wizardHasWork) closeWizard()
        return
      }
      if (e.key !== 'Tab') return
      const sheet = wizardSheetRef.current
      if (!sheet) return
      const items = sheet.querySelectorAll(
        'button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href], [tabindex]:not([tabindex="-1"])'
      )
      if (items.length === 0) return
      const first = items[0]
      const last = items[items.length - 1]
      const active = document.activeElement
      if (e.shiftKey) {
        if (active === first || active === sheet || !sheet.contains(active)) {
          e.preventDefault()
          last.focus()
        }
      } else if (active === last) {
        e.preventDefault()
        first.focus()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [wizardOpen, wizardBusy, showRegister, showImport, wizardHasWork])

  useEffect(() => {
    if (!wizardOpen) return
    wizardBodyRef.current?.scrollTo({ top: 0 })
  }, [wizardOpen, preview, result])

  useEffect(() => {
    if (!wizardOpen) return
    wizardSheetRef.current?.focus()
  }, [wizardOpen])

  // 清单文本变化后旧预览与审批对象失效，必须重新预览
  const clearManifestPreview = () => {
    resetWizardPreview()
  }

  // 固定按入池时间（first_seen）升序：设备列表/绑定向导的指代顺序（“从上往下第 N 台”）；无 first_seen 排最后
  const byPoolOrder = (d) => {
    const t = Date.parse(d.first_seen)
    return Number.isFinite(t) ? t : Number.MAX_SAFE_INTEGER
  }

  // 注册窗口倒计时 mm:ss 格式化
  const fmtCountdown = (sec) => {
    const m = Math.floor(Math.max(0, sec) / 60)
    const s = Math.max(0, sec) % 60
    return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
  }

  // 图形化：池中未绑定设备（与主列表同序，按入池时间）+ 未绑定设备、可接收绑定的 Worker
  const allocDevices = wizDevices
    .filter((d) => d.state === 'pooled')
    .sort((a, b) => byPoolOrder(a) - byPoolOrder(b))
  const allocWorkers = workers.filter((w) => !w.bound_device)
  const visibleAllocDevs = allocDevices.filter((d) => {
    const term = allocDevFilter.toLowerCase()
    return !term || (d.mac || '').toLowerCase().includes(term)
  })
  const visibleAllocWk = allocWorkers.filter((w) => {
    const term = allocWkFilter.toLowerCase()
    return !term || (w.worker_id || '').toLowerCase().includes(term)
  })

  const toggleAllocDev = (mac) => {
    resetWizardPreview()
    setAllocDevSel((prev) => (prev.includes(mac) ? prev.filter((m) => m !== mac) : [...prev, mac]))
  }

  const toggleAllocWk = (id) => {
    resetWizardPreview()
    setAllocWkSel((prev) => (prev.includes(id) ? prev.filter((w) => w !== id) : [...prev, id]))
  }

  const toggleAllocDevAll = () => {
    resetWizardPreview()
    const allChecked = visibleAllocDevs.every((d) => allocDevSel.includes(d.mac))
    setAllocDevSel((prev) =>
      allChecked
        ? prev.filter((m) => !visibleAllocDevs.some((d) => d.mac === m))
        : Array.from(new Set([...prev, ...visibleAllocDevs.map((d) => d.mac)]))
    )
  }

  const toggleAllocWkAll = () => {
    resetWizardPreview()
    const allChecked =
      visibleAllocWk.length > 0 && visibleAllocWk.every((w) => allocWkSel.includes(w.worker_id))
    setAllocWkSel((prev) =>
      allChecked
        ? prev.filter((id) => !visibleAllocWk.some((w) => w.worker_id === id))
        : [...prev, ...visibleAllocWk.filter((w) => !prev.includes(w.worker_id)).map((w) => w.worker_id)]
    )
  }

  const handlePreview = async () => {
    const seq = resetWizardPreview()
    setWizardBusy(true)
    try {
      if (wizardMode === 'manifest') {
        const pairs = wizardBody()
        if (pairs.length === 0) {
          setWizardError(t('devices.wizard.manifestEmpty'))
          return
        }
        const res = await batchBindPreview({ mode: 'manifest', pairs })
        if (!isCurrentWizardRequest(seq)) return
        setManifestPairs(pairs)
        setPreview(res)
      } else {
        // 图形化顺序分配：设备按列表顺序，worker 按勾选顺序；不足时由系统生成 12 位编号并自动补建
        const macs = allocDevSel
        if (macs.length === 0) {
          setWizardError(t('devices.wizard.allocEmptyError'))
          return
        }
        let workerIds = [...allocWkSel].slice(0, macs.length)
        let created = 0
        const need = macs.length - workerIds.length
        if (need > 0) {
          const createdIds = []
          const failures = []
          for (const chunk of chunkCounts(need)) {
            try {
              const res = await batchCreateWorkers({ count: chunk })
              if (!isCurrentWizardRequest(seq)) return
              for (const item of res.succeeded || []) createdIds.push(item.worker_id)
              for (const item of res.failed || []) failures.push(item)
            } catch (err) {
              failures.push({ error: err.message, code: err.code || '', params: err.params || {} })
              break
            }
          }
          if (createdIds.length > 0) {
            setPendingAlloc({
              macs,
              worker_ids: [...workerIds, ...createdIds],
              created: createdIds.length,
            })
            setAllocWkSel((prev) => [
              ...prev,
              ...createdIds.filter((id) => !prev.includes(id)),
            ])
            setWizardAutoCreated((prev) => prev + createdIds.length)
            await fetchWizardData()
          }
          if (failures.length > 0) {
            const first = failures[0]
            throw new Error(reasonLabel(t, { code: first.code, params: first.params, reason: first.error || '' }))
          }
          created = createdIds.length
          workerIds = workerIds.concat(createdIds)
        }
        setPendingAlloc({ macs, worker_ids: workerIds, created })
        const res = await batchBindPreview({ mode: 'sequential', macs, worker_ids: workerIds })
        if (!isCurrentWizardRequest(seq)) return
        setPreview(res)
      }
    } catch (err) {
      if (isCurrentWizardRequest(seq)) setWizardError(err.message)
    } finally {
      if (isCurrentWizardRequest(seq)) setWizardBusy(false)
    }
  }

  const handleBackToEdit = () => {
    // 预览阶段可能已补建 Worker：返回时带入本次分配，避免再次预览重复补建
    if (wizardMode === 'graphical' && pendingAlloc?.created > 0) {
      setAllocWkSel(pendingAlloc.worker_ids.slice(0, pendingAlloc.macs.length))
      fetchWizardData()
    }
    resetWizardPreview()
  }

  const handleExecute = async () => {
    const seq = bumpWizardRequest()
    setWizardBusy(true)
    setWizardError(null)
    try {
      let body
      if (wizardMode === 'manifest') {
        if (!manifestPairs) {
          setWizardError(t('devices.wizard.allocPreviewFirst'))
          return
        }
        body = { mode: 'manifest', pairs: manifestPairs }
      } else {
        if (!pendingAlloc) {
          setWizardError(t('devices.wizard.allocPreviewFirst'))
          return
        }
        body = { mode: 'sequential', macs: pendingAlloc.macs, worker_ids: pendingAlloc.worker_ids }
      }
      const res = await batchBind(body)
      if (!isCurrentWizardRequest(seq)) return
      setResult(res)
      await fetchDevices()
      if (expanded) await fetchBindings(expanded)
      setToast({
        tone: res.failed?.length > 0 ? 'error' : 'ok',
        message: t('devices.wizard.resultTitle') + ` · ${t('devices.wizard.okCount', { n: res.succeeded?.length || 0 })}`,
      })
    } catch (err) {
      if (isCurrentWizardRequest(seq)) setWizardError(err.message)
    } finally {
      if (isCurrentWizardRequest(seq)) setWizardBusy(false)
    }
  }

  // 结果页重试：graphical 模式沿用锁定的分配（不重复补建），manifest 重新解析
  const handleRetry = async () => {
    if (wizardMode === 'graphical' && pendingAlloc) {
      const seq = bumpWizardRequest()
      setWizardBusy(true)
      setWizardError(null)
      setPreview(null)
      setResult(null)
      try {
        const res = await batchBindPreview({
          mode: 'sequential',
          macs: pendingAlloc.macs,
          worker_ids: pendingAlloc.worker_ids,
        })
        if (!isCurrentWizardRequest(seq)) return
        setPreview(res)
      } catch (err) {
        if (isCurrentWizardRequest(seq)) setWizardError(err.message)
      } finally {
        if (isCurrentWizardRequest(seq)) setWizardBusy(false)
      }
      return
    }
    await handlePreview()
  }

  const mismatchFields = (m) => (m?.fingerprint_mismatch?.fields || []).join(', ')
  const mismatchTitle = (m) => {
    const fields = mismatchFields(m)
    return fields
      ? t('devices.wizard.mismatchReason', { reason: fields })
      : t('devices.wizard.mismatchTag')
  }

  const handleExport = () => {
    try {
      const rows = [
        ['mac', 'worker_id', 'category', 'reason'],
        ...(preview?.matched || []).map((m) => [m.mac, m.worker_id, 'matched', mismatchFields(m)]),
        ...(preview?.conflicts || []).map((c) => [c.mac, c.worker_id, 'conflict', c.reason]),
        ...(preview?.not_found || []).map((n) => [n.mac, n.worker_id, 'not_found', n.reason]),
      ]
      const tsv = rows.map((r) => r.join('\t')).join('\n')
      const blob = new Blob([tsv], { type: 'text/tab-separated-values;charset=utf-8' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `bind-preview-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.tsv`
      a.click()
      URL.revokeObjectURL(url)
    } catch (err) {
      setWizardError(t('devices.wizard.exportFailed', { error: err.message }))
    }
  }

  const stateVariant = (d) => {
    if (d.state === 'bound') return 'ok'
    if (d.state === 'revoked') return 'error'
    return 'default'
  }

  const stateLabel = (state) => {
    if (state === 'pooled') return t('devices.statePooled')
    if (state === 'bound') return t('devices.stateBound')
    if (state === 'revoked') return t('devices.stateRevoked')
    return state
  }

  const sourceLabel = (source) => {
    if (!source) return '—'
    if (source === 'ipxe') return t('devices.sourceIpxe')
    if (source === 'manual') return t('devices.sourceManual')
    if (source === 'report') return t('devices.sourceReport')
    return source
  }

  const fmtTime = (iso) => (iso ? iso.replace('T', ' ').slice(0, 19) : '—')
  const shortHex = (hex, head = 10, tail = 4) =>
    hex && hex.length > head + tail ? `${hex.slice(0, head)}…${hex.slice(-tail)}` : hex || '—'

  const localizeReason = (item) => reasonLabel(t, item)

  const bindStatusLabel = (status) => {
    if (status === 'ok') return t('devices.bindStatusOk')
    return status || '—'
  }

  const attestView = (d) => {
    if (d.state === 'revoked' || !d.identity?.ak_public) return null
    const a = d.attestation || {}
    if (a.state === 'proven') return { variant: 'ok', label: t('devices.attest.proven') }
    if (a.state === 'mismatch') return { variant: 'error', label: t('devices.attest.mismatch') }
    if (a.last_reason === 'baseline_approved') {
      return { variant: 'default', label: t('devices.attest.awaiting') }
    }
    return { variant: 'default', label: t('devices.attest.unproven') }
  }

  const baselineText = (d) => {
    const baseline = d.pcr_baseline
    const a = d.attestation || {}
    if (!baseline?.digest_sha256) return t('devices.attest.baselineNone')
    if (a.state === 'mismatch') return t('devices.attest.baselineMismatch')
    if (a.state === 'proven') return t('devices.attest.baselineMatch', { time: fmtTime(baseline.recorded_at) })
    if (a.last_reason === 'baseline_approved') {
      return t('devices.attest.baselineUpdated', { time: fmtTime(baseline.recorded_at) })
    }
    return t('devices.attest.baselineRecorded', { time: fmtTime(baseline.recorded_at) })
  }

  const mismatchedDevices = devices.filter(
    (d) => d.state !== 'revoked' && d.attestation?.state === 'mismatch'
  )
  const mismatchActive = mismatchOnly && mismatchedDevices.length > 0

  const filtered = devices
    .filter((d) => !mismatchActive || (d.state !== 'revoked' && d.attestation?.state === 'mismatch'))
    .filter((d) => {
      const term = filter.toLowerCase()
      return (
        (d.mac || '').toLowerCase().includes(term) ||
        (d.bound_worker_id || '').toLowerCase().includes(term) ||
        (d.fingerprint?.manufacturer || '').toLowerCase().includes(term) ||
        (d.fingerprint?.product || '').toLowerCase().includes(term) ||
        (d.fingerprint?.serial || '').toLowerCase().includes(term)
      )
    })
    .sort((a, b) => byPoolOrder(a) - byPoolOrder(b))

  const visibleMacs = filtered.map((d) => d.mac)
  const allVisibleSelected = filtered.length > 0 && filtered.every((d) => selected.includes(d.mac))
  const someVisibleSelected =
    !allVisibleSelected && filtered.some((d) => selected.includes(d.mac))

  const toggleSelectAll = () => {
    setSelected((prev) =>
      allVisibleSelected
        ? prev.filter((m) => !visibleMacs.includes(m))
        : Array.from(new Set([...prev, ...visibleMacs]))
    )
    setAnchor(null)
  }

  if (loading) return (
    <div className="devices-page">
      <div className="page-header">
        <h2 className="page-title">{t('devices.title')}</h2>
      </div>
      <p className="page-loading">{t('common.loading')}</p>
    </div>
  )
  if (error) return (
    <div className="devices-page">
      <div className="page-header">
        <h2 className="page-title">{t('devices.title')}</h2>
      </div>
      <ErrorBanner message={error} onRetry={reloadAll} />
    </div>
  )

  const wizardStepText = result
    ? t('devices.wizard.stepResult')
    : preview
      ? t('devices.wizard.stepPreview')
      : wizardMode === 'manifest'
        ? t('devices.wizard.stepManifest')
        : t('devices.wizard.stepGraphical')

  const drawerDevice = expanded ? devices.find((d) => d.mac === expanded) : null
  const wizardCloseConfirmMessage = wizardAutoCreated > 0
    ? t('devices.wizard.closeConfirmCreated', { n: wizardAutoCreated })
    : t('devices.wizard.closeConfirm')

  const wizardHeaderClose = wizardHasWork ? (
    <ConfirmAction
      trigger={
        <button
          type="button"
          className="wizard-close"
          disabled={wizardBusy}
          aria-label={t('devices.wizard.close')}
        >
          <span aria-hidden="true">×</span> {t('devices.wizard.close')}
        </button>
      }
      message={wizardCloseConfirmMessage}
      confirmLabel={t('devices.wizard.close')}
      confirmVariant="primary"
      onConfirm={closeWizard}
    />
  ) : (
    <button
      type="button"
      className="wizard-close"
      onClick={closeWizard}
      disabled={wizardBusy}
      aria-label={t('devices.wizard.close')}
    >
      <span aria-hidden="true">×</span> {t('devices.wizard.close')}
    </button>
  )

  const wizardFooterClose = wizardHasWork ? (
    <ConfirmAction
      trigger={
        <Button variant="ghost" disabled={wizardBusy}>
          {t('devices.wizard.close')}
        </Button>
      }
      message={wizardCloseConfirmMessage}
      confirmLabel={t('devices.wizard.close')}
      confirmVariant="primary"
      onConfirm={closeWizard}
    />
  ) : (
    <Button variant="ghost" onClick={closeWizard} disabled={wizardBusy}>
      {t('devices.wizard.close')}
    </Button>
  )

  const needsCreateConfirm = wizardMode === 'graphical' && allocNeed > 0 && allocDevSel.length > 0
  const wizardPreviewTrigger = (
    <Button
      variant="primary"
      onClick={needsCreateConfirm ? undefined : handlePreview}
      disabled={wizardBusy}
    >
      {wizardBusy ? t('devices.wizard.previewing') : t('devices.wizard.preview')}
    </Button>
  )
  const wizardPreviewAction = needsCreateConfirm ? (
    <ConfirmAction
      trigger={wizardPreviewTrigger}
      message={t('devices.wizard.createConfirm', { n: allocNeed })}
      confirmLabel={t('devices.wizard.preview')}
      confirmVariant="primary"
      onConfirm={handlePreview}
    />
  ) : (
    wizardPreviewTrigger
  )

  return (
    <div className="devices-page">
      <div className="page-header">
        <h2 className="page-title">{t('devices.title')}</h2>
        <div className="page-actions">
          <Button
            variant="ghost"
            disabled={unbindMode}
            title={unbindMode ? t('devices.unbind.headerLocked') : undefined}
            onClick={() => {
              setImportError(null)
              setImportResult(null)
              setShowImport(true)
            }}
          >
            {t('devices.import')}
          </Button>
          <Button
            variant="secondary"
            disabled={unbindMode}
            title={unbindMode ? t('devices.unbind.headerLocked') : undefined}
            onClick={() => {
              setRegisterError(null)
              setShowRegister(true)
            }}
          >
            {t('devices.register')}
          </Button>
          <Button
            variant={unbindMode ? 'primary' : 'secondary'}
            aria-pressed={unbindMode}
            onClick={toggleUnbind}
          >
            {unbindMode ? t('devices.unbind.exit') : t('devices.unbind.enter')}
          </Button>
          <Button
            variant="primary"
            disabled={unbindMode}
            title={unbindMode ? t('devices.unbind.headerLocked') : undefined}
            onClick={openWizard}
          >
            {t('devices.bindWizard')}
          </Button>
        </div>
      </div>

      {showRegister && (
        <Modal
          title={t('devices.registerTitle')}
          width="600px"
          closable={!registering}
          onClose={() => !registering && setShowRegister(false)}
          footer={
            <>
              <Button type="submit" form="device-register-form" disabled={registering}>
                {registering ? t('devices.adding') : t('devices.addBtn')}
              </Button>
              <Button variant="ghost" onClick={() => setShowRegister(false)} disabled={registering}>
                {t('workers.cancel')}
              </Button>
            </>
          }
        >
          <form id="device-register-form" onSubmit={handleRegister}>
            <p className="create-hint">{t('devices.registerHint')}</p>
            <div className="create-form-grid">
              <Input
                label={t('devices.macLabel')}
                name="mac"
                value={regForm.mac}
                onChange={(e) => setRegForm((p) => ({ ...p, mac: e.target.value }))}
                placeholder={t('devices.macPlaceholder')}
                required
              />
              <Input
                label={`${t('devices.uuid')} ${t('devices.optional')}`}
                name="uuid"
                value={regForm.uuid}
                onChange={(e) => setRegForm((p) => ({ ...p, uuid: e.target.value }))}
                placeholder="4C4C4544-…"
              />
              <Input
                label={`${t('devices.manufacturerLabel')} ${t('devices.optional')}`}
                name="manufacturer"
                value={regForm.manufacturer}
                onChange={(e) => setRegForm((p) => ({ ...p, manufacturer: e.target.value }))}
              />
              <Input
                label={`${t('devices.productLabel')} ${t('devices.optional')}`}
                name="product"
                value={regForm.product}
                onChange={(e) => setRegForm((p) => ({ ...p, product: e.target.value }))}
              />
              <Input
                label={`${t('devices.serialLabel')} ${t('devices.optional')}`}
                name="serial"
                value={regForm.serial}
                onChange={(e) => setRegForm((p) => ({ ...p, serial: e.target.value }))}
              />
              <Select
                label={t('devices.bootFirmware.label')}
                name="boot_firmware"
                value={regForm.boot_firmware}
                onChange={(e) => setRegForm((p) => ({ ...p, boot_firmware: e.target.value }))}
                options={[
                  { value: 'snponly', label: t('devices.bootFirmware.snponly') },
                  { value: 'full', label: t('devices.bootFirmware.full') },
                ]}
              />
            </div>
            {registerError && <p className="create-error">{registerError}</p>}
          </form>
        </Modal>
      )}

      {showImport && (
        <Modal
          title={t('devices.importTitle')}
          width="600px"
          closable={!importing}
          onClose={() => !importing && setShowImport(false)}
          footer={
            <>
              <Button type="submit" form="device-import-form" disabled={importing}>
                {importing ? t('devices.importing') : t('devices.importBtn')}
              </Button>
              <Button variant="ghost" onClick={() => setShowImport(false)} disabled={importing}>
                {t('workers.cancel')}
              </Button>
            </>
          }
        >
          <form id="device-import-form" onSubmit={handleImport}>
            <p className="create-hint">{t('devices.importHint')}</p>
            <textarea
              className="devices-textarea"
              value={importText}
              onChange={(e) => setImportText(e.target.value)}
              placeholder={t('devices.importPlaceholder')}
              rows={6}
            />
            {importError && <p className="create-error">{importError}</p>}
            {importResult && (
              <p className="create-hint">
                {t('devices.importResult', {
                  created: importResult.created.length,
                  skipped: importResult.skipped.length,
                  failed: importResult.failed.length,
                })}
              </p>
            )}
          </form>
        </Modal>
      )}

      {wizardOpen && (
        <div
          className="modal-overlay wizard-overlay"
          role="dialog"
          aria-modal="true"
          aria-label={t('devices.wizard.title')}
          onClick={() => {
            if (!wizardBusy && !wizardHasWork) closeWizard()
          }}
        >
          <div
            className="wizard-sheet"
            ref={wizardSheetRef}
            tabIndex={-1}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="wizard-head">
              <div>
                <div className="wizard-title">{t('devices.wizard.title')}</div>
                <div className="wizard-step">{wizardStepText}</div>
              </div>
              {wizardHeaderClose}
            </div>

            <div className="wizard-body" ref={wizardBodyRef}>
              {!result && !preview && (
                <div className="wizard-mode">
                  <label className="wizard-mode-option">
                    <input
                      type="radio"
                      name="wizard-mode"
                      checked={wizardMode === 'manifest'}
                      disabled={wizardBusy}
                      onChange={() => switchWizardMode('manifest')}
                    />
                    <span>
                      {t('devices.wizard.modeManifest')}
                      <small>{t('devices.wizard.modeManifestHint')}</small>
                    </span>
                  </label>
                  <label className="wizard-mode-option">
                    <input
                      type="radio"
                      name="wizard-mode"
                      checked={wizardMode === 'graphical'}
                      disabled={wizardBusy}
                      onChange={() => switchWizardMode('graphical')}
                    />
                    <span>
                      {t('devices.wizard.modeGraphical')}
                      <small>{t('devices.wizard.modeGraphicalHint')}</small>
                    </span>
                  </label>
                </div>
              )}

              {!result && !preview && (wizardMode === 'manifest' ? (
                <div className="wizard-input-block">
                  <div className="wizard-input-head">
                    <label className="wizard-input-label">{t('devices.wizard.pasteLabel')}</label>
                    <div className="wizard-input-tools">
                      <button
                        type="button"
                        className="wizard-sample"
                        disabled={wizardBusy}
                        onClick={() => {
                          setManifestText(t('devices.wizard.formatSampleFill'))
                          clearManifestPreview()
                        }}
                      >
                        {t('devices.wizard.fillSample')}
                      </button>
                      <label className="wizard-upload">
                        <input
                          type="file"
                          accept=".txt,.csv,text/plain"
                          disabled={wizardBusy}
                          onChange={async (e) => {
                            const f = e.target.files?.[0]
                            if (f) {
                              setManifestText(await readFile(f))
                              clearManifestPreview()
                            }
                            e.target.value = ''
                          }}
                        />
                        {t('devices.wizard.upload')}
                      </label>
                    </div>
                  </div>
                  <details className="manifest-guide">
                    <summary className="manifest-guide-summary">
                      <span>{t('devices.wizard.formatSummary')}</span>
                      <span className="manifest-guide-toggle">
                        <span className="toggle-open">{t('devices.wizard.formatCollapse')}</span>
                        <span className="toggle-closed">{t('devices.wizard.formatExpand')}</span>
                      </span>
                    </summary>
                    <div className="manifest-guide-body">
                      <p className="manifest-guide-lead">{t('devices.wizard.formatLead')}</p>
                      <div className="manifest-cols">
                        {[
                          ['formatColMac', true],
                          ['formatColWorker', true],
                          ['formatColManufacturer', false],
                          ['formatColProduct', false],
                          ['formatColSerial', false],
                          ['formatColUuid', false],
                        ].map(([key, required]) => (
                          <span
                            key={key}
                            className={`manifest-col${required ? ' manifest-col-required' : ''}`}
                          >
                            <code>{t(`devices.wizard.${key}`)}</code>
                            <span className="manifest-col-tag">
                              {required
                                ? t('devices.wizard.formatRequired')
                                : t('devices.wizard.formatOptional')}
                            </span>
                          </span>
                        ))}
                      </div>
                      <pre className="manifest-example">{t('devices.wizard.formatExample')}</pre>
                      <p className="manifest-guide-note">{t('devices.wizard.formatNote')}</p>
                    </div>
                  </details>
                  <textarea
                    className="devices-textarea devices-textarea-mono"
                    value={manifestText}
                    onChange={(e) => {
                      setManifestText(e.target.value)
                      clearManifestPreview()
                    }}
                    readOnly={wizardBusy}
                    placeholder={t('devices.wizard.pastePlaceholder')}
                    rows={7}
                  />
                </div>
              ) : (
                <div className="alloc-layout">
                  <div className="alloc-panel">
                    <div className="alloc-panel-head">
                      <span>{t('devices.wizard.allocDevicesTitle')}</span>
                      <span className="alloc-count">{allocDevices.length}</span>
                    </div>
                    <input
                      className="workers-filter alloc-search"
                      aria-label={t('devices.wizard.allocDevicesTitle')}
                      placeholder={t('devices.filter')}
                      value={allocDevFilter}
                      onChange={(e) => setAllocDevFilter(e.target.value)}
                    />
                    <div className="alloc-list">
                      {wizLoading ? (
                        <div className="alloc-empty">{t('common.loading')}</div>
                      ) : visibleAllocDevs.length === 0 ? (
                        <div className="alloc-empty">
                          {allocDevices.length === 0
                            ? t('devices.wizard.allocDevicesEmpty')
                            : t('devices.noMatch')}
                        </div>
                      ) : (
                        visibleAllocDevs.map((d) => (
                          <label className="alloc-row" key={d.mac}>
                            <input
                              type="checkbox"
                              checked={allocDevSel.includes(d.mac)}
                              disabled={wizardBusy}
                              onChange={() => toggleAllocDev(d.mac)}
                            />
                            <span className="alloc-mac td-mono">{d.mac}</span>
                            <span className="alloc-fp">
                              {[d.fingerprint?.manufacturer, d.fingerprint?.product, d.fingerprint?.serial]
                                .filter(Boolean)
                                .join(' · ') || '—'}
                            </span>
                          </label>
                        ))
                      )}
                    </div>
                    {!wizLoading && visibleAllocDevs.length > 0 && (
                      <div className="alloc-panel-foot">
                        <label className="alloc-row alloc-row-all">
                          <input
                            type="checkbox"
                            checked={visibleAllocDevs.every((d) => allocDevSel.includes(d.mac))}
                            disabled={wizardBusy}
                            onChange={toggleAllocDevAll}
                          />
                          {t('devices.wizard.allocDevicesAll')}
                        </label>
                      </div>
                    )}
                  </div>
                  <div className="alloc-panel">
                    <div className="alloc-panel-head">
                      <span>{t('devices.wizard.allocWorkersTitle')}</span>
                      <span className="alloc-count">{allocWorkers.length}</span>
                    </div>
                    <input
                      className="workers-filter alloc-search"
                      aria-label={t('devices.wizard.allocWorkersTitle')}
                      placeholder={t('workers.filter')}
                      value={allocWkFilter}
                      onChange={(e) => setAllocWkFilter(e.target.value)}
                    />
                    <div className="alloc-list">
                      {wizLoading ? (
                        <div className="alloc-empty">{t('common.loading')}</div>
                      ) : allocWorkers.length === 0 ? (
                        <div className="alloc-empty">{t('devices.wizard.allocWorkersEmpty')}</div>
                      ) : visibleAllocWk.length === 0 ? (
                        <div className="alloc-empty">{t('devices.noMatch')}</div>
                      ) : (
                        visibleAllocWk.map((w) => (
                          <label className="alloc-row" key={w.worker_id}>
                            <input
                              type="checkbox"
                              checked={allocWkSel.includes(w.worker_id)}
                              disabled={wizardBusy}
                              onChange={() => toggleAllocWk(w.worker_id)}
                            />
                            <span className="alloc-mac td-mono">{w.worker_id}</span>
                            <Badge>{readinessLabel(t, w.readiness)}</Badge>
                          </label>
                        ))
                      )}
                    </div>
                    {!wizLoading && visibleAllocWk.length > 0 && (
                      <div className="alloc-panel-foot">
                        <label className="alloc-row alloc-row-all">
                          <input
                            type="checkbox"
                            checked={visibleAllocWk.every((w) => allocWkSel.includes(w.worker_id))}
                            disabled={wizardBusy}
                            onChange={toggleAllocWkAll}
                          />
                          {t('devices.wizard.allocWorkersAll')}
                        </label>
                      </div>
                    )}
                  </div>
                </div>
              ))}

              {!result && !preview && wizardMode === 'graphical' && (
                <div className="alloc-bar">
                  <span className="alloc-summary">
                    {t('devices.wizard.allocSummary', {
                      d: allocDevSel.length,
                      w: allocWkSel.length,
                      n: Math.max(0, allocDevSel.length - allocWkSel.length),
                    })}
                  </span>
                </div>
              )}

              {!result && !preview && wizardMode === 'graphical' && allocDevSel.length > 0 && allocNeed > 0 && (
                <p className="alloc-notice">
                  {t('devices.wizard.allocCreateNotice', { n: allocNeed })}
                </p>
              )}

              {wizardError && <p className="create-error wizard-error">{wizardError}</p>}

              {preview && !result && (
                <div className="wizard-preview">
                  {wizardMode === 'graphical' && pendingAlloc?.created > 0 && (
                    <p className="create-hint">
                      {t('devices.wizard.allocCreated', { n: pendingAlloc.created })}
                    </p>
                  )}
                  <div className="wizard-summary">
                    <span className="ws-matched">{t('devices.wizard.matched')}: {preview.summary.ok}</span>
                    <span className="ws-conflict">{t('devices.wizard.conflicts')}: {preview.summary.conflict}</span>
                    <span className="ws-notfound">{t('devices.wizard.notFound')}: {preview.summary.not_found}</span>
                    <span className="ws-total">{t('devices.wizard.total', { n: preview.summary.total })}</span>
                    <Button variant="ghost" className="wizard-export" onClick={handleExport}>
                      {t('devices.wizard.export')}
                    </Button>
                  </div>
                  <div className="wizard-table-wrap">
                    <table className="wizard-table">
                    <thead>
                      <tr>
                        <th>{t('devices.wizard.colMac')}</th>
                        <th>{t('devices.wizard.colWorkerId')}</th>
                        <th>{t('devices.state')}</th>
                        <th>{t('devices.wizard.colReason')}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(preview.matched || []).map((m) => (
                        <tr key={`m-${m.mac}`} className="row-matched">
                          <td className="td-mono">{m.mac}</td>
                          <td className="td-mono">{m.worker_id}</td>
                          <td>{t('devices.wizard.matched')}</td>
                          <td>
                            {m.fingerprint_mismatch && (
                              <span className="mismatch-tag" title={mismatchTitle(m)}>
                                {t('devices.wizard.mismatchTag')}
                              </span>
                            )}
                          </td>
                        </tr>
                      ))}
                      {(preview.conflicts || []).map((c) => (
                        <tr key={`c-${c.mac}`} className="row-conflict">
                          <td className="td-mono">{c.mac}</td>
                          <td className="td-mono">{c.worker_id}</td>
                          <td>{t('devices.wizard.conflicts')}</td>
                          <td>{localizeReason(c)}</td>
                        </tr>
                      ))}
                      {(preview.not_found || []).map((n) => (
                        <tr key={`n-${n.mac}`} className="row-notfound">
                          <td className="td-mono">{n.mac}</td>
                          <td className="td-mono">{n.worker_id}</td>
                          <td>{t('devices.wizard.notFound')}</td>
                          <td>{localizeReason(n)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  </div>
                  <p className="create-hint wizard-preview-hint">{t('devices.wizard.previewEditHint')}</p>
                </div>
              )}

              {result && (
                <div className="wizard-result">
                  <div className="batch-result-stats">
                    <span className="br-ok">{t('devices.wizard.okCount', { n: result.succeeded.length })}</span>
                    <span className="br-skip">{t('devices.wizard.skipCount', { n: result.skipped.length })}</span>
                    <span className="br-fail">{t('devices.wizard.failCount', { n: result.failed.length })}</span>
                  </div>
                  {result.succeeded.length > 0 && (
                    <ul className="batch-result-list">
                      {result.succeeded.map((s) => (
                        <li key={`s-${s.mac}`}>
                          <b>{s.mac}</b> → {s.worker_id}
                          {s.fingerprint_mismatch && (
                            <span className="mismatch-tag" title={mismatchTitle(s)}>
                              {t('devices.wizard.mismatchTag')}
                            </span>
                          )}
                        </li>
                      ))}
                    </ul>
                  )}
                  {result.skipped.length > 0 && (
                    <ul className="batch-result-list">
                      {result.skipped.map((s) => (
                        <li key={`sk-${s.mac}`}>
                          <b>{s.mac}</b> → {s.worker_id}: {localizeReason(s)}
                        </li>
                      ))}
                    </ul>
                  )}
                  {result.failed.length > 0 && (
                    <ul className="batch-result-list">
                      {result.failed.map((f) => (
                        <li key={`f-${f.mac}`}>
                          <b>{f.mac}</b> → {f.worker_id}: {localizeReason(f)}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </div>

            <div className="wizard-foot">
              {result ? (
                <>
                  <Button variant="primary" onClick={handleRetry} disabled={wizardBusy}>
                    {t('devices.wizard.retry')}
                  </Button>
                  <Button variant="ghost" onClick={closeWizard} disabled={wizardBusy}>
                    {t('devices.wizard.done')}
                  </Button>
                </>
              ) : preview ? (
                <>
                  <Button variant="ghost" onClick={handleBackToEdit} disabled={wizardBusy}>
                    {t('devices.wizard.back')}
                  </Button>
                  <span className="wizard-foot-spacer" />
                  <span className="wizard-foot-note">
                    {t('devices.wizard.total', { n: preview.summary.total })}
                  </span>
                  <ConfirmAction
                    trigger={
                      <Button variant="primary" disabled={wizardBusy || preview.summary.ok === 0}>
                        {wizardBusy ? t('devices.wizard.executing') : t('devices.wizard.execute')}
                      </Button>
                    }
                    message={t('devices.wizard.confirmExecute', { n: preview.summary.ok })}
                    confirmVariant="primary"
                    onConfirm={handleExecute}
                  />
                  {wizardFooterClose}
                </>
              ) : (
                <>
                  {wizardPreviewAction}
                  {wizardFooterClose}
                </>
              )}
            </div>
          </div>
        </div>
      )}

      {/* 部署注册状态条：窗口与 TPM 证明强制只展示当前状态，开启窗口在弹窗中配置 */}
      <div className="reg-window-panel">
        <div className="reg-window-main">
          <div className="reg-window-head">
            <span className="reg-window-title">{t('devices.regWindow.title')}</span>
            <Badge
              variant={
                !regWindow
                  ? 'default'
                  : regWindow.quota_exhausted
                    ? 'partial'
                    : regWindow.open
                      ? 'ok'
                      : 'default'
              }
            >
              {!regWindow
                ? '—'
                : regWindow.quota_exhausted
                  ? t('devices.regWindow.quotaFull')
                  : regWindow.open
                    ? t('devices.regWindow.open')
                    : t('devices.regWindow.closed')}
            </Badge>
            {regWindow?.open ? (
              <>
                <span className="reg-window-countdown" title={t('devices.regWindow.countdownHint')}>
                  {t('devices.regWindow.remaining', { time: fmtCountdown(countdown) })}
                </span>
                <span className="reg-window-quota" title={t('devices.regWindow.quotaHint')}>
                  {regWindow.max_devices === null || regWindow.max_devices === undefined
                    ? t('devices.regWindow.admittedNoLimit', { n: regWindow.admitted ?? 0 })
                    : t('devices.regWindow.admitted', { n: regWindow.admitted ?? 0, max: regWindow.max_devices })}
                </span>
                <ConfirmAction
                  trigger={
                    <Button variant="danger" disabled={windowBusy}>
                      {t('devices.regWindow.closeBtn')}
                    </Button>
                  }
                  message={t('devices.regWindow.closeConfirm')}
                  confirmLabel={t('devices.regWindow.closeBtn')}
                  onConfirm={handleCloseWindow}
                />
              </>
            ) : (
              <>
                {regWindow && !(regWindow.platform_enrolled?.length > 0) && (
                  <span className="enroll-count" title={t('devices.regWindow.platformCountHint')}>
                    {t('devices.regWindow.platformCount', { n: 0 })}
                  </span>
                )}
                <Button
                  variant="secondary"
                  disabled={!regWindow}
                  onClick={() => {
                    setWindowError(null)
                    setOpenWindowModal(true)
                  }}
                >
                  {t('devices.regWindow.openBtn')}
                </Button>
              </>
            )}
          </div>
          {regWindow?.platform_enrolled?.length > 0 && (
            <details className="enroll-details">
              <summary>{t('devices.regWindow.platformCount', { n: regWindow.platform_enrolled.length })}</summary>
              <div className="enroll-list">
                {regWindow.platform_enrolled.map((item) => (
                  <div className="enroll-row" key={item.mac}>
                    <code>{item.mac}</code>
                    <span>{fmtTime(item.at)}</span>
                  </div>
                ))}
              </div>
            </details>
          )}
          <span className="window-hint">
            {regWindow?.open
              ? t('devices.regWindow.openShort')
              : t('devices.regWindow.windowShort')}
          </span>
        </div>
        <div className="enforce-control">
          <div className="enforce-line" title={t('devices.regWindow.enforceHint')}>
            <span className="enforce-label">{t('devices.regWindow.enforce')}</span>
            <Badge variant={enforcement === null ? 'default' : enforcement ? 'ok' : 'partial'}>
              {enforcement === null
                ? '—'
                : enforcement
                  ? t('devices.regWindow.enforceOn')
                  : t('devices.regWindow.enforceOff')}
            </Badge>
            <ConfirmAction
              trigger={
                <Button
                  variant="ghost"
                  className="enforce-action"
                  disabled={enforcement === null || enforcementBusy}
                >
                  {enforcement
                    ? t('devices.regWindow.enforceOffBtn')
                    : t('devices.regWindow.enforceOnBtn')}
                </Button>
              }
              message={
                enforcement
                  ? t('devices.regWindow.enforceOffMessage')
                  : t('devices.regWindow.enforceOnMessage')
              }
              details={
                <div>
                  <div className="confirm-digest-row">
                    {t('devices.regWindow.enforceCurrent', {
                      state: enforcement
                        ? t('devices.regWindow.enforceOn')
                        : t('devices.regWindow.enforceOff'),
                    })}
                  </div>
                  <div className="confirm-digest-row">{t('devices.regWindow.enforceImpact')}</div>
                  <div className="confirm-digest-row">{t('devices.regWindow.enforceAudit')}</div>
                </div>
              }
              requirePhrase={
                enforcement ? t('devices.regWindow.enforcePhrase') : undefined
              }
              phraseLabel={
                enforcement
                  ? t('devices.regWindow.enforcePhraseLabel', {
                      phrase: t('devices.regWindow.enforcePhrase'),
                    })
                  : undefined
              }
              confirmLabel={
                enforcement
                  ? t('devices.regWindow.enforceOffBtn')
                  : t('devices.regWindow.enforceOnBtn')
              }
              onConfirm={handleToggleEnforcement}
            />
          </div>
          <span className="enforce-hint">{t('devices.regWindow.enforceShort')}</span>
        </div>
        {windowStatusError && !openWindowModal && (
          <span className="workers-toolbar-error reg-window-error">{windowStatusError}</span>
        )}
      </div>

      {openWindowModal && (
        <Modal
          title={t('devices.regWindow.title')}
          width="540px"
          closable={!windowBusy}
          onClose={() => !windowBusy && setOpenWindowModal(false)}
          footer={
            <>
              <Button onClick={handleOpenWindow} disabled={windowBusy}>
                {t('devices.regWindow.openBtn')}
              </Button>
              <Button variant="ghost" onClick={() => setOpenWindowModal(false)} disabled={windowBusy}>
                {t('workers.cancel')}
              </Button>
            </>
          }
        >
          <p className="create-hint">{t('devices.regWindow.hint')}</p>
          <div className="create-form-grid">
            <Select
              label={t('devices.regWindow.ttlLabel')}
              name="reg-ttl"
              value={ttlValue}
              onChange={(e) => setTtlChoice(e.target.value)}
              options={TTL_OPTIONS(t, maxTtlMinutes)}
            />
            <Input
              label={`${t('devices.regWindow.maxLabel')} ${t('devices.optional')}`}
              name="reg-max"
              type="number"
              min="1"
              max={maxDevicesUpper}
              value={maxChoice}
              onChange={(e) => setMaxChoice(e.target.value.replace(/\D/g, '').slice(0, 4))}
              placeholder={t('devices.regWindow.maxPlaceholder')}
            />
          </div>
          <p className="create-hint">{t('devices.regWindow.quotaHint')}</p>
          {windowStatusError && <p className="create-error">{windowStatusError}</p>}
        </Modal>
      )}

      <div className="workers-toolbar">
        <div className="toolbar-state">
          <span className="toolbar-state-label" aria-hidden="true">
            {t('devices.state')}
          </span>
          <Select
            label=""
            ariaLabel={t('devices.state')}
            name="state"
            value={stateFilter}
            onChange={(e) => setStateFilter(e.target.value)}
            options={STATE_OPTIONS(t)}
            style={{ minWidth: 120 }}
          />
        </div>
        <div className="filter-wrap">
          <input
            className="workers-filter"
            aria-label={t('devices.filter')}
            placeholder={t('devices.filterPlaceholder')}
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          />
          {filter && (
            <button
              type="button"
              className="filter-clear"
              aria-label={t('devices.clearSearch')}
              title={t('devices.clearSearch')}
              onClick={() => setFilter('')}
            >
              ×
            </button>
          )}
        </div>
        <span className="workers-count">{t('devices.count', { count: filtered.length })}</span>
        <Button variant="ghost" onClick={reloadAll} disabled={refreshing}>
          {refreshing ? t('devices.refreshing') : t('devices.refresh')}
        </Button>
      </div>

      {mismatchedDevices.length > 0 && (
        <div className="devices-attest-banner">
          <span>{t('devices.attest.banner', { count: mismatchedDevices.length })}</span>
          <Button variant="ghost" onClick={() => setMismatchOnly(!mismatchOnly)}>
            {mismatchActive ? t('devices.attest.viewAll') : t('devices.attest.viewMismatch')}
          </Button>
        </div>
      )}

      {unbindMode && (
        <div className="actionbar">
          <span className="ab-label">{t('devices.unbind.selected', { count: selected.length })}</span>
          <span className="ab-sep" />
          <span className="devices-ab-hint">{t('devices.unbind.hint')}</span>
          <span className="ab-spacer" />
          <ConfirmAction
            trigger={
              <Button variant="danger" className="btn-invert" disabled={selected.length === 0 || unbinding}>
                {unbinding ? t('devices.unbind.unbinding') : t('devices.unbind.unbindBtn')}
              </Button>
            }
            message={t('devices.unbind.confirm', { count: selected.length })}
            details={
              <div>
                <div className="confirm-digest-row">{t('devices.unbind.confirmListLabel')}</div>
                <div className="confirm-digest">{selected.join(', ')}</div>
              </div>
            }
            onConfirm={handleUnbind}
          />
          <button
            type="button"
            className="ab-clear"
            disabled={selected.length === 0}
            onClick={() => {
              setSelected([])
              setAnchor(null)
            }}
          >
            {t('devices.unbind.clear')}
          </button>
          {unbindError && <p className="batch-error">{unbindError}</p>}
        </div>
      )}

      {filtered.length === 0 ? (
        <div>
          <EmptyState message={filter ? t('devices.noMatch') : t('devices.noDevices')} />
          {(filter || stateFilter !== 'all' || mismatchActive) && (
            <div className="devices-empty-action">
              <Button
                variant="ghost"
                onClick={() => {
                  setFilter('')
                  setStateFilter('all')
                  setMismatchOnly(false)
                }}
              >
                {t('devices.clearFilter')}
              </Button>
            </div>
          )}
        </div>
      ) : (
        <div className="workers-list">
          <div className={`devices-header${unbindMode ? ' devices-header-unbind' : ''}`}>
            {unbindMode && (
              <span className="wh-check">
                <input
                  type="checkbox"
                  ref={(el) => {
                    if (el) el.indeterminate = someVisibleSelected
                  }}
                  checked={allVisibleSelected}
                  onChange={toggleSelectAll}
                  aria-label={t('devices.stateSelectAll')}
                />
              </span>
            )}
            <span className="dh-mac">{t('devices.mac')}</span>
            <span className="dh-state">{t('devices.state')}</span>
            <span className="dh-attest">{t('devices.attest.column')}</span>
            <span className="dh-worker">{t('devices.boundWorker')}</span>
            <span className="dh-fp">{t('devices.fingerprint')}</span>
            <span className="dh-source">{t('devices.source')}</span>
            <span className="dh-time">{t('devices.firstSeen')}</span>
          </div>
          {filtered.map((d) => {
            const att = attestView(d)
            const fpText = [d.fingerprint?.manufacturer, d.fingerprint?.product, d.fingerprint?.serial]
              .filter(Boolean)
              .join(' · ')
            return (
            <div key={d.mac}>
              <div
                className={`devices-row${unbindMode ? ' dr-unbind' : ''}${!unbindMode && expanded === d.mac ? ' dr-open' : ''}`}
                role={unbindMode ? 'checkbox' : 'button'}
                aria-checked={unbindMode ? selected.includes(d.mac) : undefined}
                aria-expanded={unbindMode ? undefined : expanded === d.mac}
                tabIndex={0}
                onClick={(e) => {
                  if (unbindMode) {
                    handleCheck(e, d)
                    return
                  }
                  toggleExpand(d)
                }}
                onKeyDown={(e) => {
                  if (e.target !== e.currentTarget) return
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    if (unbindMode) {
                      handleCheck(e, d)
                    } else {
                      toggleExpand(d)
                    }
                  }
                }}
                title={unbindMode ? t('devices.unbind.hint') : t('devices.expandHint')}
              >
                {unbindMode && (
                  <span
                    className="wr-check"
                    onClick={(e) => handleCheck(e, d)}
                  >
                    <input type="checkbox" checked={selected.includes(d.mac)} readOnly tabIndex={-1} aria-hidden="true" />
                  </span>
                )}
                <span className="dr-mac-wrap">
                  {!unbindMode && (
                    <span className={`dr-chev${expanded === d.mac ? ' open' : ''}`} aria-hidden="true">
                      <svg viewBox="0 0 12 12" width="10" height="10" fill="none" stroke="currentColor" strokeWidth="1.5">
                        <path d="M4 2.5 L8 6 L4 9.5" />
                      </svg>
                    </span>
                  )}
                  <span className="td-mono dr-mac">{d.mac}</span>
                  <button
                    type="button"
                    className="mac-copy-btn"
                    title={t('devices.copyMac')}
                    aria-label={t('devices.copyMac')}
                    onClick={(e) => copyMac(e, d.mac)}
                  >
                    {copiedMac === d.mac ? (
                      <svg viewBox="0 0 14 14" width="12" height="12" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden="true">
                        <path d="M2.5 7.5 L5.5 10.5 L11.5 3.5" />
                      </svg>
                    ) : (
                      <svg viewBox="0 0 14 14" width="12" height="12" fill="none" stroke="currentColor" strokeWidth="1.3" aria-hidden="true">
                        <rect x="5" y="5" width="7" height="7" />
                        <path d="M9 5V2.5H2v7h2.5" />
                      </svg>
                    )}
                  </button>
                </span>
                <span className="dr-state">
                  <Badge variant={stateVariant(d)}>{stateLabel(d.state)}</Badge>
                </span>
                <span className="dr-attest">
                  {att && <Badge variant={att.variant}>{att.label}</Badge>}
                </span>
                <span className="dr-worker">
                  {d.bound_worker_id ? (
                    <Link
                      className="dr-worker-link"
                      to={`/workers/${d.bound_worker_id}`}
                      onClick={(e) => e.stopPropagation()}
                    >
                      {d.bound_worker_id}
                    </Link>
                  ) : (
                    '—'
                  )}
                </span>
                <span className="dr-fp" title={fpText}>
                  {fpText || '—'}
                </span>
                <span className="dr-source">{sourceLabel(d.source)}</span>
                <span className="dr-time">{d.first_seen ? d.first_seen.replace('T', ' ').slice(0, 19) : '—'}</span>
              </div>
            </div>
            )
          })}
        </div>
      )}

      {drawerDevice && (() => {
        const d = drawerDevice
        const att = attestView(d)
        return (
          <div className="device-drawer-layer">
            <div className="device-drawer-backdrop" onClick={closeDrawer} />
            <aside
              className="device-drawer"
              ref={drawerRef}
              tabIndex={-1}
              role="dialog"
              aria-modal="true"
              aria-label={`${t('devices.detailTitle')} ${d.mac}`}
            >
              <div className="device-drawer-head">
                <div className="device-drawer-titlewrap">
                  <div className="device-drawer-eyebrow">{t('devices.detailTitle')}</div>
                  <div className="device-drawer-mac td-mono">{d.mac}</div>
                  <div className="device-drawer-badges">
                    <Badge variant={stateVariant(d)}>{stateLabel(d.state)}</Badge>
                    {att && <Badge variant={att.variant}>{att.label}</Badge>}
                    {d.bound_worker_id && (
                      <span className="device-drawer-worker">
                        →{' '}
                        <Link
                          className="dr-worker-link"
                          to={`/workers/${d.bound_worker_id}`}
                          onClick={closeDrawer}
                        >
                          {d.bound_worker_id}
                        </Link>
                      </span>
                    )}
                  </div>
                </div>
                <button
                  type="button"
                  className="drawer-close"
                  title={t('common.close')}
                  aria-label={t('common.close')}
                  onClick={closeDrawer}
                >
                  ×
                </button>
              </div>
              <div className="device-drawer-body">
                <section className="drawer-section">
                  <h3 className="drawer-section-title">{t('devices.detailBasic')}</h3>
                  <div className="drawer-kv">
                    <div className="drawer-kv-row">
                      <span className="dd-label">{t('devices.uuid')}</span>
                      <span className="td-mono">{d.uuid || '—'}</span>
                    </div>
                    <div className="drawer-kv-row">
                      <span className="dd-label">{t('devices.manufacturerLabel')}</span>
                      <span>{d.fingerprint?.manufacturer || '—'}</span>
                    </div>
                    <div className="drawer-kv-row">
                      <span className="dd-label">{t('devices.productLabel')}</span>
                      <span>{d.fingerprint?.product || '—'}</span>
                    </div>
                    <div className="drawer-kv-row">
                      <span className="dd-label">{t('devices.serialLabel')}</span>
                      <span>{d.fingerprint?.serial || '—'}</span>
                    </div>
                    <div className="drawer-kv-row">
                      <span className="dd-label">{t('devices.source')}</span>
                      <span>{sourceLabel(d.source)}</span>
                    </div>
                    <div className="drawer-kv-row">
                      <span className="dd-label">{t('devices.firstSeen')}</span>
                      <span>{fmtTime(d.first_seen)}</span>
                    </div>
                    <div className="drawer-kv-row">
                      <span className="dd-label">{t('devices.lastSeen')}</span>
                      <span>{fmtTime(d.last_seen)}</span>
                    </div>
                    <div className="drawer-kv-row">
                      <span className="dd-label">{t('devices.bootFirmware.label')}</span>
                      <span className="firmware-switch" role="group" aria-label={t('devices.bootFirmware.label')}>
                        <button
                          type="button"
                          className={`firmware-opt${d.boot_firmware !== 'full' ? ' active' : ''}`}
                          aria-pressed={d.boot_firmware !== 'full'}
                          disabled={firmwareBusy === d.mac || d.state === 'revoked'}
                          onClick={() => {
                            if (d.boot_firmware === 'full') handleSetFirmware(d.mac, 'snponly')
                          }}
                        >
                          {t('devices.bootFirmware.snponly')}
                        </button>
                        <button
                          type="button"
                          className={`firmware-opt${d.boot_firmware === 'full' ? ' active' : ''}`}
                          aria-pressed={d.boot_firmware === 'full'}
                          disabled={firmwareBusy === d.mac || d.state === 'revoked'}
                          onClick={() => {
                            if (d.boot_firmware !== 'full') handleSetFirmware(d.mac, 'full')
                          }}
                        >
                          {t('devices.bootFirmware.full')}
                        </button>
                      </span>
                    </div>
                    {firmwareError?.mac === d.mac && (
                      <span className="attest-error">{firmwareError.message}</span>
                    )}
                  </div>
                </section>

                <section className="drawer-section">
                  <h3 className="drawer-section-title">{t('devices.detailAttest')}</h3>
                  <div className="drawer-kv">
                    {d.identity?.ak_public ? (
                      <>
                        <div className="drawer-kv-row">
                          <span className="dd-label">{t('devices.attest.identity')}</span>
                          <span>
                            {d.identity.ak_type === 'rsa2048'
                              ? t('devices.attest.akRsa')
                              : t('devices.attest.akEcc')}
                          </span>
                        </div>
                        <div className="drawer-kv-row">
                          <span className="dd-label">{t('devices.attest.akFingerprint')}</span>
                          <span className="td-mono" title={d.identity.ak_name}>
                            {shortHex(d.identity.ak_name, 14, 8)}
                          </span>
                        </div>
                        <div className="drawer-kv-row">
                          <span className="dd-label">{t('devices.attest.tpmFingerprint')}</span>
                          <span className="td-mono" title={d.identity.tpm_fingerprint || ''}>
                            {shortHex(d.identity.tpm_fingerprint, 14, 8)}
                          </span>
                        </div>
                        {d.attestation?.version ? (
                          <div className="drawer-kv-row">
                            <span className="dd-label">{t('devices.attest.format')}</span>
                            <span className="td-mono">
                              v{d.attestation.version} · {d.attestation.algorithm || '—'}
                            </span>
                          </div>
                        ) : null}
                        <div className="drawer-kv-row">
                          <span className="dd-label">{t('devices.attest.lastAttest')}</span>
                          <span>{fmtTime(d.attestation?.last_at)}</span>
                        </div>
                        <div className="drawer-kv-row">
                          <span className="dd-label">{t('devices.attest.baseline')}</span>
                          <span>{baselineText(d)}</span>
                        </div>
                        <div className="drawer-kv-row">
                          <span className="dd-label">{t('devices.attest.reason')}</span>
                          <span className="td-mono">{d.attestation?.last_reason || '—'}</span>
                        </div>
                      </>
                    ) : (
                      <div className="drawer-kv-row">
                        <span className="dd-label">{t('devices.attest.identity')}</span>
                        <span>{t('devices.attest.notRegistered')}</span>
                      </div>
                    )}
                  </div>
                  {d.attestation?.state === 'mismatch' && (
                    <div className="attest-alert">
                      <span className="attest-alert-text">{t('devices.attest.pendingHint')}</span>
                      <ConfirmAction
                        trigger={<Button variant="danger" className="btn-sm">{t('devices.attest.approveBtn')}</Button>}
                        message={t('devices.attest.approveMessage')}
                        details={
                          <div>
                            <div className="confirm-digest-row">
                              {t('devices.attest.digestCurrent')}:{' '}
                              <span className="confirm-digest" title={d.pcr_baseline?.digest_sha256 || ''}>
                                {shortHex(d.pcr_baseline?.digest_sha256, 16, 8)}
                              </span>
                            </div>
                            <div className="confirm-digest-row">
                              {t('devices.attest.digestPending')}:{' '}
                              <span className="confirm-digest" title={d.attestation?.pending_digest || ''}>
                                {shortHex(d.attestation?.pending_digest, 16, 8)}
                              </span>
                            </div>
                          </div>
                        }
                        confirmLabel={t('devices.attest.approveConfirm')}
                        onConfirm={() => handleApproveBaseline(d.mac)}
                      />
                    </div>
                  )}
                  {approveError?.mac === d.mac && (
                    <span className="attest-error">{approveError.message}</span>
                  )}
                </section>

                <section className="drawer-section">
                  <h3 className="drawer-section-title">{t('devices.bindHistory')}</h3>
                  {bindingsError ? (
                    <span className="bind-empty">{bindingsError}</span>
                  ) : bindings === null ? (
                    <span className="bind-empty">{t('common.loading')}</span>
                  ) : bindings.length === 0 ? (
                    <span className="bind-empty">{t('devices.bindEmpty')}</span>
                  ) : (
                    <div className="bind-history">
                      {bindings.map((b) => (
                        <div key={b.id} className="bind-entry">
                          <span className="bind-ts">{fmtTime(b.ts)}</span>
                          <Badge variant={b.op === 'device.bind' ? 'ok' : 'default'}>
                            {b.op === 'device.bind' ? t('devices.bindOpBind') : t('devices.bindOpUnbind')}
                          </Badge>
                          <span className="bind-worker">
                            {b.op === 'device.unbind'
                              ? b.worker_id
                              : b.old_worker_id
                                ? `${b.old_worker_id} → ${b.worker_id}`
                                : b.worker_id}
                          </span>
                          <span className="bind-status">{bindStatusLabel(b.status)}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </section>
              </div>
              <div className="device-drawer-foot">
                {d.state === 'pooled' && (
                  <Button variant="primary" onClick={() => openWizardForDevice(d.mac)}>
                    {t('devices.drawerBind')}
                  </Button>
                )}
                {d.state === 'bound' && (
                  <ConfirmAction
                    trigger={
                      <Button variant="danger" disabled={drawerUnbindBusy}>
                        {drawerUnbindBusy ? t('devices.unbind.unbinding') : t('devices.drawerUnbind')}
                      </Button>
                    }
                    message={t('devices.unbind.singleConfirm', {
                      mac: d.mac,
                      worker: d.bound_worker_id || '—',
                    })}
                    confirmLabel={t('devices.drawerUnbind')}
                    confirmVariant="primary"
                    onConfirm={() => handleUnbindFromDrawer(d.mac)}
                  />
                )}
                <span className="device-drawer-foot-note">
                  {d.state === 'pooled'
                    ? t('devices.drawerBindHint')
                    : d.state === 'bound'
                      ? t('devices.drawerUnbindHint')
                      : ''}
                </span>
              </div>
            </aside>
          </div>
        )
      })()}

      <ToastStack>
        {toast && (
          <Toast
            tone={toast.tone}
            message={toast.message}
            items={toast.items || []}
            onClose={() => setToast(null)}
          />
        )}
      </ToastStack>
    </div>
  )
}
