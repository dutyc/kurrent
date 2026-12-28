import { useEffect, useRef } from 'react'
import './Modal.css'
import { useI18n } from '../i18n'

// 全局弹窗：遮罩固定定位，任何容器（overflow 裁剪/滚动侧边栏）都无法裁剪；
// 与 ConfirmAction 弹窗同构（overlay + box + 边框阴影），用于表单类交互
export default function Modal({ title, onClose, children, footer, width, closable = true }) {
  const { t } = useI18n()
  const boxRef = useRef(null)
  const onCloseRef = useRef(onClose)
  const closableRef = useRef(closable)
  onCloseRef.current = onClose
  closableRef.current = closable

  useEffect(() => {
    const box = boxRef.current
    const previous = document.activeElement
    if (!box) return undefined
    const focusables = () => Array.from(
      box.querySelectorAll(
        'button:not(:disabled), a[href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])'
      )
    ).filter((el) => !el.hasAttribute('hidden') && el.getClientRects().length > 0)
    const initial =
      box.querySelector('input:not(:disabled):not([type="hidden"]), select:not(:disabled), textarea:not(:disabled)') ||
      focusables()[0]
    if (initial) initial.focus()
    else {
      box.setAttribute('tabindex', '-1')
      box.focus()
    }
    const onKey = (e) => {
      if (e.key === 'Escape') {
        if (!closableRef.current) return
        e.preventDefault()
        e.stopPropagation()
        onCloseRef.current?.()
        return
      }
      if (e.key !== 'Tab') return
      const items = focusables()
      if (items.length === 0) {
        e.preventDefault()
        box.focus()
        return
      }
      const first = items[0]
      const last = items[items.length - 1]
      const active = document.activeElement
      if (e.shiftKey) {
        if (active === first || !box.contains(active)) {
          e.preventDefault()
          last.focus()
        }
      } else if (active === last) {
        e.preventDefault()
        first.focus()
      }
    }
    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('keydown', onKey, true)
      if (previous && typeof previous.focus === 'function' && document.contains(previous)) {
        previous.focus()
      }
    }
  }, [])

  const close = () => {
    if (closable) onClose()
  }

  return (
    <div className="modal-overlay" onClick={close}>
      <div
        ref={boxRef}
        className="modal-box"
        role="dialog"
        aria-modal="true"
        aria-label={title}
        style={width ? { width } : undefined}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal-header">
          <span className="modal-title">{title}</span>
          <button
            type="button"
            className="modal-close"
            onClick={close}
            disabled={!closable}
            aria-label={t('common.close')}
          >
            ×
          </button>
        </div>
        <div className="modal-body">{children}</div>
        {footer && <div className="modal-footer">{footer}</div>}
      </div>
    </div>
  )
}
