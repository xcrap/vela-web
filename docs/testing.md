# Ordered HTTP tests

From the Vela checkout, create an app and run its [starter cases](../starter/tests.json).

```sh
./vela web new .build/field-book
./vela web test .build/field-book
```

The CLI compiles the app, migrates a temporary SQLite database and starts its native server on a private loopback port. The test process removes inherited `VELA_*` settings from the server environment and sets `VELA_ENV=testing`. The app's normal database and uploads stay separate. Each invocation starts a new cookie jar and an empty collection of saved values.

Put a nonempty array of cases in `tests.json` beside `main.vel`. Cases run in order and stop at the first failure. The error reports the one-based case number. Use synthetic data for every case.

## Requests and inline assertions

Each case requires a `method`, a local `path` beginning with a single slash and a numeric expected `status`. Here a validation preview succeeds, then the next request verifies the dataset still matches its initial snapshot.

```json
[
  {
    "method": "POST", "path": "/api/notes", "status": 204,
    "headers": {"Precognition": "true", "Precognition-Validate-Only": "title"},
    "body": {"title": "Preview only"},
    "expectHeaders": {"Precognition-Success": "true"},
    "text": ""
  },
  {
    "method": "GET", "path": "/api/notes", "status": 200,
    "json": [
      {"id": 2, "title": "Sketch the Pico skyline"},
      {"id": 1, "title": "Check the tide at Porto Pim"}
    ],
    "notContains": "Preview only"
  }
]
```

| Field | Behavior |
| --- | --- |
| `headers`, `body` | Send request headers and a JSON payload. |
| `csrf` | With `true`, fetch a fresh token from `/auth/csrf` and send it as `X-CSRF-Token` with the current cookies. |
| `expectHeaders` | Match response headers by case-insensitive name. A string expects an exact value. Boolean true requires presence and false requires absence. |
| `json` | Compare the complete JSON value. Object key order is irrelevant. Array order matters. |
| `jsonPath` | Match selected values, for example `{"errors.title.0":"title failed required"}`. |
| `jsonCount` | Check array lengths or object field counts, for example `{"$":2}`. |
| `jsonMissing` | Require an array of paths to be absent. A field with a null value is still present. |
| `text`, `base64` | Compare the complete response as UTF-8 text or as bytes decoded from a Base64 fixture. |
| `contains`, `notContains` | Require or forbid a literal substring. An array checks every entry. |
| `location` | Match the first response's Location header exactly. |
| `follow` | With `true`, follow up to five local redirects. Status, body and response headers then refer to the final response. |

JSON paths use periods between keys and zero-based array positions. Use `$` for the whole document. For example, `0.title` names the first note in the array above. Use the complete `json` assertion to check a key containing a literal period. JSON assertions require an `application/json` response.

Redirects stay on the original loopback connection address. Absolute URLs and network-path references are rejected. A 303 switches to GET except for HEAD. A 301 or 302 after POST also switches to GET. A 307 or 308 preserves the method and request body. Cookies set on each hop are available on the next request.

## Save values and test files

After registering the synthetic account in the starter, submit a real multipart upload. The server chooses a new key. The next case uses it to download and compare the original bytes.

```json
[
  {
    "method": "POST", "path": "/api/files", "status": 201, "csrf": true,
    "multipart": {
      "caption": "Tide sample",
      "file": {"filename": "sample.bin", "base64": "AP9WZWxveA0KgA=="}
    },
    "save": {"file": "key"}
  },
  {
    "method": "GET", "path": "/api/files/{{file}}", "status": 200,
    "expectHeaders": {"Content-Disposition": "attachment", "X-Request-ID": true},
    "base64": "AP9WZWxveA0KgA=="
  }
]
```

`save` maps each variable name to a JSON dot path. Names start with a letter or underscore and may also contain digits. Values must be integers or nonempty strings other than `.` and `..`. Captures become available only when all assertions pass. In a later `path`, each `{{name}}` is URL-encoded as one value. A missing variable fails the case before sending it.

Use either `body` or `multipart`. Multipart string values become text fields. A file object requires `filename` and exactly one of `text` or `base64`. Its optional `type` defaults to `application/octet-stream`. The filename is metadata. All fixture data is inline, so the runner never opens the supplied filename.

Run `python3 packages/vela-web/test_checks.py -v` for the runner's positive and negative checks.
