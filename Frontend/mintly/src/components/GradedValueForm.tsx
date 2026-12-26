import { useState } from 'react'
import StatusMessage from './StatusMessage'

// Lets an owner say what a slab is worth, since nothing prices graded cards
// automatically yet. The parent owns the request and its errors.
interface GradedValueFormProps {
  initial: number | null
  busy: boolean
  error: string
  onSave: (value: number) => void
  // Present only when there is a saved value to remove
  onClear?: () => void
  onCancel: () => void
}

export default function GradedValueForm({ initial, busy, error, onSave, onClear, onCancel }: GradedValueFormProps) {
  const [text, setText] = useState(initial != null ? String(initial) : '')
  const [invalid, setInvalid] = useState(false)

  function submit() {
    const value = Number(text)
    const ok = text.trim() !== '' && Number.isFinite(value) && value > 0
    setInvalid(!ok)
    if (ok) onSave(value)
  }

  return (
    <form className="add-form" onSubmit={e => { e.preventDefault(); submit() }} noValidate>
      <label className="edit-field">
        <span className="stat-label">Current value per copy ($)</span>
        <input
          type="number"
          className="mini-input"
          min="0.01"
          step="0.01"
          value={text}
          onChange={e => setText(e.target.value)}
          aria-invalid={invalid || undefined}
          autoFocus
        />
      </label>
      <div className="add-form-buttons">
        <button type="submit" className="btn-primary btn-sm" disabled={busy}>{busy ? 'Saving...' : 'Save'}</button>
        <button type="button" className="btn-outline btn-sm" disabled={busy} onClick={onCancel}>Cancel</button>
        {onClear && (
          <button type="button" className="btn-outline btn-sm" disabled={busy} onClick={onClear}>Remove value</button>
        )}
      </div>
      {(invalid || error) && (
        <StatusMessage ok={false}>{invalid ? 'Enter a value above $0.' : error}</StatusMessage>
      )}
    </form>
  )
}
