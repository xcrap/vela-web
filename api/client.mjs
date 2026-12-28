// Named operations use the current origin. Callers explicitly supply headers and JSON.
function endpoint(method, pattern) {
  return async function({params = {}, query, headers, body, signal} = {}) {
    const path = pattern.replace(/\{(\*?)(\w+)\}/g, (_, wildcard, key) => {
      const value = Object.hasOwn(params, key) ? params[key] : undefined
      if (!Number.isSafeInteger(value) && typeof value !== 'string') {
        throw new TypeError('Invalid parameter ' + key)
      }
      const parts = wildcard ? String(value).split('/') : [String(value)]
      return parts.map(part => {
        if (!part || /^[.]{1,2}$|[\\/\x00-\x1f\x7f]/.test(part)) throw new TypeError('Invalid parameter ' + key)
        return encodeURIComponent(part).replace(/[!'()*]/g, c => '%' + c.charCodeAt(0).toString(16).toUpperCase())
      }).join('/')
    })
    const options = {method, signal, headers: new Headers(headers), redirect: 'error', mode: 'same-origin'}
    if (body !== undefined) {
      options.headers.set('Content-Type','application/json')
      options.body = JSON.stringify(body)
    }
    const search = new URLSearchParams(query).toString()
    const target = search ? path + '?' + search : path
    if (target.length > 2048) throw new RangeError('URL exceeds the request target limit')
    return fetch(target, options)
  }
}
