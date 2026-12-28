# Cross-origin API requests

The full native listener rejects a foreign `Origin` by default. To let a separate HTTPS frontend read a specific API or submit authenticated JSON, create `config/cors.json` in the application. This example lets one site read notes and another submit them.

```json
{
  "GET /api/notes": {
    "origins": ["https://reader.example.test"],
    "headers": ["x-client"]
  },
  "POST /api/notes": {
    "origins": ["https://editor.example.test:8443"],
    "headers": ["authorization", "content-type"]
  }
}
```

Each key must also appear in `operations` in [config/openapi.json](../starter/config/openapi.json). Use an uppercase method and one literal path under `/api/`. The request query does not participate in matching. GET, HEAD, POST, PUT, PATCH and DELETE are distinct. There is no wildcard, path parameter, prefix or subdomain matching. A route declaration alone grants no access.

A HEAD request uses the GET handler and returns only the response headers. To document HEAD for an existing GET route, add `"HEAD /api/notes": {"operationId": "notesHead"}` under `operations` in `config/openapi.json`. This also generates a separate `call_notesHead` client function. To allow a monitoring site to send HEAD, add `"HEAD /api/notes": {"origins": ["https://monitor.example.test"], "headers": []}` to `config/cors.json`. GET and HEAD grants remain independent, including during preflight.

Origins must match exactly, with a lowercase HTTPS hostname, an optional port and no path or trailing slash. Invalid entries, duplicate JSON keys, missing declarations or an absent file disable the entire policy. The limit is 128 operations, each with 1–32 origins and up to 32 request header names. The policy is limited to 64 KiB and the OpenAPI configuration to 1 MiB. The listener reads both once on first API use. Restart the listener after edits. For deployments, build a fresh release to include both files in the integrity manifest.

## Browser requests

Use [Fetch with credentials omitted](https://developer.mozilla.org/en-US/docs/Web/API/Request/credentials). Supply any approved bearer explicitly in the request. This example runs on the editor site above.

```js
async function createNote(token, title) {
    const response = await fetch("https://notes.example.test/api/notes", {
        method: "POST",
        credentials: "omit",
        headers: {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json"
        },
        body: JSON.stringify({ title })
    })
    if (!response.ok) throw new Error("Save failed " + response.status)
    return response.json()
}
```

List application headers in lowercase. Supported names include `content-type`, `authorization`, `traceparent`, `if-match`, `if-none-match` and ordinary `x-` custom fields such as `x-client`. Forwarding, request identity, method override and CSRF fields are reserved. Browser and proxy metadata such as `Accept` and `Host` need no entry. The listener checks the actual request again after preflight.

- Cross-origin cookies, proxy authorization, Basic authentication and protocol upgrades are denied. The listener strips `Set-Cookie` from allowed cross-origin responses and never grants `Access-Control-Allow-Credentials`.
- Cross-origin writes require a bearer header. A bearer requires an explicit `authorization` entry and the production listener behind its trusted HTTPS proxy. Loopback development allows only unauthenticated reads. Bodies must use JSON.
- Keep authentication, authorization and input checks in the route. An allowed origin grants browser access to the response. A caller outside a browser can omit Origin entirely. The existing session and CSRF checks still apply to same-origin requests.
- A permitted [CORS preflight](https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/CORS) receives 204 without invoking a handler. The response names only the requested method and approved requested headers. The listener merges `Origin` into `Vary` and includes the requested method and header list for OPTIONS.
- Rejected origins, methods and headers receive 403 without an allow-origin header. Once a request passes the policy, application errors and streamed responses include the approved origin. The native listener owns the access-control response headers. Configure the reverse proxy to preserve them.

When a proxy sends a rejected request in separate writes, the listener discards up to 16 KiB of a declared body before replying. This takes at most 250 ms within the original request deadline. The listener skips this step for an ambiguous length, transfer encoding or an `Expect` header. Rejected data never reaches a handler.

Run `python3 -B -W error packages/vela-web/test_cors.py -v` from the repository root. Tests use loopback and a private Unix socket, a temporary compiled release and synthetic credentials.
