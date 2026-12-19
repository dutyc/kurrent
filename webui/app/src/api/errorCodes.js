// API 稳定错误 code → i18n key；未知 code 回退服务端人类 message（不猜字符串）。

const REASON_KEYS = {
  invalid_mac: 'devices.wizard.reason.invalidMac',
  duplicate_in_manifest: 'devices.wizard.reason.duplicate',
  device_not_registered: 'devices.wizard.reason.notInPool',
  device_revoked: 'devices.wizard.reason.revoked',
  device_already_bound: 'devices.wizard.reason.deviceBound',
  device_no_tpm_identity: 'devices.wizard.reason.noTpmIdentity',
  device_no_tpm_fingerprint: 'devices.wizard.reason.noTpmFingerprint',
  worker_not_found: 'devices.wizard.reason.workerNotFound',
  worker_already_bound: 'devices.wizard.reason.workerBound',
  already_bound: 'devices.wizard.reason.alreadyBound',
  dnsmasq_conflict: 'devices.wizard.reason.dnsmasqConflict',
};

const AGENT_ERROR_KEYS = {
  agent_tls_error: 'agentLuns.errTls',
  agent_identity_mismatch: 'agentLuns.errIdentity',
  agent_unreachable: 'agentLuns.errUnreachable',
  agent_timeout: 'agentLuns.errTimeout',
  agent_http_error: 'agentLuns.errHttp',
  agent_invalid_response: 'agentLuns.errInvalidResponse',
  agent_config_error: 'agentLuns.errConfig',
  storage_error: 'agentLuns.errGeneric',
};

function paramsForReason(code, params = {}) {
  if (code === 'worker_not_found') return { worker: params.worker_id ?? params.worker ?? '—' };
  if (code === 'device_already_bound') return { worker: params.worker_id ?? params.worker ?? '—' };
  if (code === 'worker_already_bound') return { mac: params.mac ?? '—' };
  return params;
}

export function reasonLabel(t, item) {
  if (!item) return '—';
  if (typeof item === 'string') return item;
  const key = REASON_KEYS[item.code];
  if (key) return t(key, paramsForReason(item.code, item.params || {}));
  return item.reason || item.error || '—';
}

export function agentErrorLabel(t, err) {
  const code = err?.code || err?.payload?.code || err?.payload?.detail?.code || '';
  const key = AGENT_ERROR_KEYS[code];
  if (key) return t(key);
  return t('agentLuns.errGeneric');
}
