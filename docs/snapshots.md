# SQLite backups and recovery

Use these commands for **one local SQLite database**. The starter uses `APP/storage/app.sqlite3`. A release started with `--storage DIR` uses `DIR/app.sqlite3`. Pass file paths directly. The commands ignore external database URLs.

## Back up a database

Run from the repository root with an existing migrated app. In a [release](deployment.md), replace `./vela web` with `./web` and use absolute paths because the launcher changes directories.

```sh
database="$PWD/.build/field-book/storage/app.sqlite3"
backups="$PWD/.build/private-backups"
mkdir -m 700 "$backups"
./vela web db:snapshot "$database" -o "$backups/field-book-01.sqlite3"
./vela web db:verify "$backups/field-book-01.sqlite3"
```

This example uses disposable build storage. In production, choose durable private directories outside the application and web root. Give every snapshot a new name. Protect these files like your live database. They can contain credentials, sessions and queued messages. The files are ordinary SQLite databases without added encryption. Keep protected off-host copies and test recovery regularly.

`db:snapshot` reads a consistent view with SQLite's backup API. It includes committed data from the write-ahead log (WAL) and excludes unfinished transactions. Keep the database and its sidecars together at the live path. Copying the main file alone can lose committed writes. A large copy may delay writers in rollback-journal mode or let the live WAL grow. Pause writes across related stores when their contents must agree.

`db:verify FILE` checks a live database or saved snapshot. It uses a private, auto-deleting SQLite copy so the source can stay read-only while SQLite evaluates constraints. Allow up to one database's worth of temporary space on trusted storage. All three commands require a regular existing file containing at least one application table and run SQLite integrity and foreign key checks on the copy. A failure returns a nonzero exit status. These checks cannot authenticate a backup, establish its age or confirm migration compatibility.

## Rehearse a restore

Use a fresh, private storage directory with no application or worker writing to it.

```sh
recovery="$PWD/.build/recovery-01"
mkdir -m 700 "$recovery"
./vela web db:restore "$backups/field-book-01.sqlite3" -o "$recovery/app.sqlite3"
./vela web db:verify "$recovery/app.sqlite3"
```

`db:restore` expects a standalone snapshot in rollback-journal format as written by `db:snapshot`. It refuses inputs with WAL headers or SQLite sidecars. Both copy commands stage the database privately and publish the checked file with mode `0600` using a hard link on the destination filesystem. They refuse an existing destination, including dangling links, and any existing `-wal`, `-shm` or `-journal` beside that name. Choose another directory if a sidecar exists. Deleting a sidecar can destroy recoverable data.

Before switching a deployment, stop writers and workers. Retain the previous storage directory. Restore matching uploads and keys, check migration history with the matching release and exercise an isolated read. For the starter, run `./web call notes:list --storage "$recovery"` with external database settings unset. Review restored sessions, queue jobs and mail before resuming workers. A restored outbox can repeat past deliveries. Point the application and workers at the new `--storage` directory only after validation.

## Back up the rest separately

- Keep the matching release, configuration and all required [application keys](auth.md) in protected storage.
- Back up `storage/uploads` and any [object storage](cloud.md) independently. Match uploads to the correct account database.
- Use separate backups for [application databases](database.md) on PostgreSQL, MySQL or MariaDB and for shared PostgreSQL authentication.
- Account for durable Redis state, external queues and search indexes. Document which can be rebuilt and which require a separate restore.
