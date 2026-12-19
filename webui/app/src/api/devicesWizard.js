// 绑定向导预览快照：模式切换与输入变化后，旧预览、审批对象和已有分配同时失效。

export function emptyWizardPreview() {
  return {
    preview: null,
    manifestPairs: null,
    pendingAlloc: null,
    result: null,
    wizardError: null,
  }
}

export function switchedWizardMode(mode) {
  return { wizardMode: mode, ...emptyWizardPreview() }
}

export function createWizardRequestGuard() {
  let active = 0
  return {
    begin() {
      active += 1
      return active
    },
    isCurrent(token) {
      return token === active
    },
  }
}
