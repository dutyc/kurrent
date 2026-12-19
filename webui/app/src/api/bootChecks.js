// 引导链检查快照投影：领域判定由 GET /boot-checks 给出，前端只保留展示数据。

export function applyBootChecksSnapshot(payload) {
  if (!payload || !Array.isArray(payload.checks)) return null
  return {
    observed_at: payload.observed_at || null,
    revision: payload.revision || '',
    checks: payload.checks,
    overall: payload.overall || 'unknown',
    counted: Number(payload.counted) || 0,
    normal: Number(payload.normal) || 0,
    errors: payload.errors || {},
  }
}
