import { useEffect, useRef, useState } from 'react'
import { api, getStoredUser } from '../services/api'
import { recorder, observeVisible } from '../services/observations'

export function useRecorder(user, context, proof = null) {
  const [session, setSession] = useState(null)
  useEffect(() => {
    if (!user || !context) return
    let cancelled = false
    api.consent().then(consent => {
      if (!cancelled) setSession({
        context, user, record: recorder(consent, proof, api.observe, () => getStoredUser()?.id === user.id),
      })
    }).catch(() => {})
    return () => { cancelled = true }
  }, [context, proof, user])
  return session && session.user === user && session.context === context ? session.record : null
}

export function useObservation(record, id, detail = false) {
  const ref = useRef(null)
  useEffect(() => {
    if (!record || !id) return
    return observeVisible(ref.current, detail ? 8000 : 1000,
      () => record(detail ? 'detail_view' : 'impression', id))
  }, [record, id, detail])
  return ref
}
