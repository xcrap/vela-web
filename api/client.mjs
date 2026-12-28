// Named operations use the current origin. Callers explicitly supply headers and JSON.
function endpoint(method, pattern) {
  return async function({params = {}, query, headers, body, signal} = {}) {
    const path = pattern.replace(/\{(\w+)\}/g, (_, key) => {
      const value = params[key]
      if ((!Number.isSafeInteger(value) && typeof value !== 'string') ||
          !String(value) || /^[.]{1,2}$|[\\/\x00-\x1f\x7f]/.test(String(value))) {
        throw new TypeError('Invalid parameter ' + key)
      }
      return encodeURIComponent(value)
    })
    const options = {method, signal, headers: new Headers(headers), redirect: 'error', mode: 'same-origin'}
    if (body !== undefined) {
      options.headers.set('Content-Type','application/json')
      options.body = JSON.stringify(body)
    }
    const search = new URLSearchParams(query).toString()
    return fetch(search ? path + '?' + search : path, options)
  }
}
