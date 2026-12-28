import { useEffect, useState } from 'react'
import { api } from '../../services/api'

export function TrackingControls() {
  const [value, setValue] = useState(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  useEffect(() => {
    let active = true
    api.consent().then(data => { if (active) setValue(data) })
      .catch(() => setMessage('Tracking settings unavailable.'))
    return () => { active = false }
  }, [])

  async function change(erase) {
    if (erase && !window.confirm('Delete all passive observations? This keeps your tracking setting.')) return
    setBusy(true)
    try {
      setValue(await (erase ? api.eraseHistory() : api.setConsent(!value.enabled, value.version)))
      setMessage(erase ? 'Passive history deleted.' : 'Tracking setting saved.')
    } catch { setMessage('Could not update tracking. Reload to check your settings.') }
    finally { setBusy(false) }
  }
  return <section className="section-block">
    <h2>Optional activity tracking</h2>
    <p>Allow detail views, visible recommendations and recommendation clicks to be saved for future personalization. History covers 90 days. Older records are removed during maintenance. Turning this off stops collection. Delete history separately. Ratings and feedback are unaffected.</p>
    {value && <div className="detail-actions">
      <button className="secondary" disabled={busy} onClick={() => change(false)}>{value.enabled ? 'Disable tracking' : 'Enable tracking'}</button>
      <button className="secondary" disabled={busy} onClick={() => change(true)}>Delete passive history</button>
    </div>}
    <p role="status">{message}</p>
  </section>
}

export function DiscoveryFeedback({ id }) {
  const [value, setValue] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    api.feedback(id).then(data => { if (active) setValue(data) })
      .catch(() => setError('Feedback unavailable.'))
    return () => { active = false }
  }, [id])
  async function save(state) {
    setBusy(true)
    try {
      setValue(await api.setFeedback(id, state, value.version))
      setError('')
    } catch { setError('Could not save. Reload to check your feedback.') }
    finally { setBusy(false) }
  }
  return <section>
    <p>Discovery feedback is saved for future use. Current recommendations are unchanged.</p>
    {value && <div className="detail-actions">
      {value.state === 'none' && <button disabled={busy} className="secondary" onClick={() => save('dismiss')}>Dismiss for 30 days</button>}
      {value.state !== 'not_interested' && <button disabled={busy} className="secondary" onClick={() => save('not_interested')}>Not interested</button>}
      {value.state !== 'none' && <button disabled={busy} className="secondary" onClick={() => save('none')}>
        Undo {value.state === 'dismiss' ? 'dismissal' : 'not interested'}
      </button>}
    </div>}
    <p role="status">{error}</p>
  </section>
}
