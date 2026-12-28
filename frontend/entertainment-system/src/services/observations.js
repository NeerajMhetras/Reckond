// One instance per recommendation delivery or details navigation. Never persist a queue.
export function recorder(consent, proof, send, active) {
  if (!consent?.enabled || !globalThis.crypto?.randomUUID) return null
  const recorded = new Set()
  let pending = []
  let timer
  async function flush() {
    timer = null
    const events = pending
    pending = []
    const body = JSON.stringify({ consent_version: consent.version, epoch: consent.epoch, proof, events })
    try {
      if (active()) await send(body)
    } catch (error) {
      // Only retry a transport failure, with the original IDs and immutable payload.
      if (error instanceof TypeError && active()) {
        try { await send(body) } catch { /* best effort */ }
      }
    }
  }
  return (kind, id) => {
    const key = kind + ':' + id
    if (!active() || recorded.has(key) || recorded.size >= 20) return
    recorded.add(key)
    pending.push({ kind, entertainment_id: id, event_id: crypto.randomUUID() })
    if (!timer) timer = setTimeout(flush, 150)
  }
}

export function observeVisible(element, delay, report) {
  if (!element || !globalThis.IntersectionObserver) return
  let visible = false
  let timeout
  function update() {
    clearTimeout(timeout)
    if (visible && document.visibilityState === 'visible') {
      timeout = setTimeout(() => {
        if (visible && document.visibilityState === 'visible') report()
      }, delay)
    }
  }
  const observer = new IntersectionObserver(entries => {
    const latest = entries.at(-1)
    visible = latest.isIntersecting && latest.intersectionRatio >= 0.5
    update()
  }, { threshold: [0, 0.5] })
  observer.observe(element)
  document.addEventListener('visibilitychange', update)
  return () => {
    clearTimeout(timeout)
    document.removeEventListener('visibilitychange', update)
    observer.disconnect()
  }
}
