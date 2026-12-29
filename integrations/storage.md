# Verify S3 storage with RustFS

Use the Vela Web build tools, Python 3, OpenSSL, curl with `--aws-sigv4`
and a local [RustFS 1.1.0 executable](https://github.com/rustfs/rustfs/releases/tag/1.1.0).
Choose the archive for your platform and verify its release checksum.
From the Vela repository root, run

```sh
export VELA_TEST_RUSTFS=/absolute/path/to/rustfs
./vela web providers:verify storage
```

For the standalone check, run `python3 -B integrations/storage.py` from
`packages/vela-web` with the same environment variable. Missing tools and failed
checks produce a nonzero exit status. The last line is a JSON report.

The runner starts an empty, path-style S3 service on a random loopback port.
It generates a temporary CA, TLS certificate, access key and secret. Curl
creates the bucket. The [compiled Vela program](storage/main.vel) uses
`cloud` with production TLS checks to write and retrieve Unicode text,
inspect metadata, copy and move objects, and generate signed upload and
download URLs. An independent HTTPS client uses those URLs to transfer all
256 byte values. Reads with an incorrect secret or an absent CA must fail.

The program uploads a 5 MiB part and a four-byte part, then reads six bytes
across the boundary to verify the completed object. It aborts another upload,
lists four keys across two pages, deletes them and checks that the bucket
is empty. The runner stops RustFS and removes its data and credentials.

This checks [Vela Web's S3 API](../docs/cloud.md) against RustFS. Existing
AWS settings are ignored. It does not access AWS or verify IAM policies.
