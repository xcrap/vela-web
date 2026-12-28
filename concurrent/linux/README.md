# GNU/Linux ARM64 loopback deployment

Review this bundle before running it. It contains executable code and SQL. Startup applies pending migrations automatically in one transaction. Back up the database before updates and review the SQL, including seed data. Keep the executable directory read-only to the service. State belongs in a separate durable directory. Stop the old process before replacing files. Reverting the executable alone cannot undo a migration.

This is a trusted local service on `http://127.0.0.1:@PORT@/`. It has no authentication or TLS. Any process in the same network namespace can access it. Use one of the two launch methods below.

## Check the bundle

On the target, use Debian 13 ARM64 with `python3 libsqlite3-0 libcurl4t64 libllhttp9.2 libgcc-s1 libssl3t64 ca-certificates`, or a compatible runtime matching the build sysroot. The server requires glibc and `/proc/self/exe`. Check the hashes against a trusted copy. The local checksum list can detect accidental changes.

```sh
sha256sum -c SHA256SUMS
/lib/ld-linux-aarch64.so.1 --list ./server
state=$(mktemp -d)
python3 -IB start.py --state "$state" --migrate-only
python3 -IB start.py --state "$state" --check
python3 -IB start.py --state "$state"
```

The last command serves the disposable database. Use Ctrl-C to stop. Retain the state directory only if you intend to keep its data. Run a read-only route from another terminal on the same host. For the notebook example, use `curl --fail http://127.0.0.1:@PORT@/api/notes`.

## systemd

Place the bundle in `/opt/vela-web`, readable by the service with execution allowed on `server`. Review and install `vela-web.service` in the system unit directory. The unit assigns a dynamic user and retains `/var/lib/vela-web/app.sqlite3` through restarts. After installation, reload systemd and start the unit. Check `systemctl status vela-web` and `journalctl -u vela-web`. The process may log internal failures. Restrict access to logs and state.

## Docker on a Linux ARM64 host

The image checks its dynamic libraries at build time. Use a dedicated volume for SQLite. A new named volume inherits the image directory ownership. For an existing bind mount, grant UID and GID 65532 access first. Keep other writers off this volume.

```sh
docker build --platform linux/arm64 -t vela-web:local .
docker run --rm --init --name vela-web --network host \
  --mount type=volume,source=vela-web-data,target=/var/lib/vela-web vela-web:local
```

Host networking shares the host's network namespace. The server still listens only on 127.0.0.1. With an isolated bridge, a client needs to share the container's network namespace. Publishing a bridge port cannot reach a loopback-only listener.

## Proxy boundary

The HTTP adapter allows `127.0.0.1` or `localhost` as Host, optionally with `:@PORT@`. An Origin, if present, must equal `http://` plus that exact host and optional port. A local proxy must share the network namespace, preserve an accepted Host and Origin, send a Content-Length for request bodies and disable retries of writes. Forwarded headers do not establish trust. Do not remove Origin or rewrite public requests to bypass these checks. Public browser origins, external TLS termination and arbitrary remote hosts require a separately reviewed application trust policy.

Each active handler runs in a supervised process. A failure can occur after a durable write. HTTP 500, 504 or a disconnect cannot tell you whether it committed. Use application-level idempotency before retrying writes.
