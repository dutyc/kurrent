// 控制面状态快照投影：把 /status 响应合并进页面现有快照形状。
// 单个分量失败（errors 有对应键）时保留上次数据，由页面展示错误横幅。

const FIELD_MAP = [
  ['boot_assets', 'assets'],
  ['workers', 'workers'],
  ['devices', 'devices'],
  ['agents', 'agents'],
  ['enrollment_window', 'window'],
  ['recent_operations', 'ops'],
]

export function applyStatusSnapshot(previous, payload) {
  const errors = payload?.errors || {}
  const next = {}
  for (const [source, target] of FIELD_MAP) {
    if (Object.prototype.hasOwnProperty.call(errors, source)) {
      next[target] = previous?.[target] ?? null
    } else if (payload?.[source] !== undefined && payload?.[source] !== null) {
      next[target] = payload[source]
    } else {
      next[target] = previous?.[target] ?? null
    }
  }
  return next
}
