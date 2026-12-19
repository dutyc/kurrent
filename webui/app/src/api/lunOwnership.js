// Agent LUN 归属读模型的前端显示索引：只消费服务端 bindings / master_uses，不做台账 join。

export function indexLunOwnership(ownership) {
  const bindingByIqn = {}
  for (const binding of ownership?.bindings || []) {
    const names = new Set([
      ...(Array.isArray(binding.aliases) ? binding.aliases : []),
      binding.iqn,
      binding.nqn,
    ].filter(Boolean))
    for (const name of names) bindingByIqn[name] = binding
  }
  const boundByMaster = {}
  const uses = ownership?.master_uses || {}
  if (Array.isArray(uses)) {
    for (const entry of uses) {
      if (entry?.name) boundByMaster[entry.name] = Array.isArray(entry.worker_ids) ? [...entry.worker_ids] : []
    }
  } else {
    for (const [name, workerIds] of Object.entries(uses)) {
      boundByMaster[name] = Array.isArray(workerIds) ? [...workerIds] : []
    }
  }
  return { bindingByIqn, boundByMaster }
}
