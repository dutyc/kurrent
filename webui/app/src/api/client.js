const BASE = '/api/cp';

// 会话失活全局钩子（AuthProvider 注册）：任何请求 401 → 自动回登录页
let unauthorizedHandler = null;

export function setUnauthorizedHandler(handler) {
  unauthorizedHandler = handler;
}

// 从错误响应体提取人类可读的 detail（与 CLI detailOf，cli/api.go 同语义）：
// - 字符串 detail 直用；
// - {agent, error} 对象契约（API 文档「LUN 管理」节）提取 error；
// - FastAPI 422 数组映射为 "field.path: msg"；
// - 其余对象 JSON 序列化——防御未知结构裸奔成 "[object Object]"。
export function extractDetail(payload) {
  if (!payload || typeof payload !== 'object') return '';
  const { detail } = payload;
  if (Array.isArray(detail)) {
    return detail
      .map((d) => {
        if (!d || typeof d !== 'object') return String(d);
        const msg = typeof d.msg === 'string' ? d.msg : JSON.stringify(d);
        const path = Array.isArray(d.loc) ? d.loc.slice(1).join('.') : '';
        return path ? `${path}: ${msg}` : msg;
      })
      .join('; ');
  }
  for (const c of [detail, payload.error, payload.message]) {
    if (typeof c === 'string' && c) return c;
    if (c && typeof c === 'object') {
      if (typeof c.error === 'string' && c.error) return c.error;
      try {
        return JSON.stringify(c);
      } catch {
        // 循环引用等无法序列化：继续尝试下一候选
      }
    }
  }
  try {
    // 无已知字段的非标准响应体：原样 JSON（空对象除外，交由调用侧回退到 HTTP 状态）
    const text = JSON.stringify(payload);
    return text && text !== '{}' ? text : '';
  } catch {
    return '';
  }
}

async function request(path, options = {}) {
  const {
    method = 'GET',
    body,
    params,
    raw = false,
    sessionToken = '',
    headers: extraHeaders,
    conditional = false,
    cache,
  } = options;

  let url = `${BASE}${path}`;
  if (params) {
    const sp = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== '') sp.append(k, v);
    });
    const qs = sp.toString();
    if (qs) url += `?${qs}`;
  }

  const headers = { ...(extraHeaders || {}) };

  if (sessionToken) {
    // 仅 POST /session 使用：管理 token 换会话 Cookie（此后凭据在 HttpOnly Cookie 中，
    // 前端不存任何 token——localStorage 明文凭据已退役）
    headers['Authorization'] = `Bearer ${sessionToken}`;
  }

  if (body) {
    headers['Content-Type'] = 'application/json';
  }

  const res = await fetch(url, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
    credentials: 'same-origin', // 会话 Cookie（HttpOnly，登录态）随同源请求携带
    ...(cache ? { cache } : {}),
  });

  if (res.status === 304 && conditional) {
    return { notModified: true, data: null, etag: res.headers?.get?.('etag') || '' };
  }

  if (!res.ok) {
    if (res.status === 401 && !raw && unauthorizedHandler) {
      unauthorizedHandler();
    }
    let detail = '';
    let payload = null;
    try {
      payload = await res.json();
      detail = extractDetail(payload);
    } catch {
      // 非 JSON 响应（如网关 HTML）：退回状态文本
      detail = res.statusText;
    }
    const error = new Error(detail || res.statusText || `HTTP ${res.status}`);
    error.status = res.status;
    // 原始响应体：detail 之外的字段（如放置失败的 excluded 逐节点原因）调用侧按需自取
    error.payload = payload;
    const meta = payload && typeof payload === 'object'
      ? (payload.detail && typeof payload.detail === 'object' && !Array.isArray(payload.detail)
        ? payload.detail : payload)
      : null;
    if (meta && typeof meta === 'object') {
      if (typeof meta.code === 'string') error.code = meta.code;
      if (meta.params && typeof meta.params === 'object' && !Array.isArray(meta.params)) {
        error.params = meta.params;
      }
      if (typeof meta.agent === 'string') error.agent = meta.agent;
    }
    throw error;
  }

  const data = await res.json();
  if (conditional) {
    return { notModified: false, data, etag: res.headers?.get?.('etag') || '' };
  }
  return data;
}

// ===== Auth（会话与身份） =====
export function whoami() {
  // 探测当前凭据：浏览器携带管理证书（mTLS）→ 200 直接进入；否则 401 → 登录页
  return request('/whoami', { raw: true });
}

export function sessionLogin(token) {
  // 管理 token → POST /session 换 HttpOnly 会话 Cookie（TTL 7 天滑动续期）
  return request('/session', { method: 'POST', raw: true, sessionToken: token });
}

export function sessionLogout() {
  // 登出：清除会话 Cookie（无状态签名会话，服务端无吊销态）
  return request('/session', { method: 'DELETE', raw: true });
}

// ===== Health =====
export function healthz() {
  return request('/healthz');
}

// ===== Boot Vars =====
// 管理面读取脱敏诊断投影（与 /boot-vars 同一判定；密钥只返回存在标志与占位符）
export function getWorkerBootDiagnostic(workerId) {
  return request(`/workers/${encodeURIComponent(workerId)}/boot-diagnostic`);
}

// 引导链状态：UEFI 固件能力、脚本链与菜单可用性（控制面解析 dnsmasq 与 iPXE 脚本后返回）
export function getBootAssets() {
  return request('/boot-assets');
}

export function getBootChecks({ etag } = {}) {
  return request('/boot-checks', {
    ...(etag ? { headers: { 'If-None-Match': etag } } : {}),
    conditional: true,
    cache: 'no-store',
  });
}

// ===== Control-plane status =====
export function getControlPlaneStatus({ etag } = {}) {
  // 控制面状态快照（GET /status）：带 If-None-Match，内容未变化时返回
  // { notModified: true, data: null, etag }，调用方复用上次快照。
  return request('/status', {
    ...(etag ? { headers: { 'If-None-Match': etag } } : {}),
    conditional: true,
    cache: 'no-store',
  });
}

// ===== Settings =====
export function getEnrollmentWindow() {
  // 部署注册窗口状态: { open, opened_at, ttl_minutes, closes_at, remaining_seconds,
  //                    max_devices, admitted, remaining_devices, quota_exhausted,
  //                    platform_enrolled: [{mac, at}] }
  // （TTL 到期自动关闭，懒计算；额度用尽后不再放行新设备）
  return request('/settings/enrollment-window');
}

export function openEnrollmentWindow(ttlMinutes, maxDevices = null) {
  // TTL 上限来自 spec.registration；max_devices 同上限，null = 不限
  // 已开启返回 409（先关闭再开）
  return request('/settings/enrollment-window', {
    method: 'POST',
    body: { ttl_minutes: ttlMinutes, max_devices: maxDevices },
  });
}

export function closeEnrollmentWindow() {
  return request('/settings/enrollment-window', { method: 'DELETE' });
}

export function getEnforcement() {
  // TPM 证明强制开关（默认开启；关闭仅用于过渡/排障）
  return request('/settings/enforcement');
}

export function setEnforcement(enabled) {
  return request('/settings/enforcement', { method: 'PUT', body: { enabled } });
}

// ===== Agents =====
export function getAgents(live = true) {
  return request('/agents', { params: { live } });
}

export function updateAgent(agentId, data) {
  return request(`/agents/${agentId}`, { method: 'PUT', body: data });
}

export function issueBootstrapToken(agentId) {
  // 签发 bootstrap token：省略 agent_id 时由控制面分配新身份；显式传入用于恢复已有身份
  const body = { usage: 'bootstrap' };
  if (agentId) body.agent_id = agentId;
  return request('/pki/tokens', { method: 'POST', body });
}

export function probeAgent(data) {
  return request('/agents/probe', { method: 'POST', body: data });
}

// ===== Credentials（token 台账：列表 / 吊销 / 签发管理 token） =====
export function getTokens() {
  // 未过期 token 条目：{token_id, usage, groups, scopes, uses, max_uses, component,
  // agent_id, name, created_at, expires_at, last_used_at}；不返回明文与 hash
  return request('/pki/tokens');
}

export function revokeToken(tokenId) {
  // 吊销 = 删条目（立即失效）；不存在 → 404
  return request(`/pki/tokens/${tokenId}`, { method: 'DELETE' });
}

export function issueAdminToken() {
  // 签发管理 token（认证器链 Bearer / WebUI 登录）；明文仅本次响应可见
  return request('/pki/tokens', { method: 'POST', body: { usage: 'admin' } });
}

// ===== Certificates（身份证书台账：用户 / 组件 / 控制面） =====
export function getUserCerts() {
  // users CA 证书（含历史吊销/过期）：{cn, groups, serial, fingerprint, created_at,
  // expires_at, revoked_at, reason, expired}
  return request('/pki/users')
}

export function getComponentCerts() {
  // nodes CA 证书：users 域字段 + agent_id + kind（agent | nvmet-host）
  return request('/pki/components')
}

export function getControlCerts() {
  // control CA 证书（控制面出站 mTLS 身份）
  return request('/pki/control')
}

export function revokeUserCert(cn, reason = 'unspecified') {
  // 省略 serial = 吊销该 CN 全部未吊销证书，并踢掉关联会话
  return request(`/pki/users/${encodeURIComponent(cn)}`, {
    method: 'DELETE',
    params: { reason },
  })
}

export function revokeComponentCert(agentId, reason = 'unspecified', serial = null) {
  // 省略 serial = 吊销该节点 client + serving 全部未吊销证书，并删除引导 token
  return request(`/pki/components/${encodeURIComponent(agentId)}`, {
    method: 'DELETE',
    params: { reason, ...(serial ? { serial } : {}) },
  })
}

export function getCaAuthorities() {
  return request('/pki/authorities')
}

export function rotateCaAuthority(kind) {
  return request(`/pki/authorities/${encodeURIComponent(kind)}/rotate`, { method: 'POST' })
}

export function activateCaAuthority(kind, rootId) {
  return request(
    `/pki/authorities/${encodeURIComponent(kind)}/active/${encodeURIComponent(rootId)}`,
    { method: 'PUT' }
  )
}

export function decommissionCaAuthority(kind, rootId) {
  return request(
    `/pki/authorities/${encodeURIComponent(kind)}/retiring/${encodeURIComponent(rootId)}`,
    { method: 'DELETE' }
  )
}

// ===== Sessions（服务端会话登记） =====
export function getSessions() {
  // {session_id, user, groups, created_at, last_seen, expires_at, cert_fp}
  return request('/sessions');
}

export function revokeSession(sessionId) {
  // 删除登记：下一请求 401
  return request(`/sessions/${sessionId}`, { method: 'DELETE' });
}

export function revokeAllSessions() {
  // 全部踢下线：清空登记并递增 epoch
  return request('/sessions', { method: 'DELETE' });
}

// ===== Agent LUNs =====
export function getAgentLuns(agentId) {
  return request(`/agents/${agentId}/luns`);
}

export function getAgentLunsOwnership(agentId) {
  return request(`/agents/${encodeURIComponent(agentId)}/luns/ownership`);
}

export function createAgentDiskLun(agentId, data) {
  return request(`/agents/${agentId}/luns/disk`, { method: 'POST', body: data });
}

export function createAgentCdLun(agentId, data) {
  return request(`/agents/${agentId}/luns/cd`, { method: 'POST', body: data });
}

export function deleteAgentLun(agentId, iqn, deleteFile = false) {
  return request(`/agents/${agentId}/luns`, {
    method: 'DELETE',
    params: { iqn, delete_file: deleteFile },
  });
}

export function scanAgentLuns(agentId) {
  return request(`/agents/${agentId}/luns/scan`, { method: 'POST' });
}

// ===== NVMe-oF storage node resources =====
function nvmeofBase(agentId) {
  return `/agents/${encodeURIComponent(agentId)}/nvmeof`;
}
function enc(value) {
  return encodeURIComponent(value);
}

export function getAgentNvmeof(agentId) {
  return request(nvmeofBase(agentId));
}

export function retryAgentNvmeof(agentId) {
  return request(`${nvmeofBase(agentId)}/retry`, { method: 'POST' });
}

export function getAgentNvmeofOperations(agentId, filters = {}) {
  return request(`${nvmeofBase(agentId)}/operations`, { params: filters });
}

export function createNvmeofVolume(agentId, data) {
  return request(`${nvmeofBase(agentId)}/volumes`, { method: 'POST', body: data });
}

export function deleteNvmeofVolume(agentId, name) {
  return request(`${nvmeofBase(agentId)}/volumes/${enc(name)}`, { method: 'DELETE' });
}

export function createNvmeofPort(agentId, data) {
  return request(`${nvmeofBase(agentId)}/ports`, { method: 'POST', body: data });
}

export function deleteNvmeofPort(agentId, portId) {
  return request(`${nvmeofBase(agentId)}/ports/${enc(portId)}`, { method: 'DELETE' });
}

export function createNvmeofSubsystem(agentId, nqn) {
  return request(`${nvmeofBase(agentId)}/subsystems`, { method: 'POST', body: { nqn } });
}

export function deleteNvmeofSubsystem(agentId, nqn) {
  return request(`${nvmeofBase(agentId)}/subsystems/${enc(nqn)}`, { method: 'DELETE' });
}

export function kickNvmeofSubsystem(agentId, nqn) {
  return request(`${nvmeofBase(agentId)}/subsystems/${enc(nqn)}/kick`, { method: 'POST' });
}

export function createNvmeofNamespace(agentId, nqn, data) {
  return request(`${nvmeofBase(agentId)}/subsystems/${enc(nqn)}/namespaces`, {
    method: 'POST',
    body: data,
  });
}

export function deleteNvmeofNamespace(agentId, nqn, nsid) {
  return request(`${nvmeofBase(agentId)}/subsystems/${enc(nqn)}/namespaces/${nsid}`, {
    method: 'DELETE',
  });
}

export function createNvmeofHost(agentId, data) {
  return request(`${nvmeofBase(agentId)}/hosts`, { method: 'POST', body: data });
}

export function setNvmeofHostCredential(agentId, hostnqn, secret) {
  return request(`${nvmeofBase(agentId)}/hosts/${enc(hostnqn)}/credential`, {
    method: 'PUT',
    body: { secret },
  });
}

export function deleteNvmeofHost(agentId, hostnqn) {
  return request(`${nvmeofBase(agentId)}/hosts/${enc(hostnqn)}`, { method: 'DELETE' });
}

export function grantNvmeofHost(agentId, nqn, hostnqn) {
  return request(
    `${nvmeofBase(agentId)}/subsystems/${enc(nqn)}/hosts/${enc(hostnqn)}`,
    { method: 'PUT' }
  );
}

export function revokeNvmeofHost(agentId, nqn, hostnqn) {
  return request(
    `${nvmeofBase(agentId)}/subsystems/${enc(nqn)}/hosts/${enc(hostnqn)}`,
    { method: 'DELETE' }
  );
}

export function attachNvmeofPort(agentId, portId, nqn) {
  return request(
    `${nvmeofBase(agentId)}/ports/${enc(portId)}/subsystems/${enc(nqn)}`,
    { method: 'PUT' }
  );
}

export function detachNvmeofPort(agentId, portId, nqn) {
  return request(
    `${nvmeofBase(agentId)}/ports/${enc(portId)}/subsystems/${enc(nqn)}`,
    { method: 'DELETE' }
  );
}

export function adoptNvmeofResource(agentId, data) {
  return request(`${nvmeofBase(agentId)}/adopt`, { method: 'POST', body: data });
}

export function discardNvmeofResource(agentId, data) {
  return request(`${nvmeofBase(agentId)}/discard`, { method: 'POST', body: data });
}

// ===== Masters =====
export function getMasters() {
  // 聚合列出全部启用磁盘角色 Agent 上的母盘: { agents: [{ agent, storager_ip, masters: [{name,size,mtime,os?,os_version?}] }] }
  return request('/masters');
}

export function setMasterTag(agentId, masterName, os, osVersion = '', remark = '') {
  // 登记母盘标签（控制面台账，备注性质）
  return request(`/agents/${agentId}/masters/${encodeURIComponent(masterName)}/tag`, {
    method: 'PUT',
    body: { os, os_version: osVersion, remark },
  });
}

export function clearMasterTag(agentId, masterName) {
  return request(`/agents/${agentId}/masters/${encodeURIComponent(masterName)}/tag`, {
    method: 'DELETE',
  });
}

// ===== Workers =====
export function createWorker(data) {
  return request('/workers', { method: 'POST', body: data });
}

export function batchCreateWorkers(data) {
  return request('/workers/batch', { method: 'POST', body: data });
}

export function getWorkers() {
  return request('/workers');
}

export function getWorkerConnectionStatus({ etag } = {}) {
  // Worker 在线连接批量状态（GET /workers/connection-status）：状态与总体统计由控制面裁决；
  // 带 If-None-Match，内容未变化时返回 { notModified: true, data: null, etag }。
  return request('/workers/connection-status', {
    ...(etag ? { headers: { 'If-None-Match': etag } } : {}),
    conditional: true,
    cache: 'no-store',
  });
}

export function getWorker(workerId) {
  return request(`/workers/${workerId}`);
}

export function createWorkerDisk(workerId, data) {
  return request(`/workers/${workerId}/luns/disk`, { method: 'POST', body: data });
}

export function batchCreateWorkerDisks(data) {
  // 批量创建：{ type, os, name|size, targets: [{worker_id, agent}] }
  return request('/workers/luns/disk/batch', { method: 'POST', body: data });
}

export function deleteWorkerDisk(workerId, osTag, deleteFile = false, ignoreMissing = false) {
  return request(`/workers/${workerId}/luns/disk/${encodeURIComponent(osTag)}`, {
    method: 'DELETE',
    params: {
      delete_file: deleteFile,
      ignore_missing_target: ignoreMissing,
    },
  });
}

export function setWorkerDefaultBoot(workerId, data) {
  // disk(os_tag) / menu_default / menu_timeout 可设可清；传 null 清除对应项
  return request(`/workers/${workerId}/default-disk`, { method: 'PUT', body: data });
}

export function getWorkerDiskStatus(workerId) {
  // 逐盘运行时状态：{ worker_id, credential:{exists,secret_hash?},
  //   disks:[{os_tag,os,nqn,iqn,exported,hosts,controllers,size,physical_bytes,error}] }
  return request(`/workers/${encodeURIComponent(workerId)}/disks/status`);
}

export function batchDeleteWorkerDisks(data) {
  // { targets:[{worker_id,os_tag}] | workers:[...], delete_file, ignore_missing_target, dry_run }
  return request('/workers/luns/disk/batch-delete', { method: 'POST', body: data });
}

export function batchSetWorkerDefaultBoot(data) {
  // { targets:[{worker_id,os_tag}] | workers:[...], os, os_version, dry_run }
  return request('/workers/default-disk/batch', { method: 'PUT', body: data });
}

export function updateWorkerMac(workerId, mac) {
  // 修改 MAC 绑定（hostname 不变），审计记录旧/新 MAC
  return request(`/workers/${workerId}/mac`, { method: 'PUT', body: { mac } });
}

// ===== Worker 凭据（NVMe-oF DHHC-1：查看 / 设置 / 吊销） =====
export function getWorkerCredential(workerId) {
  // { worker_id, exists, secret_hash?, created_at?, updated_at?,
  //   push: { result: ok|failed|pending|n/a|none, updated_at, agents: [{agent_id, result, error?, updated_at}] } }
  return request(`/workers/${encodeURIComponent(workerId)}/credential`);
}

export function setWorkerCredential(workerId, secret) {
  // 设置/轮换 DHHC-1 密钥；响应含逐 Agent 推送状态（未送达由控制面对账线程自动重试）
  return request(`/workers/${encodeURIComponent(workerId)}/credential`, {
    method: 'PUT',
    body: { secret },
  });
}

export function generateWorkerCredential(workerId) {
  return request(`/workers/${encodeURIComponent(workerId)}/credential/generate`, { method: 'POST' });
}

export function revokeWorkerCredential(workerId) {
  return request(`/workers/${encodeURIComponent(workerId)}/credential`, { method: 'DELETE' });
}

export function getWorkerStatus(workerId) {
  return request(`/workers/${workerId}/status`);
}

export function deleteWorker(workerId, deleteDisk = false, ignoreMissing = false) {
  return request(`/workers/${workerId}`, {
    method: 'DELETE',
    params: {
      delete_disk: deleteDisk,
      ignore_missing_target: ignoreMissing,
    },
  });
}

export function batchDeleteWorkers(workerIds, deleteDisk = false, ignoreMissing = false) {
  return request('/workers/delete/batch', {
    method: 'POST',
    body: {
      worker_ids: workerIds,
      delete_disk: Boolean(deleteDisk),
      ignore_missing_target: Boolean(ignoreMissing),
    },
  });
}

// ===== Devices（设备池） =====
export function getDevices(state = 'all') {
  return request('/devices', { params: { state } });
}

export function getDevice(mac) {
  return request(`/devices/${encodeURIComponent(mac)}`);
}

export function createDevice(data) {
  return request('/devices', { method: 'POST', body: data });
}

export function importDevices(entries) {
  return request('/devices/import', { method: 'POST', body: { entries } });
}

export function bindDevice(mac, workerId, force = false) {
  return request(`/devices/${encodeURIComponent(mac)}/bind`, {
    method: 'POST',
    params: { worker_id: workerId, force },
  });
}

export function unbindDevice(mac) {
  return request(`/devices/${encodeURIComponent(mac)}/bind`, { method: 'DELETE' });
}

export function approveDeviceBaseline(mac) {
  // 批准设备最近一次证明上报的 PCR 摘要为新平台基线（固件/启动配置变更后使用）
  return request(`/devices/${encodeURIComponent(mac)}/approve-baseline`, { method: 'POST' });
}

export function setDeviceBootFirmware(mac, bootFirmware) {
  // 切换设备首跳固件：snponly（默认）或 full（全驱动）；已绑定时同步重投影 DHCP 标签
  return request(`/devices/${encodeURIComponent(mac)}/boot-firmware`, {
    method: 'PUT',
    body: { boot_firmware: bootFirmware },
  });
}

export function batchBindPreview(data) {
  return request('/devices/bind/batch/preview', { method: 'POST', body: data });
}

export function batchBind(data) {
  return request('/devices/bind/batch', { method: 'POST', body: data });
}

// ===== Operations =====
// order='desc' 取最新一页（新到旧），仅用于概览类查询；默认按写入顺序增量读取。
export function getOperations(since = 0, limit = 50, mac = null, order = null, filters = null, before = null) {
  return request('/operations', {
    params: {
      since,
      limit,
      mac,
      order,
      ...(before != null ? { before } : {}),
      ...(filters || {}),
    },
  });
}
