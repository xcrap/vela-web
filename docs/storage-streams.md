# Large S3 transfers

Use the [S3 configuration](cloud.md) and a private bucket. The [cloud module](../starter/cloud.vel) can import an object with `downloadTo`, relay a download with `stream`, export a private file with `uploadFrom` or process a binary object a chunk at a time with `visit`. Run large transfers in jobs with enough time for all the requests.

## Export a private file

Pass the local storage database path supplied to the job, the authorized owner and a file ID returned by `storage.save` or `cloud.downloadTo`. Choose a destination key and a positive byte limit in the application. An existing object with that key may be replaced.

```vela
import cloud

fn archive(database: string, owner: string, file: string) -> Result {
    return cloud.uploadFrom(database, owner, file, "archive/" + owner + "/" + file, 104857600)
}
```

The helper opens a single regular file inside the owner's upload directory. Symlinks and files with multiple hard links are rejected. Keep the source immutable until the upload finishes. Success returns the destination key and preserves the source.

Files up to 2 MiB use one signed PUT, including empty files. Larger files use a multipart upload with at most 10,000 parts of up to 8 MiB each. The helper holds one part buffer and the ordered part receipts. It attempts to abort an unfinished upload when a part or completion fails. A lost completion reply can leave an object in storage. Check the destination before retrying and configure bucket cleanup for abandoned multipart uploads.

## Process a version in chunks

```vela
import cloud

fn firstChunk(key: string) -> Result<u64> {
    return cloud.visit(key, 104857600, 65536, fn[](offset, data) {
        print(offset)
        print(data.len)
        return success(false)
    })
}
```

`visit` makes a HEAD request and checks the declared length against the positive byte limit. For a nonempty object it requires a quoted ETag. Each signed range GET includes an If-Match condition and must return the same ETag and the exact requested byte count. The visitor borrows a buffer of 1 byte to 8 MiB and receives its starting offset. The final buffer can be shorter.

Return `success(true)` to continue or `success(false)` to stop. The result counts delivered bytes, including the final visited chunk. An empty object returns zero without invoking the visitor. A visitor failure, a changed ETag or an incomplete transfer stops the operation. Earlier callbacks may already have produced side effects. Keep their work idempotent or stage it until the whole operation succeeds.

The [TLS tests](../test_s3_stream.py) exercise signed upload parts, cleanup, version changes and early termination with a loopback server.
