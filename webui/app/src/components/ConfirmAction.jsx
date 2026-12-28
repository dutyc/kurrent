import { useEffect, useState } from 'react'
import { useI18n } from '../i18n'
import Button from './Button'
import './ConfirmAction.css'

export default function ConfirmAction({
  trigger,
  message,
  onConfirm,
  extraFields,
  details,
  confirmLabel,
  confirmVariant = 'danger',
  requireExtra,
  requirePhrase,
  phraseLabel,
}) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const [extra, setExtra] = useState({})
  const [phrase, setPhrase] = useState('')
  const gated =
    (requireExtra || []).some((name) => !extra[name]) ||
    (!!requirePhrase && phrase.trim() !== requirePhrase)

  useEffect(() => {
    if (!open) return
    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        e.stopPropagation()
        setOpen(false)
        setExtra({})
        setPhrase('')
      }
    }
    document.addEventListener('keydown', onKey, true)
    return () => document.removeEventListener('keydown', onKey, true)
  }, [open])

  // 按钮 disabled 时不弹窗（trigger 内 Button 可能带 disabled）
  const handleOpen = (e) => {
    const btn = e.target.closest('button')
    if (btn && btn.disabled) return
    setOpen(true)
  }

  const handleClose = () => {
    setOpen(false)
    setExtra({})
    setPhrase('')
  }

  const handleConfirm = () => {
    onConfirm(extra)
    setOpen(false)
    setExtra({})
    setPhrase('')
  }

  return (
    <div className="confirm-wrap">
      <span onClick={handleOpen} className="confirm-trigger">
        {trigger}
      </span>
      {open && (
        <div className="confirm-overlay" onClick={handleClose}>
          <div
            className="confirm-box"
            role="dialog"
            aria-modal="true"
            aria-label={message}
            onClick={(e) => e.stopPropagation()}
          >
            <p className="confirm-msg">{message}</p>
            {details && <div className="confirm-details">{details}</div>}
            {extraFields && (
              <div className="confirm-extra">
                {extraFields.map((f) => (
                  <label key={f.name} className="confirm-check">
                    <input
                      type="checkbox"
                      checked={!!extra[f.name]}
                      onChange={(e) =>
                        setExtra((prev) => ({ ...prev, [f.name]: e.target.checked }))
                      }
                    />
                    <span>{f.label}</span>
                  </label>
                ))}
              </div>
            )}
            {requirePhrase && (
              <div className="confirm-phrase">
                <label className="confirm-phrase-label" htmlFor="confirm-phrase-input">
                  {phraseLabel || requirePhrase}
                </label>
                <input
                  id="confirm-phrase-input"
                  className="confirm-phrase-input"
                  type="text"
                  value={phrase}
                  onChange={(e) => setPhrase(e.target.value)}
                  placeholder={requirePhrase}
                  autoComplete="off"
                  autoFocus
                />
              </div>
            )}
            <div className="confirm-actions">
              <Button variant={confirmVariant} onClick={handleConfirm} disabled={gated}>
                {confirmLabel || t('workerDetail.confirm')}
              </Button>
              <Button variant="ghost" onClick={handleClose}>
                {t('workers.cancel')}
              </Button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
