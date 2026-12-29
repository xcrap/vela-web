// Keeps Inertia props opted in with inertia.live() current. Works with the
// router exported by @inertiajs/react, @inertiajs/vue3 or @inertiajs/svelte.
//
//   import { router } from "@inertiajs/vue3"
//   import { startLiveProps } from "./live-props.mjs"
//   const live = startLiveProps({ router })
//   // live.dispose() closes every socket and stops listening.

const EVENT = "inertia.live"
const MAX_MESSAGE = 256 * 1024
const MAX_NAMES = 32

const clamp = (ms, top = 60000) => Math.min(top, Math.max(0, Number.isFinite(+ms) ? +ms : 0))

function readPage(doc) {
  const node = doc?.querySelector?.("script[data-page]")
  try {
    if (node) return JSON.parse(node.textContent)
    const root = doc?.getElementById?.("app")
    return root?.dataset?.page ? JSON.parse(root.dataset.page) : null
  } catch {
    return null
  }
}

export function startLiveProps(options = {}) {
  const { router } = options
  if (!router || typeof router.reload !== "function") throw new TypeError("startLiveProps needs the Inertia router")
  const Socket = options.WebSocket ?? globalThis.WebSocket
  const where = options.location ?? globalThis.location
  if (!Socket || !where) return { dispose() {}, sync() {} }
  const timers = options.timers ?? globalThis
  const now = options.now ?? (() => Date.now())
  const fallback = clamp(options.throttle ?? 250)
  const maxRetry = clamp(options.maxRetry ?? 30000, 300000)
  const channels = new Map()
  const reloads = new Set()
  const updates = new Map()
  let live = {}
  let timer = null
  let last = -Infinity
  let busy = false
  let disposed = false

  const ours = (name, url) => typeof name === "string" && Object.hasOwn(live, name) && (!url || live[name].url === url)
  const address = path => (where.protocol === "https:" ? "wss://" : "ws://") + where.host + path

  function windowMs() {
    let ms = 0
    for (const name of [...reloads, ...updates.keys()]) if (ours(name)) ms = Math.max(ms, live[name].throttle)
    return ms
  }

  function schedule() {
    if (disposed || timer !== null || busy || (!reloads.size && !updates.size)) return
    timer = timers.setTimeout(flush, Math.max(0, last + windowMs() - now()))
  }

  function apply(values) {
    if (typeof router.push === "function" && typeof router.replace === "function") {
      router.replace({ props: props => ({ ...props, ...values }), preserveScroll: true, preserveState: true })
    } else if (typeof router.replaceProp === "function") {
      for (const name in values) router.replaceProp(name, values[name])
    } else {
      // Older clients cannot change props locally, so they fetch the server value.
      for (const name in values) reloads.add(name)
    }
  }

  function flush() {
    timer = null
    if (disposed) return
    const values = {}
    let changed = false
    for (const [name, value] of updates) {
      if (ours(name) && !reloads.has(name)) { values[name] = value; changed = true }
    }
    updates.clear()
    last = now()
    if (changed) apply(values)
    const only = [...reloads].filter(name => ours(name))
    reloads.clear()
    if (!only.length) return
    busy = true
    try {
      router.reload({
        only, async: true, preserveScroll: true, preserveState: true,
        onFinish() { busy = false; schedule() },
      })
    } catch (error) {
      busy = false
      throw error
    }
  }

  function receive(url, data) {
    if (disposed || typeof data !== "string" || data.length > MAX_MESSAGE) return
    let message
    try { message = JSON.parse(data) } catch { return }
    if (!message || message.event !== EVENT) return
    if (Array.isArray(message.reload)) {
      for (const name of message.reload.slice(0, MAX_NAMES)) if (ours(name, url)) reloads.add(name)
    }
    if (ours(message.prop, url) && Object.hasOwn(message, "value")) updates.set(message.prop, message.value)
    schedule()
  }

  function connect(channel) {
    const socket = new Socket(address(channel.url))
    channel.socket = socket
    socket.onopen = () => {
      // A reconnect may have missed messages, so refresh everything on this path.
      if (channel.opened) {
        for (const name in live) if (live[name].url === channel.url) reloads.add(name)
        schedule()
      }
      channel.opened = true
      channel.retry = 0
    }
    socket.onmessage = event => receive(channel.url, event.data)
    socket.onclose = () => {
      if (disposed || channels.get(channel.url) !== channel) return
      channel.socket = null
      const delay = Math.min(maxRetry, 500 * 2 ** Math.min(channel.retry++, 10))
      channel.timer = timers.setTimeout(() => { channel.timer = null; connect(channel) }, delay)
    }
  }

  function close(channel) {
    channels.delete(channel.url)
    if (channel.timer !== null) timers.clearTimeout(channel.timer)
    if (channel.socket) {
      channel.socket.onclose = channel.socket.onmessage = channel.socket.onopen = null
      channel.socket.close(1000)
    }
  }

  function sync(page) {
    if (disposed) return
    const specs = page && typeof page.liveProps === "object" && page.liveProps ? page.liveProps : {}
    const next = {}
    for (const [name, spec] of Object.entries(specs)) {
      const url = spec?.url
      if (typeof url !== "string" || !url.startsWith("/") || url.startsWith("//")) continue
      next[name] = { url, throttle: clamp(spec.throttle ?? fallback) }
    }
    live = next
    const urls = new Set(Object.values(next).map(spec => spec.url))
    for (const channel of [...channels.values()]) if (!urls.has(channel.url)) close(channel)
    for (const url of urls) {
      if (channels.has(url)) continue
      const channel = { url, socket: null, timer: null, retry: 0, opened: false }
      channels.set(url, channel)
      connect(channel)
    }
  }

  const stop = router.on?.("navigate", event => sync(event?.detail?.page))
  sync(options.page ?? readPage(globalThis.document))

  return {
    sync,
    dispose() {
      if (disposed) return
      disposed = true
      if (typeof stop === "function") stop()
      if (timer !== null) timers.clearTimeout(timer)
      for (const channel of [...channels.values()]) close(channel)
      reloads.clear()
      updates.clear()
    },
  }
}
