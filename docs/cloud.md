# Private S3-compatible file storage

The [cloud module](../starter/cloud.vel) supports private objects and multipart uploads with a path-style S3 API. Configure a pre-existing bucket, keep it private and grant the app only the permissions it needs. Each request is synchronous and signed with AWS Signature Version 4 using CommonCrypto on macOS and OpenSSL on Linux. Single-request object reads and writes are limited to 2 MiB. Multipart writes accept up to 8 MiB per part.

Set these variables in the server process environment. The adapter does not search local credential files or contact a metadata service.

| Variable | Value |
| --- | --- |
| `VELA_S3_ENDPOINT` | HTTPS origin with no trailing slash, for example `https://s3.us-east-1.amazonaws.com` |
| `VELA_S3_REGION` | Signing region, for example `us-east-1` |
| `VELA_S3_BUCKET` | Existing bucket name |
| `VELA_S3_ACCESS_KEY`, `VELA_S3_SECRET_KEY` | Explicit credentials supplied by your secret manager |
| `VELA_S3_SESSION_TOKEN` | Security token when using temporary credentials |

Use the correct regional endpoint. Redirects and HTTP proxies are disabled. The adapter verifies the HTTPS peer and hostname, permits 1.5 seconds to connect and allows 4 seconds for a single-object operation or 30 seconds for an individual multipart operation. Only `VELA_ENV=testing` permits plain HTTP, restricted to an explicit `http://127.0.0.1:PORT` endpoint.

## Application code

Choose the object key after checking authorization. A key may have up to 1,024 ASCII characters. Separate nonempty path segments with slashes. Use letters, digits, dot, underscore, hyphen or tilde. A segment cannot be `.` or `..`. Never use the original upload filename as the storage key. Saving to an existing key replaces its contents.

```vela
import cloud
import web

fn storeReport(ownerId: string, report: string) -> Result {
    return cloud.put("reports/" + ownerId + "/latest.txt", report)
}

fn readReport(ownerId: string) -> web.Response {
    return cloud.download("reports/" + ownerId + "/latest.txt")
}
```

| Call | Successful result |
| --- | --- |
| `put(key, text)`, `putBytes(key, bytes)` | Stored key |
| `save(key, field)` | Stored key for a multipart file in the current request |
| `get(key)` | UTF-8 text without NUL bytes |
| `fetch(key, mut buffer)` | Number of bytes copied, as text. A short buffer is left unchanged. |
| `exists(key)` | Text `true` for HTTP 200 or `false` for HTTP 404. Access denied is an error. |
| `delete(key)` | Key accepted for deletion |
| `download(key)` | A binary attachment response, 404 for a missing object or 502 for other storage failures |

Except for `download`, these operations return a Vela `Result`. Propagate errors using `?` or inspect `.ok`. The module has no public URL, ACL, bucket management or credential refresh API.

## Upload a large object in parts

Use the [multipart upload API](https://docs.aws.amazon.com/AmazonS3/latest/API/API_CreateMultipartUpload.html) when a complete object would exceed the single-write limit. A job or command can produce one bounded buffer at a time. This API works with S3 object parts. Browser form uploads through `cloud.save` still have the incoming HTTP size limit.

| Operation | Successful `Result.value` |
| --- | --- |
| `cloud.initiate(key)` | An opaque upload ID. Save the original ID with the authorized key and owner. |
| `cloud.putPart(key, upload, number, bytes)` | A JSON receipt containing the part number, byte count and quoted provider ETag. |
| `cloud.complete(key, upload, receipts)` | The object key after S3 confirms assembly. Supply an ordered JSON array of receipts. |
| `cloud.abortUpload(key, upload)` | The object key after S3 acknowledges cancellation. |

The following helper finishes a two-part upload. Pass a prior `cloud.initiate(key)?` result as `upload`. The first buffer must contain 5–8 MiB. The last can contain one byte through 8 MiB.

```vela
import cloud

fn finishArchive(key: string, upload: string, first: u8[], last: u8[]) -> Result {
    a = cloud.putPart(key, upload, 1, first)?
    b = cloud.putPart(key, upload, 2, last)?
    return cloud.complete(key, upload, "[" + a + "," + b + "]")
}
```

For longer transfers, persist each receipt after uploading the part. Keep the ID and receipts in trusted application storage. Authorize every retry, completion and cancellation against the stored owner. Resending a [part number](https://docs.aws.amazon.com/AmazonS3/latest/API/API_UploadPart.html) replaces that part. Retain the latest receipt for each number. This adapter accepts consecutive numbers from 1 through 10,000, a manifest up to 4 MiB and [at least 5 MiB for each nonfinal part](https://docs.aws.amazon.com/AmazonS3/latest/userguide/qfacts.html). The adapter accepts quoted ASCII ETags from the S3 response. Treat them as opaque.

[Completion](https://docs.aws.amazon.com/AmazonS3/latest/API/API_CompleteMultipartUpload.html) can return an error document even with HTTP 200. Vela checks the XML result type, bucket, key and ETag. Initiation and completion accept flat UTF-8 XML up to 128 KiB. DTDs, external entities, nested results and duplicate fields are rejected. The adapter verifies the response without following redirects.

S3 may take longer than the adapter deadline to finalize an upload. A timeout can leave the outcome unknown. Check the provider before retrying or canceling. For abandoned uploads, stop sending parts and [abort the upload](https://docs.aws.amazon.com/AmazonS3/latest/API/API_AbortMultipartUpload.html). Configure a bucket lifecycle rule to clean up incomplete uploads if the job is interrupted. The module does not automatically retry transfers or list previously uploaded parts.

`cloud.exists` and `cloud.delete` work with completed large objects. `cloud.get`, `cloud.fetch` and `cloud.download` retain the 2 MiB read limit. Serve larger downloads through an authorized application with streaming or range support.

## Tests

Run `python3 packages/vela-web/test_cloud.py -v` from the repository root. The test starts an isolated loopback endpoint with synthetic credentials and checks signed methods and query strings, part contents, completion XML, cancellation, provider failures, redirect refusal and size limits. It requires no cloud account.
