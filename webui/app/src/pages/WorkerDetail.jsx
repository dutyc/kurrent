import { useState, useEffect, useRef } from 'react'
import { useParams, Link, useNavigate } from 'react-router-dom'
import {
  getWorker,
  getWorkerStatus,
  getWorkerDiskStatus,
  deleteWorker,
  getWorkerBootDiagnostic,
  getBootAssets,
  createWorkerDisk,
  deleteWorkerDisk,
  setWorkerDefaultBoot,
  getAgents,
  getMasters,
  updateWorkerMac,
  getWorkerCredential,
  generateWorkerCredential,
  revokeWorkerCredential,
} from '../api/client'
import { deriveEncryptionPosture } from '../api/posture'
import { bootVarsScript, menuOptionsFromAssets } from '../api/bootVars'
import { useI18n } from '../i18n'
import Button from '../components/Button'
import Card from '../components/Card'
import Badge from '../components/Badge'
import Divider from '../components/Divider'
import CodeBlock from '../components/CodeBlock'
import ConfirmAction from '../components/ConfirmAction'
import EmptyState from '../components/EmptyState'
import Modal from '../components/Modal'
import Input from '../components/Input'
import Select from '../components/Select'
import ErrorBanner from '../components/ErrorBanner'
import Toast, { ToastStack } from '../components/Toast'
import { formatDataPlanePort, statusLabel } from '../statusLabels'
import './WorkerDetail.css'

// 母盘文件大小格式化（与 Agent 详情页 LUN 列表同款）
function formatSize(bytes) {
  if (bytes == null) return '—'
  const gb = bytes / 1024 ** 3
  if (gb >= 1) return `${gb.toFixed(1)} GB`
  const mb = bytes / 1024 ** 2
  if (mb >= 1) return `${mb.toFixed(0)} MB`
  return `${bytes} B`
}

function InfoRow({ label, value, mono = false }) {
  if (value === undefined || value === null) return null
  const display = value === '' ? '—' : String(value)
  return (
    <div className="info-row">
      <span className="info-label">{label}</span>
      <span className={`info-value${mono ? ' info-mono' : ''}`}>{display}</span>
    </div>
  )
}

export default function WorkerDetail() {
  const { t } = useI18n()
  const { id } = useParams()
  const navigate = useNavigate()
  // 异步刷新只允许写入当前路由的 id 与最新一次刷新结果
  const idRef = useRef(id)
  idRef.current = id
  const reloadSeqRef = useRef(0)
  const [worker, setWorker] = useState(null)
  const [status, setStatus] = useState(null)
  const [bootVarsCode, setBootVarsCode] = useState('')
  const [menuOptions, setMenuOptions] = useState([])
  // 引导变量 JSON 投影（加密姿态的唯一判据，见 api/posture.js）；null = 未取回
  const [bootVarsJson, setBootVarsJson] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [statusLoading, setStatusLoading] = useState(false)
  const [agentsList, setAgentsList] = useState([])
  // 全量 Agent（含 capabilities，供加密姿态归因用）：live 列表才有后端/端口能力
  const [agentsAll, setAgentsAll] = useState(null)
  const [mastersData, setMastersData] = useState(null)
  const [diskForm, setDiskForm] = useState({ os: 'ubuntu', os_version: '', type: 'empty', name: '', size: '40G', disk_agent: '' })
  const [creatingDisk, setCreatingDisk] = useState(false)
  const [diskCreateError, setDiskCreateError] = useState(null)
  const [deletingDisk, setDeletingDisk] = useState(null)
  const [bootForm, setBootForm] = useState({ disk: '', menu_default: '', menu_timeout: '', clear_timeout: false })
  const [savingBoot, setSavingBoot] = useState(false)
  const [bootSaveError, setBootSaveError] = useState(null)
  // MAC 绑定编辑（修改后审计记录旧/新 MAC）
  const [macEdit, setMacEdit] = useState(false)
  const [macValue, setMacValue] = useState('')
  const [macSaving, setMacSaving] = useState(false)
  const [macError, setMacError] = useState(null)
  // NVMe-oF 认证凭据（DHHC-1：状态 + 推送投影 + 生成设置/吊销）
  const [cred, setCred] = useState(null)
  const [credBusy, setCredBusy] = useState(false)
  const [credError, setCredError] = useState(null)
  // 分类页（与 Agent 详情页一致）：identity / disks / boot / cd / credential / status
  const [activeTab, setActiveTab] = useState('identity')
  const [actionToast, setActionToast] = useState(null)
  const [nonce, setNonce] = useState(0)
  // 系统盘 Tab：建盘弹窗开关 + 展开中的盘（os_tag 唯一键）
  const [diskModalOpen, setDiskModalOpen] = useState(false)
  const [expandedDisk, setExpandedDisk] = useState(null)
  // 逐盘运行时状态（导出在线/凭据/活跃会话/占用）：进入 disks Tab 时懒加载
  const [diskStatus, setDiskStatus] = useState(null)
  const [diskStatusLoading, setDiskStatusLoading] = useState(false)

  const CLEAR_OPTION = { value: '__clear__', label: t('workerDetail.clear') }

  const DISK_TYPE_OPTIONS = [
    { value: 'empty', label: t('workers.plan.empty') },
    { value: 'master', label: t('workers.plan.master') },
  ]

  // 盘显示标签：os[ os_version]（版本为备注性质，'' 不显示）
  const diskLabel = (d) => (d.os_version ? `${d.os} ${d.os_version}` : d.os)

  // 母盘清单按当前所选存储节点过滤（value 直接存母盘名，agent 已由 disk_agent 单独选择）；
  // 有登记标签的母盘 label 显示「name (os version)」，选中自动带出 os/os_version（备注性质）
  const masterOptions = (mastersData?.agents || [])
    .filter((entry) => !diskForm.disk_agent || entry.agent === diskForm.disk_agent)
    .flatMap((entry) =>
      (entry.masters || []).map((m) => {
        const tag = m.os ? ` (${m.os}${m.os_version ? ' ' + m.os_version : ''})` : ''
        // 512 扇区布局母盘不可克隆（nvmet 按底层 4K 块导出，EDK2 找不到 ESP）：禁用并标注
        const badGpt = m.gpt === '512'
        return {
          value: m.name,
          label: badGpt ? `${m.name}${tag} — ${t('workers.masterGpt512')}` : `${m.name}${tag}`,
          disabled: badGpt,
          os: m.os || '',
          os_version: m.os_version || '',
        }
      })
    )

  // 母盘文件大小：按名称索引（卡片收起态显示克隆盘大小）
  const masterSizeBy = (() => {
    const map = {}
    for (const entry of mastersData?.agents || []) {
      for (const m of entry.masters || []) {
        if (m.size != null) map[m.name] = m.size
      }
    }
    return map
  })()

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError(null)
    setWorker(null)
    setStatus(null)
    setStatusLoading(false)
    setCred(null)
    setBootVarsJson(null)
    setBootVarsCode('')
    setDiskStatus(null)
    setDiskStatusLoading(false)
    async function load() {
      try {
        const [w, s, bv, cred, assets] = await Promise.all([
          getWorker(id),
          getWorkerStatus(id).catch(() => null),
          getWorkerBootDiagnostic(id).catch(() => null),
          getWorkerCredential(id).catch(() => null),
          getBootAssets().catch(() => null),
        ])
        if (cancelled) return
        setWorker(w)
        setStatus(s)
        setCred(cred)
        setMenuOptions(menuOptionsFromAssets(assets))
        setError(null)
        setBootForm({
          disk: w.default_disk || '',
          menu_default: w.boot?.menu_default || w.boot?.['menu-default'] || '',
          menu_timeout: w.boot?.menu_timeout ?? w.boot?.['menu-timeout'] ?? '',
          clear_timeout: false,
        })
        setBootVarsCode(bootVarsScript(bv))
        setBootVarsJson(bv)
      } catch (e) {
        if (!cancelled) setError(e.message)
      } finally {
        if (!cancelled) setLoading(false)
      }
    }
    load()
    return () => { cancelled = true }
  }, [id, nonce])

  useEffect(() => {
    let cancelled = false
    async function loadDiskAgents() {
      try {
        const [agents, masters] = await Promise.all([
          // live=true：加密姿态归因需要 capabilities.backend / capabilities.port
          getAgents(true),
          getMasters().catch(() => null), // 全部 Agent 失败时聚合端点 502，母盘下拉置空即可
        ])
        if (cancelled) return
        const all = Array.isArray(agents) ? agents : []
        const diskAgents = all.filter((a) => a.enabled && a.role?.disk)
        setAgentsAll(all)
        setAgentsList(diskAgents)
        setMastersData(masters)
        if (diskAgents.length > 0) {
          setDiskForm((prev) => ({ ...prev, disk_agent: prev.disk_agent || diskAgents[0].id }))
        }
      } catch {
        setAgentsAll(null)
        setAgentsList([])
        setMastersData(null)
      }
    }
    loadDiskAgents()
    return () => { cancelled = true }
  }, [id])

  const refreshStatus = async () => {
    const targetId = idRef.current
    setStatusLoading(true)
    try {
      const s = await getWorkerStatus(targetId)
      if (idRef.current === targetId) setStatus(s)
    } catch {
      // ignore
    } finally {
      if (idRef.current === targetId) setStatusLoading(false)
    }
  }

  const refreshDiskStatus = async () => {
    const targetId = idRef.current
    setDiskStatusLoading(true)
    try {
      const s = await getWorkerDiskStatus(targetId)
      if (idRef.current === targetId) setDiskStatus(s)
    } catch {
      if (idRef.current === targetId) setDiskStatus(null)
    } finally {
      if (idRef.current === targetId) setDiskStatusLoading(false)
    }
  }

  // 进入 disks Tab 时拉一次逐盘运行时状态（列表页与其他 Tab 不拉实时状态）
  useEffect(() => {
    if (activeTab !== 'disks') return
    let cancelled = false
    setDiskStatusLoading(true)
    getWorkerDiskStatus(id)
      .then((s) => { if (!cancelled) setDiskStatus(s) })
      .catch(() => { if (!cancelled) setDiskStatus(null) })
      .finally(() => { if (!cancelled) setDiskStatusLoading(false) })
    return () => { cancelled = true }
  }, [activeTab, id])

  const handleDelete = async (extra) => {
    try {
      await deleteWorker(id, extra.delete_disk, extra.ignore_missing)
      navigate('/workers')
    } catch (e) {
      setActionToast({ tone: 'error', message: e.message })
    }
  }

  // 删除单个系统盘后刷新台账与默认启动表单（default_disk / menu_default 可能被联动清除）
  const reloadWorkerAndBoot = async () => {
    const targetId = id
    const seq = reloadSeqRef.current + 1
    reloadSeqRef.current = seq
    const [w, bv, nextCred] = await Promise.all([
      getWorker(targetId),
      getWorkerBootDiagnostic(targetId).catch(() => null),
      getWorkerCredential(targetId).catch(() => null),
    ])
    if (idRef.current !== targetId || reloadSeqRef.current !== seq) return
    setWorker(w)
    setCred(nextCred)
    setBootForm({
      disk: w.default_disk || '',
      menu_default: w.boot?.menu_default || w.boot?.['menu-default'] || '',
      menu_timeout: w.boot?.menu_timeout ?? w.boot?.['menu-timeout'] ?? '',
      clear_timeout: false,
    })
    setBootVarsCode(bootVarsScript(bv))
    setBootVarsJson(bv)
  }

  const handleDeleteDisk = async (osTag, extra) => {
    setDeletingDisk(osTag)
    try {
      await deleteWorkerDisk(id, osTag, extra.delete_file, extra.ignore_missing)
      await reloadWorkerAndBoot()
    } catch (e) {
      setActionToast({ tone: 'error', message: e.message })
    } finally {
      setDeletingDisk(null)
    }
  }

  const handleCreateDisk = async (e) => {
    e.preventDefault()
    setCreatingDisk(true)
    setDiskCreateError(null)
    const body = { type: diskForm.type, os: diskForm.os, os_version: diskForm.os_version.trim() }
    if (diskForm.type === 'master') {
      body.name = diskForm.name.trim()
    } else {
      body.size = diskForm.size.trim()
    }
    if (diskForm.disk_agent) {
      body.disk_agent = diskForm.disk_agent
    }
    try {
      await createWorkerDisk(id, body)
      await reloadWorkerAndBoot()
      setDiskModalOpen(false) // 创建成功关闭弹窗，表单不占用页面空间
    } catch (err) {
      setDiskCreateError(err.message)
    } finally {
      setCreatingDisk(false)
    }
  }

  const handleSaveBoot = async (e) => {
    e.preventDefault()
    setSavingBoot(true)
    setBootSaveError(null)
    const body = {}
    if (bootForm.disk === '__clear__') body.disk = null
    else if (bootForm.disk) body.disk = bootForm.disk
    if (bootForm.menu_default === '__clear__') body.menu_default = null
    else if (bootForm.menu_default) body.menu_default = bootForm.menu_default
    if (bootForm.clear_timeout) body.menu_timeout = null
    else if (bootForm.menu_timeout !== '' && bootForm.menu_timeout !== undefined) {
      body.menu_timeout = Number(bootForm.menu_timeout)
    }
    if (Object.keys(body).length === 0) {
      setBootSaveError(t('workerDetail.bootNothing'))
      setSavingBoot(false)
      return
    }
    try {
      await setWorkerDefaultBoot(id, body)
      await reloadWorkerAndBoot()
    } catch (err) {
      setBootSaveError(err.message)
    } finally {
      setSavingBoot(false)
    }
  }

  const handleSaveMac = async () => {
    setMacSaving(true)
    setMacError(null)
    try {
      const w = await updateWorkerMac(id, macValue.trim())
      setWorker(w)
      setMacEdit(false)
      setMacValue('')
    } catch (err) {
      setMacError(err.message)
    } finally {
      setMacSaving(false)
    }
  }

  // 凭据生成：由控制面生成并写入密钥库，浏览器与响应都不接触明文
  const handleSetCredential = async () => {
    setCredBusy(true)
    setCredError(null)
    try {
      await generateWorkerCredential(id)
    } catch (err) {
      setCredError(err.message)
      setCredBusy(false)
      return
    }
    try {
      await reloadWorkerAndBoot()
    } catch {
      // 写操作已成功；刷新失败只把凭据显示置为不可用，不误报为设置失败
      setCred(null)
    } finally {
      setCredBusy(false)
    }
  }

  const handleRevokeCredential = async () => {
    setCredBusy(true)
    setCredError(null)
    try {
      await revokeWorkerCredential(id)
    } catch (err) {
      setCredError(err.message)
      setCredBusy(false)
      return
    }
    try {
      await reloadWorkerAndBoot()
    } catch {
      setCred(null)
    } finally {
      setCredBusy(false)
    }
  }

  // 推送状态文案（ok 单目标不展开明细；failed 列原因）
  const PUSH_LABEL = {
    ok: t('workerDetail.pushOk'),
    degraded: t('workerDetail.pushDegraded'),
    failed: t('workerDetail.pushFailed'),
    pending: t('workerDetail.pushPending'),
    'n/a': t('workerDetail.pushNa'),
  }
  const renderCredentialPush = () => {
    const push = cred?.push
    if (!push || push.result === 'none') return null
    const label = PUSH_LABEL[push.result] || push.result
    const agents = push.agents || []
    const details = agents.filter((a) => a.result !== 'ok')
    return (
      <div className="cred-push">
        <span className="info-label">{t('workerDetail.credentialPush')}</span>
        <span className="cred-push-body">
          <Badge variant={push.result === 'ok' ? 'ok' : push.result === 'failed' ? 'failed' : 'degraded'}>
            {label}
          </Badge>
          {(details.length > 0 ? details : agents.length > 1 ? agents : []).map((a) => (
            <span key={a.agent_id} className="cred-agent">
              <span className="info-mono">{a.agent_id}</span>
              <span>{PUSH_LABEL[a.result] || a.result}</span>
              {a.error && <span className="cred-agent-error">{a.error}</span>}
            </span>
          ))}
        </span>
      </div>
    )
  }

  if (loading) return (
    <div>
      <div className="detail-nav">
        <Link to="/workers" className="back-link">{t('workerDetail.back')}</Link>
      </div>
      <p className="page-loading">{t('common.loading')}</p>
    </div>
  )
  if (error) return (
    <div>
      <div className="detail-nav">
        <Link to="/workers" className="back-link">{t('workerDetail.back')}</Link>
      </div>
      <ErrorBanner message={error} onRetry={() => setNonce((n) => n + 1)} />
    </div>
  )
  if (!worker) return <EmptyState message={t('workerDetail.notFoundMsg')} />

  const { disks = [], cd, mac } = worker
  // 凭据按盘生效：盘标识权威 = NQN，缺 NQN 的存量盘不支持 NVMe-oF 凭据（与后端推送目标口径一致），
  // 故无 NVMe-oF 盘时整个页签不出现（不支持即隐藏）
  const hasNvmeof = disks.some((d) => d.nqn)

  // 引导加密姿态（段 2.5）：结论只认 /boot-vars 投影（api/posture.js），
  // capabilities.port.ready 与 credential.exists 只做归因、不用于下结论。
  // 端口/后端取自「默认启动盘」所在节点——控制面裁决引导变量时同样按默认盘选 target。
  const bootDisk = disks.find((d) => d.os_tag === worker.default_disk) || disks.find((d) => d.nqn)
  const bootAgent = (agentsAll || []).find((a) => a.id === bootDisk?.agent) || null
  const dataPort = bootAgent?.capabilities?.port || null
  const posture = deriveEncryptionPosture({
    hasNvmeofDisk: hasNvmeof,
    backend: bootAgent?.capabilities?.backend,
    port: dataPort,
    credentialExists: cred?.exists,
    bootVars: bootVarsJson,
  })

  return (
    <div>
      <div className="detail-nav">
        <Link to="/workers" className="back-link">
          {t('workerDetail.back')}
        </Link>
      </div>

      <div className="detail-header">
        <div className="detail-title-row">
          <h2 className="page-title" style={{ marginBottom: 0 }}>
            {worker.worker_id}
          </h2>
          <Badge>{statusLabel(t, worker.state || 'unknown')}</Badge>
        </div>
        <div className="detail-header-actions">
          <Button
            variant="secondary"
            onClick={() => {
              setActiveTab('disks')
              setDiskModalOpen(true)
            }}
          >
            {t('workerDetail.createDisk')}
          </Button>
          <ConfirmAction
            trigger={<Button variant="danger">{t('workerDetail.delete')}</Button>}
            message={t('workerDetail.deleteConfirm', { id })}
            onConfirm={handleDelete}
            extraFields={[
              { name: 'delete_disk', label: t('workerDetail.deleteDisk') },
              { name: 'ignore_missing', label: t('workerDetail.ignoreMissing') },
            ]}
          />
        </div>
      </div>

      {/* 分类 Tab：基本信息 / 系统盘 / 启动配置 / 光驱 / NVMe-oF 凭据（有 NVMe-oF 盘才出现）/ 实时状态 */}
      <div className="agent-tabs" role="tablist" aria-label={worker.worker_id}>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'identity'}
          className={`agent-tab${activeTab === 'identity' ? ' active' : ''}`}
          onClick={() => setActiveTab('identity')}
        >
          {t('workerDetail.tabIdentity')}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'disks'}
          className={`agent-tab${activeTab === 'disks' ? ' active' : ''}`}
          onClick={() => setActiveTab('disks')}
        >
          {t('workerDetail.tabDisks')}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'boot'}
          className={`agent-tab${activeTab === 'boot' ? ' active' : ''}`}
          onClick={() => setActiveTab('boot')}
        >
          {t('workerDetail.tabBoot')}
        </button>
        {cd && (
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'cd'}
            className={`agent-tab${activeTab === 'cd' ? ' active' : ''}`}
            onClick={() => setActiveTab('cd')}
          >
            {t('workerDetail.tabCd')}
          </button>
        )}
        {hasNvmeof && (
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'credential'}
            className={`agent-tab${activeTab === 'credential' ? ' active' : ''}`}
            onClick={() => setActiveTab('credential')}
          >
            {t('workerDetail.tabCredential')}
          </button>
        )}
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'status'}
          className={`agent-tab${activeTab === 'status' ? ' active' : ''}`}
          onClick={() => setActiveTab('status')}
        >
          {t('workerDetail.tabStatus')}
        </button>
      </div>

      {activeTab === 'identity' && (
        <>
      {/* Identity */}
      <Divider>{t('workerDetail.identity')}</Divider>
      <Card className="detail-card">
        <InfoRow label={t('workerDetail.workerId')} value={worker.worker_id} mono />
        <InfoRow label={t('workerDetail.hostname')} value={worker.hostname} mono />
        <div className="info-row">
          <span className="info-label">{t('workerDetail.mac')}</span>
          {macEdit ? (
            <span className="mac-edit-fields">
              <Input
                name="mac_edit"
                value={macValue}
                onChange={(e) => setMacValue(e.target.value)}
                placeholder={t('workers.macPlaceholder')}
              />
              <Button onClick={handleSaveMac} disabled={macSaving}>
                {macSaving ? t('workerDetail.macSaving') : t('workerDetail.macSave')}
              </Button>
              <Button variant="ghost" onClick={() => { setMacEdit(false); setMacError(null) }} disabled={macSaving}>
                {t('workers.cancel')}
              </Button>
            </span>
          ) : (
            <span className="mac-display">
              <span className="info-value info-mono">{mac || '—'}</span>
              <Button
                variant="ghost"
                className="mac-edit-btn"
                onClick={() => { setMacValue(mac || ''); setMacEdit(true) }}
              >
                {t('workerDetail.macEdit')}
              </Button>
            </span>
          )}
        </div>
        {macEdit && <p className="mac-edit-hint">{t('workerDetail.macHint')}</p>}
        {macError && <p className="mac-edit-error">{macError}</p>}
        <InfoRow
          label={t('workerDetail.os')}
          value={disks.map(diskLabel).join(', ') || t('workerDetail.noDisk')}
        />
        <InfoRow label={t('workerDetail.arch')} value={worker.arch} />
        <InfoRow label={t('workerDetail.state')} value={statusLabel(t, worker.state || 'unknown')} />
      </Card>
        </>
      )}

      {activeTab === 'credential' && hasNvmeof && (
        // NVMe-oF 认证凭据（DHHC-1，按 worker 跟盘）：引导加密姿态 + 保存态 + 逐 Agent 推送状态 + 生成/轮换/吊销
        <Card className="detail-card">
          {/* 引导加密姿态：结论只认 /boot-vars 投影；port/credential 仅用于归因（见 api/posture.js） */}
          <div className="info-row">
            <span className="info-label">{t('workerDetail.encPosture')}</span>
            <span className="enc-line">
              {posture.state === 'encrypted' && (
                <>
                  <Badge variant="ok">{t('workerDetail.encActiveBadge')}</Badge>
                  <span className="info-value">{t('workerDetail.encActive')}</span>
                </>
              )}
              {posture.state === 'refused' && (
                <>
                  <Badge variant="error">{t('workerDetail.encRefusedBadge')}</Badge>
                  <span className="info-value">
                    {posture.reason === 'port_not_ready'
                      ? t('workerDetail.encRefusedPort')
                      : posture.reason === 'no_credential'
                        ? t('workerDetail.encRefusedNoKey')
                        : posture.reason === 'invalid_storager_ip'
                          ? t('workerDetail.encRefusedAddress')
                          : posture.reason === 'data_plane_family_mismatch'
                            ? t('workerDetail.encRefusedFamily')
                            : t('workerDetail.encRefusedEmpty')}
                  </span>
                </>
              )}
              {posture.state === 'n/a' && (
                <>
                  <Badge>{t('workerDetail.encNaBadge')}</Badge>
                  <span className="info-value">{t('workerDetail.encNa')}</span>
                </>
              )}
              {posture.state === 'unavailable' && (
                <>
                  <Badge>{t('workerDetail.encUnavailableBadge')}</Badge>
                  <span className="info-value">{t('workerDetail.encUnavailable')}</span>
                </>
              )}
            </span>
          </div>
          {/* 数据面端口：仅 nvmet 后端显示（不支持即隐藏）；端口信息取自盘所在 Agent 的 capabilities.port */}
          {bootAgent?.capabilities?.backend === 'nvmet' && (
            <div className="info-row">
              <span className="info-label">{t('workerDetail.dataPort')}</span>
              <span className="enc-line">
                {dataPort ? (
                  <>
                    <span className="info-value info-mono">
                      {formatDataPlanePort(dataPort)}
                    </span>
                    <Badge variant={dataPort.ready ? 'ok' : 'error'}>
                      {dataPort.ready ? t('workerDetail.portReady') : t('workerDetail.portNotReady')}
                    </Badge>
                  </>
                ) : (
                  <Badge variant="error">{t('workerDetail.dataPortDisabled')}</Badge>
                )}
              </span>
            </div>
          )}
          {cred === null ? (
            <p className="page-muted">{t('workerDetail.credentialUnavailable')}</p>
          ) : (
            <>
              <div className="info-row">
                <span className="info-label">{t('workerDetail.credentialState')}</span>
                <span className="cred-state">
                  <Badge variant={cred.exists ? 'ok' : 'default'}>
                    {cred.exists ? t('workerDetail.credentialSetState') : t('workerDetail.credentialNone')}
                  </Badge>
                  {cred.exists && <span className="info-value info-mono">{cred.secret_hash}</span>}
                </span>
              </div>
              {cred.exists && (
                <InfoRow label={t('workerDetail.credentialUpdated')} value={cred.updated_at} mono />
              )}
              {renderCredentialPush()}
              <p className="cred-hint">{t('workerDetail.credentialHint')}</p>
              <div className="cred-actions">
                <ConfirmAction
                  trigger={
                    <Button disabled={credBusy}>
                      {credBusy
                        ? t('workerDetail.credentialBusy')
                        : cred.exists
                          ? t('workerDetail.credentialRotate')
                          : t('workerDetail.credentialSet')}
                    </Button>
                  }
                  message={t('workerDetail.credentialSetConfirm', { id })}
                  onConfirm={handleSetCredential}
                />
                {cred.exists && (
                  <ConfirmAction
                    trigger={
                      <Button variant="danger" disabled={credBusy}>
                        {t('workerDetail.credentialRevoke')}
                      </Button>
                    }
                    message={t('workerDetail.credentialRevokeConfirm', { id })}
                    onConfirm={handleRevokeCredential}
                  />
                )}
              </div>
              {credError && <p className="create-error">{credError}</p>}
            </>
          )}
        </Card>
      )}

      {activeTab === 'disks' && (
        <>
          {/* 工具栏：盘数量 + 创建按钮（建盘表单收进全局弹窗，不占页面空间） */}
          <div className="disks-toolbar">
            <span className="disks-meta">
              {t('workerDetail.diskCount', { count: disks.length })}
            </span>
            <div className="disks-toolbar-actions">
              <Button variant="ghost" onClick={refreshDiskStatus} disabled={diskStatusLoading}>
                {diskStatusLoading ? t('workerDetail.diskStatusLoading') : t('workerDetail.refreshStatus')}
              </Button>
              <Button variant="secondary" onClick={() => setDiskModalOpen(true)}>
                {t('workerDetail.createDisk')}
              </Button>
            </div>
          </div>

          {/* 系统盘卡片：默认收起核心属性（系统/来源/大小），点击展开全部参数 */}
          {disks.length > 0 && (
            <div className="disk-cards">
              {disks.map((d, i) => {
                const expanded = expandedDisk === d.os_tag
                const masterSize =
                  d.source?.type === 'master' ? masterSizeBy[d.source.name] : null
                const st = diskStatus?.disks?.find((x) => x.os_tag === d.os_tag) || null
                return (
                  <div
                    key={d.iqn || `disk-${i}`}
                    className={`disk-card${expanded ? ' expanded' : ''}`}
                  >
                    <button
                      type="button"
                      className="disk-card-head"
                      onClick={() => setExpandedDisk(expanded ? null : d.os_tag)}
                      aria-expanded={expanded}
                    >
                      <span className="dc-os">{diskLabel(d)}</span>
                      <span className="dc-source">
                        {d.source?.type === 'master'
                          ? t('workerDetail.diskSourceMaster', { name: d.source.name })
                          : t('workerDetail.diskSourceEmpty', { size: d.source?.size || '' })}
                        {masterSize ? ` · ${formatSize(masterSize)}` : ''}
                      </span>
                      <span className="dc-arrow">{expanded ? '▾' : '▸'}</span>
                    </button>
                    {expanded && (
                      <div className="disk-card-body">
                        {(() => {
                          if (!st) {
                            return diskStatusLoading
                              ? <div className="disk-runtime-muted">{t('workerDetail.diskStatusLoading')}</div>
                              : null
                          }
                          if (st.error) {
                            return <InfoRow label={t('workerDetail.diskRuntime')} value={st.error} />
                          }
                          const sessions = Array.isArray(st.controllers) ? st.controllers.length : 0
                          const credActive = Boolean(diskStatus?.credential?.exists)
                          return (
                            <div className="disk-runtime">
                              <div className="info-row">
                                <span className="info-label">{t('workerDetail.diskExported')}</span>
                                <span className="info-value">
                                  <Badge variant={st.exported ? 'ok' : 'default'}>
                                    {st.exported ? t('workerDetail.online') : t('workerDetail.offline')}
                                  </Badge>
                                </span>
                              </div>
                              <div className="info-row">
                                <span className="info-label">{t('workerDetail.diskCredential')}</span>
                                <span className="info-value">
                                  <Badge variant={credActive ? 'ok' : 'default'}>
                                    {credActive ? t('workerDetail.credActive') : t('workerDetail.credInactive')}
                                  </Badge>
                                </span>
                              </div>
                              <div className="info-row">
                                <span className="info-label">{t('workerDetail.diskSessions')}</span>
                                <span className="info-value">
                                  {sessions > 0 ? sessions : t('workerDetail.statusNone')}
                                </span>
                              </div>
                              <div className="info-row">
                                <span className="info-label">{t('workerDetail.diskUsage')}</span>
                                <span className="info-value">
                                  {`${formatSize(st.size)} / ${formatSize(st.physical_bytes)}`}
                                </span>
                              </div>
                            </div>
                          )
                        })()}
                        <InfoRow label={t('workerDetail.osTag')} value={d.os_tag} mono />
                        {d.remark && (
                          <InfoRow label={t('workerDetail.remark')} value={d.remark} />
                        )}
                        <InfoRow label={t('workerDetail.agent')} value={d.agent} mono />
                        {d.nqn && <InfoRow label={t('workerDetail.nqn')} value={d.nqn} mono />}
                        <InfoRow label={t('workerDetail.iqn')} value={d.iqn} mono />
                        <InfoRow label={t('workerDetail.filename')} value={d.filename} mono />
                        <InfoRow label={t('workerDetail.backing')} value={d.backing} mono />
                        {d.source && (
                          <InfoRow
                            label={t('workerDetail.source')}
                            value={
                              d.source.type === 'master'
                                ? `master: ${d.source.name}`
                                : `empty: ${d.source.size}`
                            }
                          />
                        )}
                        <div className="disk-card-actions">
                          <ConfirmAction
                            trigger={
                              <Button variant="danger" disabled={deletingDisk !== null}>
                                {deletingDisk === d.os_tag ? t('workerDetail.deletingDisk') : t('workerDetail.deleteSystemDisk')}
                              </Button>
                            }
                            message={t('workerDetail.deleteDiskConfirm', { id, os: diskLabel(d) })}
                            onConfirm={(extra) => handleDeleteDisk(d.os_tag, extra)}
                            extraFields={[
                              { name: 'delete_file', label: t('workerDetail.deleteDisk') },
                              { name: 'ignore_missing', label: t('workerDetail.ignoreMissing') },
                            ]}
                          />
                        </div>
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          )}

          {/* 建盘全局弹窗：表单不占用页面空间 */}
          {diskModalOpen && (
            <Modal
              title={t('workerDetail.createDisk')}
              width="640px"
              closable={!creatingDisk}
              onClose={() => !creatingDisk && setDiskModalOpen(false)}
              footer={
                <>
                  <Button type="submit" form="worker-disk-create" disabled={creatingDisk}>
                    {creatingDisk ? t('workers.creating') : t('workers.createBtn')}
                  </Button>
                  <Button
                    variant="ghost"
                    onClick={() => setDiskModalOpen(false)}
                    disabled={creatingDisk}
                  >
                    {t('workers.cancel')}
                  </Button>
                </>
              }
            >
              <form id="worker-disk-create" onSubmit={handleCreateDisk}>
                <p className="create-hint">{t('workerDetail.createDiskHint')}</p>
                <div className="create-form-grid">
                  <Input
                    label={t('workers.os')}
                    name="os"
                    value={diskForm.os}
                    onChange={(e) => { setDiskForm((prev) => ({ ...prev, os: e.target.value })) }}
                    placeholder={t('workers.plan.osPlaceholder')}
                    required
                  />
                  <Input
                    label={t('workers.plan.osVersion')}
                    name="os_version"
                    value={diskForm.os_version}
                    onChange={(e) => { setDiskForm((prev) => ({ ...prev, os_version: e.target.value })) }}
                    placeholder={t('workers.plan.osVersionPlaceholder')}
                  />
                  <Select
                    label={t('workers.plan.type')}
                    name="type"
                    value={diskForm.type}
                    onChange={(e) => { setDiskForm((prev) => ({ ...prev, type: e.target.value })) }}
                    options={DISK_TYPE_OPTIONS}
                  />
                  {diskForm.type === 'master' ? (
                    <Select
                      label={t('workers.plan.masterName')}
                      name="disk_name"
                      value={diskForm.name}
                      onChange={(e) => {
                        // 选中已登记标签的母盘自动带出 os/os_version（标签为备注，可再改）
                        const picked = masterOptions.find((m) => m.value === e.target.value)
                        setDiskForm((prev) => ({
                          ...prev,
                          name: e.target.value,
                          os: picked?.os || prev.os,
                          os_version: picked?.os_version || '',
                        }))
                      }}
                      options={masterOptions}
                      placeholder={masterOptions.length === 0 ? t('workers.plan.noMasters') : t('workers.plan.masterPlaceholder')}
                      required
                    />
                  ) : (
                    <Input
                      label={t('workers.plan.size')}
                      name="disk_size"
                      value={diskForm.size}
                      onChange={(e) => { setDiskForm((prev) => ({ ...prev, size: e.target.value })) }}
                      placeholder={t('workers.plan.sizePlaceholder')}
                      required
                    />
                  )}
                  {agentsList.length > 0 && (
                    <Select
                      label={t('workers.diskAgent')}
                      name="disk_agent"
                      value={diskForm.disk_agent}
                      onChange={(e) => {
                        // 切换节点后母盘清单随之过滤，已选母盘不再有效则清空
                        setDiskForm((prev) => ({ ...prev, disk_agent: e.target.value, name: '' }))
                      }}
                      options={agentsList.map((a) => ({
                        value: a.id,
                        label: `${a.id}${a.storager_ip ? ` (${a.storager_ip})` : ''}`,
                      }))}
                    />
                  )}
                </div>
                {diskCreateError && <p className="create-error">{diskCreateError}</p>}
              </form>
            </Modal>
          )}
        </>
      )}

      {/* Default Boot */}
      {activeTab === 'boot' && (
        <>
      <Divider>{t('workerDetail.defaultBoot')}</Divider>
      <Card className="detail-card">
        <InfoRow label={t('workerDetail.defaultDisk')} value={worker.default_disk || '—'} mono />
        <InfoRow
          label={t('workerDetail.menuDefault')}
          value={worker.boot?.menu_default || worker.boot?.['menu-default'] || '—'}
          mono
        />
        <InfoRow
          label={t('workerDetail.menuTimeout')}
          value={worker.boot?.menu_timeout ?? worker.boot?.['menu-timeout'] ?? '—'}
          mono
        />
      </Card>
      <form className="create-form" onSubmit={handleSaveBoot}>
        <p className="create-hint">{t('workerDetail.defaultBootHint')}</p>
        <div className="create-form-grid">
          <Select
            label={t('workerDetail.defaultDisk')}
            name="boot_disk"
            value={bootForm.disk}
            onChange={(e) => { setBootForm((prev) => ({ ...prev, disk: e.target.value })) }}
            options={[CLEAR_OPTION, ...disks.map((d) => ({ value: d.os_tag, label: `${diskLabel(d)} (${d.os_tag})` }))]}
            disabled={disks.length === 0}
          />
          <Select
            label={t('workerDetail.menuDefault')}
            name="boot_menu_default"
            value={bootForm.menu_default}
            onChange={(e) => { setBootForm((prev) => ({ ...prev, menu_default: e.target.value })) }}
            options={[CLEAR_OPTION, ...menuOptions]}
          />
          <Input
            label={t('workerDetail.menuTimeout')}
            name="boot_menu_timeout"
            type="number"
            min="0"
            value={bootForm.menu_timeout}
            onChange={(e) => { setBootForm((prev) => ({ ...prev, menu_timeout: e.target.value })) }}
            placeholder={t('workerDetail.menuTimeoutPlaceholder')}
          />
          <label className="boot-clear">
            <input
              type="checkbox"
              checked={bootForm.clear_timeout}
              onChange={(e) => { setBootForm((prev) => ({ ...prev, clear_timeout: e.target.checked })) }}
            />
            {t('workerDetail.clearTimeout')}
          </label>
        </div>
        {bootSaveError && <p className="create-error">{bootSaveError}</p>}
        <Button type="submit" disabled={savingBoot}>
          {savingBoot ? t('workerDetail.savingBoot') : t('workerDetail.saveBoot')}
        </Button>
      </form>

      {/* Boot Vars */}
      <Divider>{t('workerDetail.bootVars')}</Divider>
      {bootVarsCode
        ? <CodeBlock code={bootVarsCode} language="ipxe" />
        : <p className="page-muted">{t('workerDetail.bootVarsUnavailable')}</p>}
        </>
      )}

      {/* CD */}
      {activeTab === 'cd' && cd && (
        <>
          <Divider>{t('workerDetail.cdrom')}</Divider>
          <Card className="detail-card">
            <InfoRow label={t('workerDetail.agent')} value={cd.agent} mono />
            <InfoRow label={t('workerDetail.iqn')} value={cd.iqn} mono />
            <InfoRow label={t('workerDetail.iso')} value={cd.iso} mono />
            <InfoRow label={t('workerDetail.backing')} value={cd.backing} mono />
          </Card>
        </>
      )}

      {/* Live Status */}
      {activeTab === 'status' && (
        <>
      <Divider>{t('workerDetail.liveStatus')}</Divider>
      {status ? (
        <Card className="detail-card">
          {status.actual?.dnsmasq && (
            <InfoRow
              label={t('workerDetail.dnsmasq')}
              value={`${status.actual.dnsmasq.hostname} \u2192 ${status.actual.dnsmasq.mac}`}
              mono
            />
          )}
          {(status.actual?.disks || []).map((d, i) => (
            <InfoRow
              key={d.os || `disk-${i}`}
              label={`${t('workerDetail.diskTarget')}${d.os ? ` (${d.os})` : ''}`}
              value={d?.exists ? t('workerDetail.exists') : t('workerDetail.notFound')}
            />
          ))}
          {status.actual?.cd !== null && (
            <InfoRow
              label={t('workerDetail.cdTarget')}
              value={status.actual?.cd?.exists ? t('workerDetail.exists') : t('workerDetail.notFound')}
            />
          )}
        </Card>
      ) : (
        <p className="page-muted">{t('workerDetail.statusUnavailable')}</p>
      )}
      <div style={{ marginTop: 12 }}>
        <Button variant="ghost" onClick={refreshStatus} disabled={statusLoading}>
          {statusLoading ? t('workerDetail.refreshing') : t('workerDetail.refresh')}
        </Button>
      </div>
        </>
      )}
      <ToastStack>
        {actionToast && (
          <Toast tone={actionToast.tone} message={actionToast.message} onClose={() => setActionToast(null)} />
        )}
      </ToastStack>
    </div>
  )
}
