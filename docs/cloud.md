# Local and S3-compatible storage

See [large S3 transfers](storage-streams.md) for private-file exports and version-checked chunk callbacks.

The [cloud module](../starter/cloud.vel) supports private objects and multipart uploads with a path-style S3 API. Configure a pre-existing bucket, keep it private and grant the app only the permissions it needs. Each request is synchronous and signed with AWS Signature Version 4 using CommonCrypto on macOS and OpenSSL on Linux. In-memory object reads and writes are limited to 2 MiB. A [streaming download](#download-large-objects-to-private-storage) can exceed this limit. Multipart writes accept up to 8 MiB per part.

Set these variables in the server process environment. The adapter does not search local credential files or contact a metadata service.

| Variable | Value |
| --- | --- |
| `VELA_S3_ENDPOINT` | HTTPS origin with no trailing slash, for example `https://s3.us-east-1.amazonaws.com` |
| `VELA_S3_REGION` | Signing region, for example `us-east-1` |
| `VELA_S3_BUCKET` | Existing bucket name |
| `VELA_S3_ACCESS_KEY`, `VELA_S3_SECRET_KEY` | Explicit credentials supplied by your secret manager |
| `VELA_S3_SESSION_TOKEN` | Security token when using temporary credentials |
| `VELA_S3_CA` | Optional absolute path to a PEM CA bundle for a private HTTPS endpoint |

Use the correct regional endpoint. Redirects and HTTP proxies are disabled. The adapter verifies the HTTPS peer and hostname, permits 1.5 seconds to connect and allows 4 seconds for an in-memory operation or 30 seconds for a streaming download or individual multipart operation. Only `VELA_ENV=testing` permits plain HTTP, restricted to an explicit `http://127.0.0.1:PORT` endpoint.

## Server-side encryption

Set `VELA_S3_SSE` to `AES256` for S3-managed encryption, `aws:kms` for KMS or `aws:kms:dsse` for dual-layer KMS on a compatible general-purpose bucket. With no encryption options set, the bucket policy and defaults apply.

| Optional setting | Use |
| --- | --- |
| `VELA_S3_KMS_KEY_ID` | Key ID, ARN or alias for either KMS mode. Choose a key in the bucket’s region. |
| `VELA_S3_BUCKET_KEY_ENABLED` | `true` or `false` for `aws:kms` only. Leave unset to follow the bucket configuration. |

The client signs the destination headers on [PutObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html), [CopyObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_CopyObject.html) and [CreateMultipartUpload](https://docs.aws.amazon.com/AmazonS3/latest/API/API_CreateMultipartUpload.html). Parts inherit the settings chosen when the upload started. Reads and deletes omit the headers. An invalid combination fails locally before any transfer.

[Temporary upload URLs](#metadata-and-temporary-urls) include the required encryption headers in the returned `headers` object. The uploader can see the configured KMS identifier. Send every returned header exactly as supplied and allow those headers in the bucket’s CORS policy. [Transfer tests](../test_cloud.py) and [URL tests](../test_cloud_urls.py) check these requests with local fixtures. Validate permissions and key availability on the target service before deployment.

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

## Ranges, streaming, copies and listings

| Call | Successful result |
| --- | --- |
| `fetchRange(key, offset, mut buffer)` | Number of bytes copied from `offset`, as text. The buffer holds 1 byte to 8 MiB. Fewer bytes means the object ended. |
| `stream(key)`, `streamRange(key, offset, length)` | A 200 streamed binary attachment, 404 for a missing object, 422 for a range past the end or 502 for other failures |
| `copyFile(from, to)` | The destination key after S3 confirms the copy |
| `moveFile(from, to)` | The destination key after the copy and the source deletion |
| `list(prefix, token, limit)`, `listAll(prefix, token, limit)` | One page of JSON with `files`, `directories` and `next` |

`fetchRange` sends a signed [`Range`](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html) header. A 206 response must start at the requested byte and its `Content-Range` must agree with the body size. A short response is accepted only if the total confirms that the last byte reached the end of the object. If the total is unknown, the provider must supply the entire requested interval.

The adapter accepts a whole-object 200 response at offset zero when the object fits the buffer. An offset at or past the end fails with `Range not satisfiable`, including for an empty object. An error document can be larger than the requested range. The adapter discards up to 64 KiB of error data without copying it into the buffer. A failed transfer after a successful status can leave partial bytes, so use the buffer only after success.

`stream` relays a signed GET to the response in pieces of at most 64 KiB without buffering the object. It sends nothing until S3 returns a framed 200 or 206 body, so a missing object still produces a 404. A HEAD request makes one S3 HEAD instead. For `streamRange` the adapter checks the offset against the reported object size, returning 422 if the requested start is at or past the end. After the first piece is sent, a truncated or failed transfer closes the response without the final chunk. The ordinary [worker deadline](deployment.md#worker-lifecycle) and the 30-second transfer limit apply. `streamRange` sends `length` bytes from `offset`, or fewer at the end of the object, with HTTP status 200.

`copyFile` uses [CopyObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_CopyObject.html) inside the configured bucket, so the bytes never pass through the app. S3 limits a single copy to 5 GB. The adapter checks the `CopyObjectResult` document because S3 can report a failed copy after HTTP 200. Like `put`, a copy replaces an existing destination. `moveFile` is a copy followed by a delete and is not atomic. If the delete fails, it returns `Copied without deleting the source` and both objects remain.

Listings use [ListObjectsV2](https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html). `list` stops at the next `/` and reports those names under `directories`. `listAll` returns every key under the prefix across one or more pages. Pass an empty prefix to list the bucket root, or supply a valid key optionally ending with `/`. Request 1 to 1,000 names per page. A page may be empty. Files and directories count together toward the requested limit and must match `KeyCount` if supplied. Responses are limited to 2 MiB.

Each entry in `files` has `key` and `size`, plus `etag` and `last_modified` in Unix seconds when the provider sends them. Pass `""` as the first token and then each page's opaque `next` value until it is `""`.

```vela
import cloud
import json

fn printReports(owner: string) -> Result {
    token = ""
    more = true
    while more {
        page = cloud.listAll("reports/" + owner + "/", token, 1000)?
        print(page)
        token = json.getString(page, "next")?
        more = token != ""
    }
    return success("")
}
```

Each page must name the configured bucket and echo the requested prefix. An echoed delimiter or token must match the request. Its keys must start with the prefix and appear in strictly ascending UTF-8 byte order. A truncated page needs a new continuation token. A page that breaks these rules fails with `Inconsistent object listing`, and a page that is not a flat `ListBucketResult` fails with `Invalid object listing`. The adapter checks each page on its own. Another writer can add or remove keys between pages. Listings may return keys written by other tools that the other calls reject.

## Metadata and temporary URLs

`cloud.metadata(key)` makes one signed [HEAD request](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html). The returned JSON contains the object `size` in bytes. When the provider includes them, it also contains `content_type` without parameters, `last_modified` as Unix seconds and the opaque `etag`. The convenience calls `cloud.size(key)`, `cloud.mimeType(key)` and `cloud.lastModified(key)` each make their own request and return the selected value as text. A missing attribute causes that call to fail.

Use a [presigned URL](https://docs.aws.amazon.com/AmazonS3/latest/developerguide/sigv4-query-string-auth.html) to let a browser transfer bytes directly to or from the configured bucket. The signer runs locally, without checking whether the object exists. Choose the key and permission after authenticating the caller.

```vela
import cloud

fn invoice(owner: string) -> Result {
    key = "invoices/" + owner + "/latest.pdf"
    return cloud.temporaryDownloadUrl(key, "Invoice.pdf", "application/pdf", 300)
}

fn uploadPhoto(key: string) -> Result {
    return cloud.temporaryUploadUrlWithType(key, "image/jpeg", 300)
}
```

| Call | Successful result |
| --- | --- |
| `temporaryUrl(key, seconds)` | Signed GET URL |
| `temporaryDownloadUrl(key, filename, media, seconds)` | Signed GET URL with an attachment name and response type |
| `temporaryUploadUrl(key, seconds)` | JSON containing a signed PUT `url` and required `headers`, empty by default |
| `temporaryUploadUrlWithType(key, media, seconds)` | JSON containing a signed PUT `url` and required `headers` including `Content-Type` |

For uploads, send the file bytes as the PUT body with the returned headers. Configure bucket CORS for the browser origin. A media type constrains the signed header only. Validate the received object before trusting its contents. Use a fresh private key for each authorized upload to avoid overwriting an existing file.

Lifetimes range from one second to seven days. Temporary credentials may expire sooner. Treat the URL as a bearer credential. Anyone who obtains it can repeat the operation until expiration, so avoid logging it. Choose simple ASCII attachment names up to 200 characters. Media types use `type/subtype` without parameters.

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

`cloud.exists` and `cloud.delete` work with completed large objects. `cloud.get`, `cloud.fetch` and `cloud.download` retain the 2 MiB read limit. For larger files, use `cloud.fetchRange` or `cloud.stream`, or stage the object privately before serving it.

## Download large objects to private storage

Use `cloud.downloadTo(database, owner, key, maxBytes)` in a job to fetch a [signed object](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html) without buffering it in memory. Pass the database path provided to the job and a trusted owner ID. Choose a positive limit that fits the private disk quota. The transfer requires HTTP 200 and a matching Content-Length. A redirect, partial response, size violation or interrupted transfer does not publish an incomplete file.

```vela
import cloud
import web

fn fetchArchive(database: string, owner: string) -> Result {
    return cloud.downloadTo(database, owner, "archive/" + owner + "/export.zip", 104857600)
}

fn downloadArchive(owner: string, file: string) -> web.Response {
    return cloud.streamFile(owner, file)
}
```

The first call returns a generated private file ID. Save that value with the owner's record. In a separate authenticated route, verify ownership before sending the attachment. The second call streams the file in chunks of at most 64 KiB with acknowledgement from the HTTP supervisor. It returns 404 for a missing file. The ordinary [worker deadline](deployment.md#worker-lifecycle) still applies. Use `storage.storedFiles(owner)` to list imports and `storage.delete(owner, file)` after use.

Files live under `uploads/{owner}` beside the application database. The adapter stages privately in `.incoming`, flushes completed bytes and creates the final name with an exclusive hard link. The local filesystem must support hard links and advisory locks. If a worker dies during transfer, the next import for that owner removes abandoned partials and leaves active downloads alone. A restart downloads the object from the beginning. A crash after publication can leave a complete file without an application record. Reconcile such files against your owner records.

## Named local disks

The [disk module](../starter/disk.vel) stores files in private local directories, similar to Laravel's `local` disk. Configure each disk with `VELA_DISK_<NAME>`. The name has 1–32 lowercase letters, digits or underscores and starts with a letter, so `media_2` reads `VELA_DISK_MEDIA_2`. The value must be an existing canonical absolute directory, with no symlink, `..` or trailing slash, owned by the server user with mode `0700`. Any other value fails every call with `Invalid disk root`. The module never creates or relaxes the root.

```vela
import disk

fn keepAvatar(owner: string, png: string) -> Result {
    return disk.put("media", "avatars/" + owner + ".png", png)
}
```

Paths are relative and have up to 1,024 bytes and 32 segments. Each segment has letters, digits, `.`, `_`, `-` or `~` and cannot start with a dot. Every call reopens the root and walks one directory at a time without following symlinks. A symlink anywhere in the path fails with `Symbolic links are not followed`. File contents are canonical padded Base64 without whitespace, up to 8 MiB decoded.

| Call | Successful result |
| --- | --- |
| `put(disk, path, base64)` | The path. Creates missing parents and fails with `Already exists` instead of replacing a file. |
| `replace(disk, path, base64)` | The path, after atomically writing or replacing a file |
| `get(disk, path)` | The file contents as Base64 |
| `copyFile(disk, from, to)`, `moveFile(disk, from, to)` | The destination. Both refuse an existing destination. A move renames one regular file. |
| `delete(disk, path)` | The path of the removed regular file |
| `exists(disk, path)` | Text `true` for a file or directory, `false` if missing |
| `metadata(disk, path)` | JSON with `type` (`file` or `directory`), `size` in bytes and `modified` Unix seconds |
| `makeDirectory(disk, path)` | The path. Creates parents with mode `0700` and succeeds if the directory exists. |
| `list(disk, path)` | Sorted names, one per line, with `/` after directories. Pass `""` for the root. At most 10,000 entries. |
| `removeDirectory(disk, path)` | The path of the removed empty directory |

Writes stage a `0600` file named `.vela-disk-*.part` in the destination directory, flush it and publish it with an exclusive hard link or an atomic rename. Concurrent writers to one path produce exactly one complete file, and the others fail with `Already exists`. Moves use `renameatx_np` with `RENAME_EXCL` on macOS and `renameat2` with `RENAME_NOREPLACE` on Linux. They fall back to an exclusive hard link where the filesystem lacks an exclusive rename. Listings omit dot-prefixed names, symlinks and special files. A killed process can leave a staged `.part` file, which the module does not remove. Authorize the owner before you choose a path, and never use an uploaded filename directly.

## Tests

Run `python3 packages/vela-web/test_disk.py -v` for [local disk tests](../test_disk.py). They compile a fixture and use synthetic scratch directories to check binary round trips, no-clobber writes, copy and move, directory listing and removal, traversal and symlink rejection, invalid roots, the 8 MiB and 10,000-entry limits and concurrent writers.

Run `python3 packages/vela-web/test_cloud.py -v` from the repository root. The test starts an isolated loopback endpoint with synthetic credentials and checks signed methods and query strings, part contents, completion XML, cancellation, provider failures, redirect refusal and size limits. It requires no cloud account.

Run `python3 packages/vela-web/test_cloud_stream.py -v` for [streaming storage tests](../test_cloud_stream.py). The local TLS fixture exercises a binary transfer over 2 MiB, missing and truncated objects, certificate validation, concurrent imports, symlink rejection and recovery after killing a downloading process.

Run `python3 packages/vela-web/test_cloud_listing.py -v` for [listing, copy and range tests](../test_cloud_listing.py). A local TLS fixture implements paginated ListObjectsV2 with opaque tokens, CopyObject and ranged GET. The tests walk tree and delimiter listings page by page and reject unsorted, out-of-prefix, looping, tokenless, wrong-bucket, error and DTD pages. They also check copy and move failures, short and ignored ranges, and streamed responses in pieces of at most 64 KiB, including a missing object, a truncated transfer and HEAD.

Run `python3 packages/vela-web/test_cloud_urls.py -v` for [metadata and temporary link tests](../test_cloud_urls.py). The tests recalculate GET and PUT signatures from the emitted URLs, check optional session credentials and request metadata for an object larger than 4 GiB.
