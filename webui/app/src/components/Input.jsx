import { useId } from 'react'
import './Input.css'

export default function Input({ label, value, onChange, placeholder, type = 'text', required, disabled, readOnly, error, name, style, min, max, ariaLabel }) {
  const autoId = useId()
  const inputId = name || autoId
  return (
    <div className="field" style={style}>
      {label && (
        <label className="field-label" htmlFor={inputId}>
          {label}
          {required && <span className="field-required"> *</span>}
        </label>
      )}
      <input
        id={inputId}
        name={name}
        type={type}
        className={`field-input${error ? ' field-input-error' : ''}`}
        value={value}
        onChange={onChange}
        placeholder={placeholder}
        required={required}
        disabled={disabled}
        readOnly={readOnly}
        min={min}
        max={max}
        aria-label={ariaLabel}
        autoComplete="off"
      />
      {error && <span className="field-error">{error}</span>}
    </div>
  )
}
