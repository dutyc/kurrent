import { useI18n } from '../i18n'
import Button from './Button'
import './ErrorBanner.css'

export default function ErrorBanner({ message, onRetry }) {
  const { t } = useI18n()
  return (
    <div className="error-banner" role="alert">
      <span className="error-banner-msg">{message}</span>
      {onRetry && (
        <Button variant="ghost" className="btn-sm" onClick={onRetry}>
          {t('common.retry')}
        </Button>
      )}
    </div>
  )
}
