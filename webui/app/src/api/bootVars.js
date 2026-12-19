// 引导脚本展示 helper：只返回服务端 /boot-diagnostic 给出的 ipxe 字符串。

export function bootVarsScript(diagnostic) {
  if (!diagnostic || typeof diagnostic !== 'object') return ''
  return typeof diagnostic.ipxe === 'string' ? diagnostic.ipxe : ''
}

export function menuOptionsFromAssets(assets) {
  const options = assets?.menu?.options
  if (!Array.isArray(options)) return []
  return options
    .filter((o) => o && typeof o.value === 'string' && o.value !== '')
    .map((o) => ({ value: o.value, label: typeof o.label === 'string' && o.label ? o.label : o.value }))
}
