import { test } from 'node:test'
import assert from 'node:assert/strict'
import { recorder, observeVisible } from '../src/services/observations.js'

const consent = { enabled: true, epoch: crypto.randomUUID(), version: crypto.randomUUID() }

test('opt-in, deduplication, batching and stable retry payloads', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const calls = []
  const send = async body => {
    calls.push(body)
    if (calls.length === 1) throw new TypeError('transport')
  }
  assert.equal(recorder({ enabled: false }, null, send, () => true), null)
  let active = true
  const track = recorder(consent, 'proof', send, () => active)
  track('impression', 1)
  track('impression', 1)
  track('recommendation_click', 1)
  for (let id = 2; id <= 30; id++) track('impression', id)
  assert.equal(calls.length, 0)
  t.mock.timers.tick(151)
  await Promise.resolve()
  assert.equal(calls.length, 2)
  assert.equal(calls[0], calls[1])
  const { events } = JSON.parse(calls[0])
  assert.equal(events.length, 20)
  assert.equal(new Set(events.map(e => e.event_id)).size, 20)
  assert.equal(events[1].kind, 'recommendation_click')
  const detail = recorder(consent, null, send, () => active)
  detail('detail_view', 1)
  active = false
  t.mock.timers.tick(151)
  assert.equal(calls.length, 2)
})

test('visibility must persist in foreground and cleanup cancels dwell', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let intersect, change, count = 0
  globalThis.IntersectionObserver = class {
    constructor(fn) { intersect = ratio => fn([{ isIntersecting: true, intersectionRatio: ratio }]) }
    observe() {}
    disconnect() {}
  }
  globalThis.document = {
    visibilityState: 'visible',
    addEventListener(_, fn) { change = fn },
    removeEventListener() { change = null },
  }
  const stop = observeVisible({}, 1000, () => { count++ })
  intersect(.4)
  t.mock.timers.tick(1500)
  intersect(.6)
  t.mock.timers.tick(800)
  document.visibilityState = 'hidden'
  change()
  t.mock.timers.tick(1500)
  assert.equal(count, 0)
  document.visibilityState = 'visible'
  change()
  t.mock.timers.tick(1000)
  assert.equal(count, 1)
  intersect(.9)
  stop()
  t.mock.timers.tick(2000)
  assert.equal(count, 1)
  assert.equal(change, null)
})
