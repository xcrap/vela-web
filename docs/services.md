# Jobs, workflows, messages and clients

[services.vel](../starter/services.vel) exposes the application's queue, outbox, inbox and cache. Use `?` in a function returning `Result` or inspect `.ok` in a controller. The migration command also prepares the framework's `_vx_` tables. These live in `storage/app.sqlite3` even if an application model uses a different database. Use persistent local storage on each host. Multiple processes on that host may share it. The default worker uses SQLite. For workers on different hosts, configure [Redis](#workers-on-different-hosts) or [Amazon SQS](#amazon-sqs).

## Start a worker

Run these commands from the repository root with a fresh directory.

```sh
app=.build/job-demo
./vela web new "$app"
./vela web migrate "$app"
./vela web queue:push "$app" notify '{"recipient":"ana","message":"Report ready"}'
./vela web queue:push "$app" mail '{"to":"ana@example.test","subject":"Report","body":"Ready"}'
./vela web queue:work "$app"
./vela web notifications:list "$app" ana
./vela web mail:list "$app"
```

This delivers one in-app notification and leaves one email pending locally. No HTTP server or external service is needed. From Vela, import `services` and `json` to enqueue work.

```vela
payload = "{\"recipient\":" + json.quote(recipient) + ",\"message\":" + json.quote(message) + "}"
services.enqueue(database, "notify", payload)?
```

Register a handler in [jobs.run](../starter/jobs.vel), validate its payload and return a `Result`. Names accept 1–80 ASCII letters, digits, dots, underscores or hyphens. Payloads are UTF-8 text up to 16 KiB. Only enqueue trusted handler names. Keep secrets out of command lines, job payloads, plans, flags and log messages. The database holds payloads in clear text. Production workers pass the payload to the compiled handler via standard input. Ordinary development jobs retain the original `--job` argument interface.

- `queue:push APP NAME PAYLOAD` accepts `--delay SECONDS`, `--unique KEY`, `--tries N` and `--timeout SECONDS`. The unique key coalesces pending and reserved jobs across handler names. Add `--debounce` to replace the pending payload and reset its delay until the first attempt. The Vela equivalent is `services.debounce(database, name, payload, key, seconds)`. Vela also has `services.delayed(database, name, payload, seconds)` and `services.unique(database, name, payload, key)`.
- `queue:work APP` alternates ready jobs with workflow steps. A batch stops after 100 attempts or when nothing is ready. Set `--limit N` to change this or `--watch` to keep polling once a second. Use `--concurrency N` to run 1–32 jobs at once. Each handler executes in a separate process. A parallel workflow step can run up to eight processes of its own, so budget concurrency accordingly.
- A handler has 30 seconds by default, configurable from 1 to 3600. Each transactional reservation expires 30 seconds after its timeout. A stale worker cannot acknowledge a new reservation. Failed attempts back off exponentially from two seconds to one hour. The default is three attempts, adjustable from 1 to 100.
- Inspect `queue:stats APP` and `queue:failed APP`. Use `queue:retry APP ID` after correcting a failed handler.
- `queue:pause APP` stops new reservations until `queue:resume APP`. `queue:restart APP` tells existing workers to finish active work and exit. SIGTERM also drains a worker. Configure a supervisor to restart exited workers.
- `queue:cancel APP ID` removes a job and invalidates its lease. The worker checks ownership while running and stops the handler if cancelled. Previously committed side effects remain. `services.jobAttempt()` is the current one-based attempt number.

**Delivery is at least once.** A crash between a side effect and its acknowledgement can repeat a handler. Use `services.jobId()` as a stable operation ID during retries. The scaffold's `notifyOnce`, `mailOnce`, `slackOnce` and `smsOnce` calls persist the ID with the effect. Each inbox and outbox has a separate uniqueness constraint. Append distinct suffixes for multiple effects in the same table. Outside a job the ID is empty and deduplication is disabled.

## Workers on different hosts

With `VELA_QUEUE_DRIVER=redis`, producers and workers use Redis 7+ on a standalone server or cluster for jobs, schedules, workflow plans and results, listener registrations, feature flags, locks and counters. Each queue is isolated by `VELA_REDIS_NAMESPACE` and `VELA_QUEUE` (defaults to `default`). Names use 1–64 ASCII letters, digits, dots, underscores or hyphens. Locks and counters share the namespace across queues.

Set the same environment on each producer, scheduler and worker. Inject the password from a secret manager. These illustrative settings assume a TLS Redis endpoint and a migrated bundle. Run the install command once per deployment using a deployment identity with permission to load functions. Repeat it when upgrading the queue library.

```sh
export VELA_QUEUE_DRIVER=redis VELA_QUEUE=reports VELA_REDIS_NAMESPACE=reports-prod
export VELA_REDIS_HOST=redis.example.test VELA_REDIS_PORT=6380 VELA_REDIS_TLS=1
./vela web queue:install "$bundle" --storage "$storage"
./vela web queue:work "$bundle" --storage "$storage" --watch --concurrency 4
```

`queue:install` loads or replaces the Redis function library `vela_queue_v1`. Its scripts use server time for scheduling and lease deadlines. Workers use `FCALL`, hashes and sorted sets for atomic state transitions. Counters and locks also use `EVAL`. Use a dedicated store with persistence and a no-eviction policy. Monitor free memory, replication, backup recovery and append-only log health. The durability of acknowledged writes depends on Redis persistence and failover settings. Switching drivers does not transfer queued jobs.

### Redis Cluster

Keep the seed host and port above. Set `VELA_REDIS_CLUSTER` on every producer, worker and deployment command to add trusted nodes. Supply the exact DNS names or IPv4 addresses and TLS client ports the cluster advertises, including any replicas eligible for promotion. Use 2–32 distinct endpoints including the seed. Every node must accept the same credentials and present a trusted certificate for its own address. Cluster mode requires authenticated TLS even on loopback.

```sh
export VELA_REDIS_CLUSTER=redis-b.example.test:6380,redis-c.example.test:6380
./vela web queue:install "$bundle" --storage "$storage"
./vela web queue:stats "$bundle" --storage "$storage"
```

The installer uses [CLUSTER NODES](https://redis.io/docs/latest/commands/cluster-nodes/) and `CLUSTER MYID` to discover primaries, check their identities and verify a complete, stable slot map. It then loads the library on each primary. Give the deployment identity those permissions plus `FUNCTION LOAD`. Install before enabling workers and repeat after adding a primary. This operation is sequential. If one node fails, fix the error and rerun the install before resuming work.

Each queue's eight keys share the hash tag `{namespace:queue}`. Spread independent queues across slots by choosing different names. Cache entries, locks, counters and broadcast streams route by their own keys. The CLI and native host follow at most four [Redis Cluster redirects](https://redis.io/docs/latest/operate/oss_and_stack/reference/cluster-spec/) for the expected slot and configured nodes. Grant `ASKING` to runtime users for live slot moves. Workers can remember a moved slot. An `ASK` applies to one command on one connection.

If the seed is unreachable the driver can connect to another listed node before sending a command. A dropped reply leaves the result unknown. The driver reports an error without replaying the write. A slot split during migration can also interrupt a multi-key operation. Reconcile the job or workflow state before retrying. Sentinel discovery is unsupported. See the [three-node fixture](../test_redis_cluster.py) and [cross-volume tests](../test_services_distributed.py).

**Local state.** Sessions use SQLite unless `VELA_AUTH_DATABASE_URL` selects [shared PostgreSQL authentication](auth.md#shared-authentication). Inboxes, delivery outboxes, local cache entries and the starter’s SQLite application data remain on their respective volumes. Run each required outbox worker on the host that creates those rows. Where a side effect must be unique across hosts, use a unique operation ID in a shared application database or pass the ID to an idempotent downstream service. Local inbox and outbox uniqueness only covers one SQLite file.

## Amazon SQS

Choose `VELA_QUEUE_DRIVER=sqs` for standard or FIFO message queues. [Vela producers](../native/services_sqs.m) sign `SendMessage` directly. The [management commands and workers](../service/sqs.py) use the optional boto3 SDK. SQLite and Redis need no SDK.

Configure a queue in AWS with a [dead-letter queue and redrive policy](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html). Grant producers `sqs:SendMessage`. Grant workers `sqs:GetQueueAttributes`, `sqs:ReceiveMessage`, `sqs:ChangeMessageVisibility` and `sqs:DeleteMessage`. Inject `VELA_SQS_ACCESS_KEY`, `VELA_SQS_SECRET_KEY` and, for temporary credentials, `VELA_SQS_SESSION_TOKEN` separately on each host. The driver requires explicit SQS credentials and a matching regional AWS HTTPS queue URL. The worker removes AWS and SQS environment variables before it starts a job.

For a migrated app, substitute your region, account ID and queue name. Use a disposable queue for this example. The commands send one notification and consume available jobs.

```sh
python3 -m venv .build/sqs-worker
.build/sqs-worker/bin/python3 -m pip install 'boto3>=1.36,<2'
export PATH="$PWD/.build/sqs-worker/bin:$PATH"
export VELA_QUEUE_DRIVER=sqs VELA_SQS_REGION=us-east-1
export VELA_SQS_QUEUE_URL=https://sqs.us-east-1.amazonaws.com/123456789012/jobs
./vela web queue:push "$app" notify '{"recipient":"ana","message":"Report ready"}'
./vela web queue:stats "$app"
./vela web queue:work "$app" --concurrency 2 --limit 10
```

For a release with a separate SDK environment, run the bundled manager from the release directory using that interpreter. Use absolute paths for the virtual environment and storage.

```sh
cd "$bundle"
"$venv/bin/python3" -BsE runtime/cli.py queue:work --storage "$storage" --watch
```

Use `services.enqueue` for immediate jobs. Standard queues also accept `services.delayed` or `--delay` up to 900 seconds. For a queue ending in `.fifo`, set `VELA_SQS_GROUP_ID`. Use `services.unique` or `--unique` to supply a [FIFO deduplication ID](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SendMessage.html). The group and ID each allow 1–128 ASCII letters, digits, dots, underscores, colons or hyphens. A regular enqueue generates a new ID. FIFO deduplication lasts five minutes. FIFO queues reject per-message delay.

The worker checks the redrive policy before consuming jobs. It sets visibility to the handler timeout plus 30 seconds before running the registered handler. Success deletes that receipt. Failure sets visibility to the retry delay. A crash or uncertain acknowledgement leaves AWS to determine redelivery. Queue statistics are approximate. Use a shared idempotency store for effects across hosts.

SQS supports `queue:push`, `queue:work` and `queue:stats`. It rejects per-job `--tries`, debounce, queue administration and the Redis workflow, scheduling, event and flag commands. Manage failed messages in the AWS dead-letter queue. Use SIGTERM to drain a worker.

The [SQS tests](../test_sqs.py) exercise a native producer and a local worker double. To exercise boto3 against the same isolated TLS fixture, run `VELA_TEST_SQS_SDK=1 python3 -B -m unittest discover -s packages/vela-web -p test_sqs.py` from the repository root with the SDK installed.

## Durable workflows

A [workflow](../starter/workflow.vel) is an ordered JSON plan under an immutable application key. This example creates a welcome message, waits for approval and sends the saved text to the local inbox.

```sh
plan='[{"job":"welcome","payload":{"recipient":"ana","name":"Ana"}},{"wait":"approved"},{"job":"notify","from":0,"tries":4}]'
./vela web workflow:start "$app" welcome-1 "$plan"
./vela web queue:work "$app"
./vela web workflow:status "$app" welcome-1
./vela web workflow:resume "$app" welcome-1 approved yes
./vela web queue:work "$app"
./vela web notifications:list "$app" ana
```

A plan has 1–100 steps. A job accepts `payload` as text or JSON, or `from` as the zero-based index of an earlier result. Job steps can override `tries` and `timeout`. The worker captures the handler's return value from stdout, up to 16 KiB. Avoid extra prints in handlers. `{"sleep":60}` releases the worker until the deadline. `{"wait":"approved"}` pauses for a uniquely named signal and saves its payload as the result. A signal may arrive before the wait.

Add `"timeout":3600` to a wait to fail it after one hour without a signal. To run independent jobs concurrently, add one parallel step to the plan.

```json
[
  {"parallel":[
    {"job":"welcome","payload":{"recipient":"ana","name":"Ana"}},
    {"job":"welcome","payload":{"recipient":"rui","name":"Rui"}}
  ],"tries":3,"timeout":30}
]
```

Each of the 1–8 branches may use a payload or refer to an earlier step. Successful branches checkpoint separately. Retries reuse their results and rerun incomplete branches. The final result is a JSON array of strings in input order, limited to 16 KiB in total. `workflow.batch(database, key, jobsJson)` starts a single parallel step.

Both stores commit the step's result and advance the cursor together. A restart picks up at the next unfinished step. Use `workflow:list APP` to see runs. Status output omits payloads and results. Reuse the same plan bytes for idempotent starts. Validate permissions before accepting external signals and keep plans in trusted application code.

| Vela call | CLI command | Effect |
| --- | --- | --- |
| `workflow.start(database, key, plan)` | `workflow:start APP KEY PLAN` | Register a plan under a stable key. |
| `workflow.status(database, key)` | `workflow:status APP KEY` | Read progress as JSON. |
| `workflow.result(database, key, index)` | Vela only | Read a completed step's result by zero-based index. |
| `workflow.resume(database, key, signal, payload)` | `workflow:resume APP KEY SIGNAL PAYLOAD` | Deliver a signal, including while paused. |
| `workflow.pause(database, key)` | `workflow:pause APP KEY` | Pause between steps. |
| `workflow.unpause(database, key)` | `workflow:continue APP KEY` | Restore the prior state, including any signal received during the pause. |
| `workflow.retry(database, key)` | `workflow:retry APP KEY` | Retry the failed step with earlier checkpoints intact. |
| `workflow.cancel(database, key)` | `workflow:cancel APP KEY` | Invalidate the active lease and stop future steps. A running handler may already have produced effects. |
| `workflow.forget(database, key)` | `workflow:forget APP KEY` | Permanently remove a completed, failed or cancelled run, including results, branch checkpoints and signals. Reusing the key starts a fresh execution. |

A control request against the wrong state returns a failed result. For example, a running worker must finish its current step before the run can pause.

## Scheduling, events and feature flags

```sh
./vela web schedule:add "$app" notify '{"recipient":"ana","message":"Hourly update"}' --every 3600
./vela web schedule:list "$app"
./vela web schedule:run "$app"
./vela web queue:work "$app"
./vela web schedule:remove "$app" notify
./vela web event:listen "$app" report.ready notify
./vela web event:emit "$app" report.ready '{"recipient":"ana","message":"Ready"}'
./vela web flag:set "$app" editor true --percent 10
./vela web flag:set "$app" editor true --scope ana
```

A new schedule is due immediately. Run `schedule:run` periodically or keep `schedule:work` running. A tick enqueues due work and advances the clock atomically. Missed intervals and pending occurrences coalesce. Each handler has one interval in seconds. Updating it preserves its next execution time. Vela exposes `services.schedule(database, name, payload, seconds)` and `services.unschedule(database, name)`.

[Events](../starter/events.vel) map names to queued handlers. Use `events.listen(database, event, job)`, `events.emit(database, event, payload)` and `events.forget(database, event, job)`. One operation queues all listeners in the selected store. Redis accepts up to 256 registered event and handler pairs per queue. The equivalent CLI commands are `event:listen`, `event:emit`, `event:forget` and `event:list`.

[Feature flags](../starter/features.vel) support JSON values and scoped overrides. Define one with `features.define(database, name, scope, value, percent)`. An empty scope is global. `features.value(database, name, scope)` selects an explicit override first and returns JSON `false` for missing or excluded subjects. A stable hash of name and scope assigns rollout buckets from 0 to 99. `features.enabled` checks for boolean true and returns false on lookup failure. Use a stable authenticated ID for scope. Keep access control separate. `features.forget(database, name, scope)`, `flag:forget APP NAME --scope ID` and `flag:list APP` manage overrides.

## Cache

```vela
services.put(database, "weather", "Clear", 300)?
cached = services.get(database, "weather")
if cached.ok { print(cached.value) }
services.forget(database, "weather")?
```

Missing or expired entries return `cache miss`. An empty string is a hit. TTLs range from one second to 365 days. Keys are limited to 1024 UTF-8 bytes and values to 1 MiB. SQLite removes expired entries on writes. `cache:clear APP` clears this app's local cache.

Use `services.remember` for the [Laravel Rust cache pattern](https://laravel.com/rust/docs/cache) of loading a value on demand. A scoped callback runs only on a miss. Read errors propagate, and a failed callback leaves the key free for another attempt.

```vela
summary = services.remember(database, "published:summary", 60, fn[database]() {
    return sqlite.query(database, "SELECT count(*) AS total FROM notes")
})?
```

Concurrent misses may compute the value more than once. The first successful insert wins and other callers read the winner. Keep the loader free of irreversible side effects. For direct use, `services.add(database, key, value, ttl)` atomically returns the text `true` if it inserted the entry or `false` if a live value already exists. `services.pull(database, key)` reads and removes a live entry atomically. Only one caller can claim it. If the caller crashes after removal, the entry is gone.

Redis equivalents are `services.redisPut`, `redisGet`, `redisForget`, `redisRemember`, `redisAdd` and `redisPull`. Replace the first database argument with a unique, nonempty scope per app and environment. The encoded key limit includes the namespace. Commands use short-lived RESP2 connections. Add uses SET with NX and expiry. Pull uses GETDEL and requires Redis 6.2 or newer. No command flushes a Redis database.

Set `VELA_REDIS_PORT` and optionally `VELA_REDIS_HOST` (defaults to `127.0.0.1`). Production and all other hosts require `VELA_REDIS_PASSWORD` and verified TLS. Set `VELA_REDIS_USER` for an ACL user and `VELA_REDIS_CA` for a private PEM trust bundle. Credentials always require TLS. Only an unauthenticated development instance on `127.0.0.1` may use plaintext. Set `VELA_REDIS_TLS=1` to force TLS there too. The cache API is independent of the queue driver.

### Coordination

[Coordination](../starter/coordination.vel) uses SQLite locally and Redis when the Redis queue driver is configured. `acquire` returns a random ownership token. A competing claim, an expired lease or a mismatched release returns a failed result. A lock expires even when the owner is still running. Check each refresh and stop protected work on failure. Use a unique database constraint for irreversible operations. `increment` returns a decimal string. Its first call opens a fixed window and further calls preserve the original deadline.

```vela
owner = coordination.acquire(database, "report", 120)?
coordination.refresh(database, "report", owner, 120)?
coordination.release(database, "report", owner)?
visits = coordination.increment(database, "visits", 60)?
```

## Inbox and delivery

`services.notify(database, recipient, message)` writes to the inbox. `services.notifications(database, recipient)` returns the latest 100 messages as JSON with Unix timestamps. `services.markRead(database, recipient, id)` marks the matching row read. In HTTP handlers derive the recipient from the authenticated user.

For a [notification inbox](https://laravel.com/rust/docs/notifications), use `services.unread(database, recipient)` to return up to 100 unread messages, newest first. `services.unreadCount(database, recipient)` returns the full count as decimal text, including messages beyond this page. `services.markUnread(database, recipient, id)` clears one matching timestamp. `services.markAllRead(database, recipient)` marks the entire unread inbox in a single update and preserves earlier read times. Every operation is scoped to the supplied recipient.

Calling `services.mail(database, to, subject, body)`, `services.slack(database, message)` or `services.sms(database, phone, message)` only creates an outbox row. **Delivery requires explicitly starting a channel worker.** Configure each worker with its own secrets through the process environment.

| Channel | Configuration |
| --- | --- |
| `mail` | `VELA_MAIL_FROM` and the providers listed in `VELA_MAIL_PROVIDERS` (default `smtp`). SMTP uses `VELA_SMTP_HOST`, optional `VELA_SMTP_PORT` (465), and `VELA_SMTP_USER` with `VELA_SMTP_PASSWORD`. Implicit TLS starts immediately. Use one plain ASCII mailbox per address. Resend and Postmark are described below. |
| `slack` | `VELA_SLACK_WEBHOOK` is the full HTTPS incoming webhook URL. Keep the entire URL secret. Messages are sent as text. |
| `sms` | Set `VELA_SMS_URL` to a full HTTPS endpoint, `VELA_SMS_FROM` and `VELA_SMS_TOKEN`. Default requests use a bearer token and JSON fields `from`, `to`, `body`. Setting `VELA_SMS_ACCOUNT` selects Basic authentication and form fields `From`, `To`, `Body` for a Twilio-compatible Messages endpoint. Use international numbers with a leading plus. |

TLS uses system trust or the `VELA_SMTP_CA`, `VELA_NOTIFY_CA`, `VELA_RESEND_CA` and `VELA_POSTMARK_CA` PEM files. The HTTPS workers refuse redirects. An accepted submission confirms relay acceptance only. A timeout after submission or a crashed worker can leave an `uncertain` item. Reconcile with the provider before running `mail:retry APP ID --confirmed`. A confirmed rejection may retry automatically up to three attempts. Inspect `mail:list APP`, requeue a failed item with `mail:retry APP ID`, or submit a specific pending or failed email with `mail:send APP ID`.

Development account codes have state `local` and never leave the outbox. **Anyone with database or local CLI access can read development codes** using `mail:show APP ID`. Keep output out of logs. In production, body inspection is disabled. Production verification and recovery rows stay private across retries. The worker clears private bodies after acceptance or when it finds an expired item after 15 minutes. Protect the database, backups and worker environment.

For a release bundle, point every process at the same migrated storage. Run the following as separate supervised processes. Start only configured channels intended to contact providers.

```sh
./vela web queue:work "$bundle" --storage "$storage" --watch
./vela web schedule:work "$bundle" --storage "$storage"
./vela web mail:work "$bundle" --storage "$storage" --channel mail --watch
./vela web mail:work "$bundle" --storage "$storage" --channel slack --watch
./vela web mail:work "$bundle" --storage "$storage" --channel sms --watch
```

### Full mail messages

Use [mail.vel](../starter/mail.vel) when a message needs HTML, several recipients, reply-to addresses or attachments. It provides `to`, `cc`, `bcc`, `replyTo`, `plain`, `html` and `attach`. Each builder keeps the first problem, and `mail.queue(database, message)` returns it as the error. Inside a job, use `mail.queueOnce(database, message, services.jobId() + ":invoice")`.

```vela
message = mail.message(email, "Invoice 42")
message = mail.bcc(message, "audit@example.test")
message = mail.replyTo(message, "billing@example.test")
message = mail.plain(message, "Your invoice is attached.")
message = mail.html(message, "<p>Your invoice is attached.</p>")
message = mail.attach(message, "invoice-42.pdf", "application/pdf", pdfBase64)
mail.queue(database, message)?
```

| Part | Rule |
| --- | --- |
| Addresses | One plain ASCII mailbox each, without a display name. Up to 50 distinct To, Cc and Bcc recipients in total, compared without case. Up to 5 reply-to addresses. |
| Subject | 1 to 998 bytes on one line. CR, LF and other control characters are rejected. |
| Body | Plain text, HTML or both. Both send as `multipart/alternative`. |
| Attachments | Up to 10 files and 512 KiB in total after decoding. Supply standard padded base64. Filenames take 1 to 255 bytes on one line, without quotes, slashes or backslashes. The content type is a bare `type/subtype` without parameters, never `multipart/*` or `message/*`. |
| Envelope | The stored JSON is at most 1 MiB. |

The message enters the same durable outbox as `services.mail`, with the same states, retries, reconciliation and failover. The row is stored with channel `mail.v1`, and its body holds a versioned JSON envelope. `mail:work --channel mail` and `mail:send` deliver both kinds of row. Text in an ordinary `services.mail` body is always sent as plain text and never read as an envelope. The worker validates every envelope again before it contacts any provider. A malformed row becomes `failed` without a connection. Under `VELA_ENV=testing` a faked `mail` service records the envelope in memory. The fake accepts up to 262,144 UTF-16 code units per call. Test larger messages through the local outbox.

**Bcc recipients never appear in a message header.** SMTP submits them only as envelope recipients. Resend and Postmark receive them in their dedicated Bcc fields. `mail:list` shows the first To address only. In development, `mail:show` prints the entire envelope, including Bcc and attachments. Delivered envelopes stay in the outbox like plain bodies, so remove old rows according to your retention policy.

An SMTP relay can refuse some recipients and accept the others. The message is then `sent`, and the log records how many recipients were refused, without naming them. It is never resubmitted. If every recipient is refused, the item is retried only when all of the refusals were temporary 4xx replies.

### Transactional mail providers

The mail worker can submit plain-text and [full messages](#full-mail-messages) through [Resend](https://resend.com/docs/api-reference/emails/send-email) or [Postmark](https://postmarkapp.com/developer/api/email-api). Set `VELA_MAIL_PROVIDERS` to an ordered, comma-separated list of distinct names. Leaving it unset keeps the SMTP-only default. `VELA_MAIL_FROM` must be a sender verified with each provider. Inject credentials from a secret manager.

| Name | Request | Configuration |
| --- | --- | --- |
| `smtp` | Implicit TLS SMTP submission | As in the table above |
| `resend` | `POST` with a bearer key, the outbox envelope as `Idempotency-Key` and tag `vela_outbox` set to the outbox ID. Full messages add `cc`, `bcc`, `reply_to`, `html` and `attachments` with `content_type`. | `VELA_RESEND_KEY`, optional `VELA_RESEND_URL` (`https://api.resend.com/emails`), `VELA_RESEND_CA` |
| `postmark` | `POST` with `X-Postmark-Server-Token`, open and link tracking disabled and metadata `vela_outbox` set to the outbox ID. Full messages add `Cc`, `Bcc`, `ReplyTo`, `HtmlBody` and `Attachments`. | `VELA_POSTMARK_TOKEN`, optional `VELA_POSTMARK_URL` (`https://api.postmarkapp.com/email`), `VELA_POSTMARK_STREAM` (`outbound`), `VELA_POSTMARK_CA` |

```sh
export VELA_MAIL_FROM=app@example.test VELA_MAIL_PROVIDERS=resend,postmark
./vela web mail:work "$bundle" --storage "$storage" --channel mail --watch
```

The worker checks every listed provider's configuration before it claims a message. Credentials must be printable ASCII without spaces. Endpoints must be HTTPS without embedded credentials or a fragment. Error messages name the variable, never its value.

**Failover happens only before submission.** The worker tries providers in order for every attempt. It moves to the next one only when a DNS, TCP or TLS connection fails, or when an SMTP connection drops before the message is submitted. Once a request has been sent, its outcome is final for that attempt:

| Reply | State |
| --- | --- |
| 2xx with the provider's message ID (Resend `id`, Postmark `MessageID` with `ErrorCode` 0) | `sent`. The log names the provider. |
| 429 | Retried later from the first provider, up to three attempts |
| Other 3xx or 4xx, such as 401, 422 or a redirect | `failed` |
| 408, 409, 5xx, a 2xx without a valid ID, a reply over 64 KiB, a timeout or a dropped connection | `uncertain` |

Resend reuses the stable outbox envelope as its idempotency key and returns its first reply to a repeated key for 24 hours. Postmark has no idempotency key. Reconcile an `uncertain` item through the provider's activity log, using the outbox ID tag or metadata, before running `mail:retry APP ID --confirmed`. Providers keep message content under their own retention policies. Private verification and recovery codes leave the host once submitted, just as with SMTP.

## Outgoing HTTPS and AI

The [HTTP client](../starter/httpClient.vel) uses an operator-configured HTTPS origin in `VELA_HTTP_BASE`, optionally including a path prefix. Set `VELA_HTTP_TOKEN` to add bearer authentication. Pass paths starting with one slash. The transport uses NSURLSession on macOS and libcurl on Linux. Both verify TLS, refuse redirects and keep cookies isolated. `VELA_HTTP_CA` can select one private PEM root. Never pass an untrusted path to a privileged API.

```vela
response = httpClient.get("/reports/42")?
if httpClient.status(response) == 404 { return failure("unknown report") }
return httpClient.requireSuccess(response)
```

`get`, `head`, `delete` and JSON `post`, `put`, `patch` return a JSON envelope with status, lowercase headers and UTF-8 body. `httpClient.body(response)` reads any status. `requireSuccess` rejects non-2xx statuses. For custom headers and timeout use `httpClient.request(method, path, headersJson, body, seconds)`. Requests accept up to 1 MiB and responses up to 4 MiB. The default timeout is ten seconds, adjustable from 1 to 120.

Use `httpClient.query(path, fields)` to send a GET or `httpClient.form(path, fields)` to post URL-encoded fields. Supply a JSON object with up to 128 string fields and at most 64 KiB of input. The Vela HTTP library escapes names and values separately, including spaces, plus signs and UTF-8 bytes. The entire GET path must fit in 8192 bytes after encoding.

```vela
fields = "{\"island\":\"São Jorge\",\"page\":\"2\"}"
response = httpClient.query("/reports", fields)?
```

`httpClient.retry(path, attempts, delayMs)` retries a GET on transport errors, 408, 429 and server errors. Use 1–5 attempts and a delay up to 5000 milliseconds. `httpClient.pool(pathsJson, seconds)` runs up to eight same-origin GET requests concurrently and returns response envelopes in input order. A transport failure fails the pool. The combined result is capped at 8 MiB. Requests carry the current trace context unless an explicit header overrides it.

For server-sent events call `httpClient.events(path, seconds)` and repeatedly read `httpClient.nextEvent(handle)`. Each read returns one event's data with multiple data lines joined. EOF or a transport error ends the stream with a failed result. Close an unfinished reader with `httpClient.closeEvents(handle)`. The 4 MiB limit applies across the entire stream. Each event line is limited to 256 KiB. Up to four readers may be open in a request.

[AI helpers](../starter/ai.vel) use a separate `VELA_AI_BASE` (include the API version prefix), `VELA_AI_KEY` and optional `VELA_AI_CA`. Set these variables only for workers allowed to submit data. Model names are application arguments. Calls use a 30-second timeout and OpenAI-compatible Chat Completions and Embeddings endpoints.

```vela
summary = ai.prompt(model, "Summarize this public report")?
answer = ai.structured(model, "Count the islands", schema)?
vector = ai.embed(embeddingModel, summary)?
```

`ai.chat(model, messagesJson, formatJson)` supports a conversation and optional response format (empty text omits it). `structured` asks the provider for a strict JSON object and checks the result locally. Use object schemas with all properties required and `additionalProperties: false`. Supported types are objects, arrays with `items`, strings, numbers, integers, booleans and null. Scalar `enum` is supported. The schema is limited to 64 KiB, 32 levels and 256 properties per object. `embed` returns a nonempty JSON array of numbers. Treat generated output as untrusted. These calls are synchronous, so long work belongs in a job with a suitable timeout.

For a streamed chat completion, `ai.next` skips metadata and returns one content fragment. A successful empty fragment means the provider sent its terminal marker. A truncated connection fails the read. Call `ai.close(handle)` when stopping early.

```vela
handle = ai.stream(model, input)?
part = ai.next(handle)?
while part != "" {
    print(part)
    part = ai.next(handle)?
}
```

### Text providers and failover

The [Vela adapters](../starter/aiProviders.vel) support single-turn text prompts and streaming for six allowlisted providers across three protocols. Configure only the HTTPS endpoints approved to receive your input. Include the API version prefix in the base URL. Each provider has its own base, key and optional private PEM root. A provider never falls back to another provider's settings. For example, `groq` fails with `set VELA_GROQ_KEY` even when `VELA_AI_KEY` is present. In production, a CA setting must be an absolute path.

| Name | Operation | Base, key and optional trust root |
| --- | --- | --- |
| `openai` | OpenAI-compatible Chat Completions | `VELA_AI_BASE`, `VELA_AI_KEY`, `VELA_AI_CA` |
| `groq` | [Chat Completions](https://console.groq.com/docs/api-reference#chat-create) through the OpenAI protocol | `VELA_GROQ_BASE`, `VELA_GROQ_KEY`, `VELA_GROQ_CA` |
| `mistral` | [Chat Completions](https://docs.mistral.ai/api/#tag/chat) through the OpenAI protocol | `VELA_MISTRAL_BASE`, `VELA_MISTRAL_KEY`, `VELA_MISTRAL_CA` |
| `deepseek` | [Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion) through the OpenAI protocol. Reasoning content is never returned. | `VELA_DEEPSEEK_BASE`, `VELA_DEEPSEEK_KEY`, `VELA_DEEPSEEK_CA` |
| `anthropic` | [Messages](https://platform.claude.com/docs/en/api/messages/create), version `2023-06-01`, 4,096 output token default | `VELA_ANTHROPIC_BASE`, `VELA_ANTHROPIC_KEY`, `VELA_ANTHROPIC_CA` |
| `gemini` | [generateContent, streamGenerateContent](https://ai.google.dev/api/generate-content) and [embedContent](https://ai.google.dev/api/embeddings) | `VELA_GEMINI_BASE`, `VELA_GEMINI_KEY`, `VELA_GEMINI_CA` |

For example, use `https://api.groq.com/openai/v1`, `https://api.mistral.ai/v1`, `https://api.deepseek.com/v1`, `https://api.anthropic.com/v1` or `https://generativelanguage.googleapis.com/v1beta`. Choose models available to your deployment. Pass the Gemini model ID without a `models/` prefix. Other model IDs, such as Groq's `openai/gpt-oss-20b`, travel only in the JSON body. The native client sends each key only to its own base, as a bearer token, `x-api-key` or `x-goog-api-key`. AI requests accept only a `Content-Type` header, so application code cannot attach another credential. The following example accepts model IDs from trusted application code.

```vela
answer = ai.promptWith("anthropic", primaryModel, input)?
chain = "[{\"provider\":\"anthropic\",\"model\":" + json.quote(primaryModel) +
    "},{\"provider\":\"gemini\",\"model\":" + json.quote(backupModel) + "}]"
reply = ai.failover(chain, input)?
answeringProvider = json.getString(reply, "provider")?
answerText = json.getString(reply, "text")?
```

As in the [Laravel Rust provider guide](https://laravel.com/rust/docs/ai), the application chooses the order. The two calls above are independent examples. `failover` validates 1–4 provider and model pairs in up to 4 KiB of JSON before sending anything. It returns JSON fields `provider`, `model` and `text`. Each attempt has its own 30-second limit. Only HTTP 408, 429, 500, 502, 503, 504 and 529 advance to the next entry, plus 498 from `groq`, which reports that its flex tier is at capacity. A transport or configuration error, failed authentication, malformed response or incomplete generation stops the chain. Grant access to every fallback deliberately. Each attempted provider can receive the entire prompt and charge for it.

**Response controls.** `ai.promptUsing(provider, model, input, options)`, `ai.failoverUsing(chain, input, options)` and `ai.streamUsing(provider, model, input, options, callback)` accept a JSON object with optional `maxTokens` (1–65536) and `temperature`. Temperature must be a plain decimal with up to four fractional digits. The range is 0–2, or 0–1 for `anthropic`. Empty text keeps provider defaults. Unknown fields, exponents and out-of-range values fail before any request. `failoverUsing` checks the controls against every entry first. The adapters send `max_completion_tokens` to `openai` and `groq`, `max_tokens` to `mistral`, `deepseek` and `anthropic`, and `generationConfig.maxOutputTokens` to `gemini`. A provider may enforce a narrower model limit.

```vela
answer = ai.promptUsing("groq", model, input, "{\"maxTokens\":256,\"temperature\":0.2}")?
```

```vela
ai.streamTo("gemini", model, input, fn[](piece) {
    print(piece)
    return success("")
})?
```

The callback receives visible text as it arrives. Returning a failed result closes the stream and passes the failure back to the caller. The reader checks provider completion markers and fails on premature EOF. OpenAI-protocol streams, including Groq, Mistral and DeepSeek, must send a `stop` finish reason followed by `[DONE]`. A usage-only event may come between them. An `error` event, another finish reason or a missing marker fails the call, even after partial text. A stream is never replayed to another provider.

`ai.structuredWith(provider, model, input, schema)` uses the same schema rules as `structured`. `openai`, `groq` and `mistral` receive a strict `json_schema` response format. `gemini` receives `responseMimeType` `application/json` with `responseJsonSchema`. `anthropic` and `deepseek` fail before sending. `ai.embedWith(provider, model, input)` accepts `openai` (Embeddings) or `gemini`, which uses native `embedContent` and returns `embedding.values` as a nonempty JSON array of numbers. Automatic model tool calls use the `openai` profile. Tests use synthetic loopback HTTPS endpoints, so verify live model IDs, permissions and quotas before deployment.

```vela
counted = ai.structuredWith("gemini", model, "Count the islands", schema)?
vector = ai.embedWith("gemini", "gemini-embedding-001", summary)?
```

### Classification and vector search

Use [classify.vel](../starter/classify.vel) to limit the answers a model can return. Choose the providers on the server and authorize any transfer of customer data to each of them. The classifier checks the entire list of one to four targets before sending the prompt. It checks the answer locally against the schema. A malformed answer fails immediately.

```vela
import classify

fn team(question: string) -> Result {
    targets = "[{\"provider\":\"openai\",\"model\":\"gpt-4o-mini\"}]"
    labels = stringVector()
    push(mut labels, "billing")
    push(mut labels, "support")
    return classify.choose(targets, question, labels)
}
```

Provide 2–64 distinct labels. For a boolean use `classify.decide(targets, question)?`. For an integer use `classify.rate(targets, question, 1, 5)?` with inclusive bounds in 0–100. Use `classify.ask(targets, question, schema)?` for a custom result. Check authorization independently of the answer.

[embeddings.vel](../starter/embeddings.vel) can rank a candidate set without a separate vector server. Filter candidates by access first, and use the same embedding model for the query and all candidates. This example runs offline.

```vela
import embeddings

fn main() {
    keys = stringVector()
    vectors = stringVector()
    push(mut keys, "north")
    push(mut keys, "east")
    push(mut vectors, "[0,1]")
    push(mut vectors, "[1,0]")
    print(embeddings.nearest("[0,2]", keys, vectors, 1)?)
}
```

`nearest` returns a JSON array with `key` and cosine `score` for the best 1–100 matches. Ties keep their input order. Supply up to 4,096 candidates with nonzero vectors of the same dimension, each containing 1–4,096 finite numbers. The example returns `north`.

* `embeddings.batch(provider, model, inputs, mut output)?` submits 1–32 nonempty strings totaling at most 128 KiB to `openai` or `gemini`. Results are appended in input order after validation.
* `embeddings.cached(database, tenant, provider, model, input, ttl)?` caches a single vector. The key hashes the tenant, provider, model and input. The vector itself is stored in plain form in the local cache. Apply the same retention and access controls as for the original data.

The [tests](../test_ai_data.py) use local HTTPS fixtures and exercise invalid responses, cache isolation and ranking.

### Model tool calls

[agent.vel](../starter/agent.vel) runs OpenAI-compatible function requests against an [application registry](../starter/aiTools.vel) in Vela. Use an explicit allowlist per request and supply only catalog entries the current user may see. The example registry contains two read-only functions. `catalog_lookup` retrieves one JSON record by exact key. `text_bytes` counts UTF-8 bytes.

```vela
allowed = "[\"catalog_lookup\",\"text_bytes\"]"
catalog = "{\"A\":{\"title\":\"São Jorge\"}}"
answer = agent.ask(model, "Find the title of A and count its UTF-8 bytes.", allowed, catalog, 3)?
```

`ask` submits strict function schemas generated from the allowlist. It validates every requested name, call ID and argument object before dispatching a turn. It appends each result under the matching `tool_call_id` and returns the final text. A response can contain up to eight tool calls. The loop allows 1–8 tool rounds plus a final answer, with at most 16 calls total. Repeated IDs fail. Each argument document and tool output is limited to 16 KiB, and conversation history to 512 KiB.

To apply a synchronous application policy to each proposal, use `agent.askWithApproval`. Its callback receives the call ID, registered tool name and validated argument JSON. The whole turn must pass before any tool executes. A denied turn returns `tool approval denied` without submitting a tool response.

```vela
allowed = "[\"catalog_lookup\"]"
answer = agent.askWithApproval(model, input, allowed, catalog, 3, fn[approvedKey](id, name, args) {
    key = json.getString(args, "key")
    return name == "catalog_lookup" && key.ok && key.value == approvedKey
})?
```

For human review across requests, call `agent.turn(model, historyJson, allowed)` to return a normalized assistant message without executing any tools. Inspect the proposed calls, obtain any necessary approvals, and use `agent.toolResult(id, output)` for each approved result. Keep an application record of fulfilled IDs when resuming later. Automatic orchestration belongs with safe read-only functions. Model output never supplies an executable, SQL statement or destination URL to either starter tool. A tool result is sent back to the configured provider, so restrict its contents independently of the prompt.

To register an application tool, edit `aiTools.parameters`, `aiTools.description` and `aiTools.invoke`. Keep authorization and argument limits inside the handler too. Select allowed names in application code. The upstream model must support Chat Completions function calls and strict JSON schemas.

### Images, speech and transcription

[media.vel](../starter/media.vel) calls OpenAI [image generation](https://platform.openai.com/docs/api-reference/images/create), [speech](https://platform.openai.com/docs/api-reference/audio/createSpeech) and [transcription](https://platform.openai.com/docs/api-reference/audio/createTranscription) through the `openai` profile: `VELA_AI_BASE` (for example `https://api.openai.com/v1`), `VELA_AI_KEY` and optional `VELA_AI_CA`. Only these calls reach `/images/generations`, `/audio/speech` and `/audio/transcriptions`, and `httpClient.clientRequest` with the `ai` profile cannot. The same native client verifies TLS, refuses redirects and sends the key only as a bearer token to that base. Binary data crosses into Vela as standard padded base64 without line breaks.

```vela
options = media.imageOptions()
options.size = "1024x1024"
options.format = "webp"
picture = media.imageWith("gpt-image-1", "A lighthouse at dawn", options)?
voice = media.speech("gpt-4o-mini-tts", "Your report is ready.", "coral")?
words = media.transcribe("gpt-4o-transcribe", "wav", recordingBase64)?
```

| Call | Result | Options (empty text keeps the provider default) |
| --- | --- | --- |
| `image(model, prompt)`, `imageWith(model, prompt, options)` | `media.Image` with `base64`, `mime` and `revisedPrompt` | `media.imageOptions()`: `size` (`auto`, `256x256`, `512x512`, `1024x1024`, `1536x1024`, `1024x1536`, `1792x1024`, `1024x1792`), `quality` (`auto`, `low`, `medium`, `high`, `standard`, `hd`), `format` (`png`, `jpeg`, `webp`) and `background` (`auto`, `opaque`, `transparent`) |
| `speech(model, input, voice)`, `speechWith(model, input, options)` | `media.Audio` with `base64` and `mime` | `media.speechOptions(voice)`: `voice`, `format` (`mp3` by default, `opus`, `aac`, `flac`, `wav`, `pcm`), `speed` (0.25–4) and `instructions` |
| `transcribe(model, format, audio)`, `transcribeWith(model, format, audio, options)` | Transcript text | `media.transcriptOptions()`: `language` (two-letter ISO-639-1), `prompt` and `temperature` (0–1) |

Options are checked before any request. Model IDs use 1–128 ASCII letters, digits, `.`, `_`, `-` or `:`. Voices are lowercase names such as `alloy` or `coral`. `speed` and `temperature` are decimal strings with one integer digit and up to two decimal places, such as `"1"`, `"0.5"` or `"1.25"`. Unknown values fail with an `unsupported` message. Image prompts take 1–32,000 bytes. Speech input and instructions take up to 4,096 characters each. A transcription prompt takes up to 4,096 bytes. The provider may enforce narrower model limits.

- **Images.** Each call generates one image. `gpt-image` models always return base64. `dall-e-*` models are sent `response_format: b64_json` and accept only `size` and `quality`. A transparent background needs `png` or `webp`. The reply must contain exactly one canonical base64 PNG, JPEG or WebP image, which must match any requested format. `mime` comes from the decoded bytes. An image URL is never fetched. `revisedPrompt` is empty unless the model rewrote the prompt.
- **Speech.** The reply must have a 2xx status, a nonempty body and an `audio/*` or `application/octet-stream` content type. A JSON reply fails even with status 200. `mime` follows the requested format: `audio/mpeg`, `audio/ogg` (Ogg Opus), `audio/aac`, `audio/flac`, `audio/wav` or `audio/pcm`. PCM is raw 24 kHz, 16-bit signed little-endian mono.
- **Transcription.** `format` is one of `flac`, `m4a`, `mp3`, `mp4`, `mpeg`, `mpga`, `ogg`, `wav` or `webm`. `audio` holds up to 16 MiB once decoded. Non-canonical base64, whitespace or an empty file fails before the request. The provider receives a multipart upload named `audio.FORMAT` with a random boundary. The upload carries `model`, any options that are set and `response_format=json`. It never receives an application path or a user-supplied file name. The call returns the `text` field.

Each media call has a 120-second limit. A shorter worker or request deadline still applies. Speech requires an audio or `application/octet-stream` content type. Transcripts containing a NUL character fail validation. Requests carry up to 16 MiB of audio plus form fields, and responses are limited to 16 MiB. That includes the base64 encoding of a generated image, so choose `jpeg` or `webp` with large or high-quality images. A non-2xx reply fails with `HTTP status N` and never echoes the provider's error body, which can repeat input. Treat generated media and transcripts as untrusted. Store or serve them with the returned MIME type. These calls are synchronous, so long work belongs in a job with a suitable timeout.

## Test doubles

[testing.vel](../starter/testing.vel) enables request-local or command-local fakes only with `VELA_ENV=testing`. The built-in isolated web test runner selects this environment. Choose a service by name with `testing.fake(kind)`. Supported names are `queue`, `workflow`, `event`, `notification`, `mail`, `http` and `ai`. Restore one with `testing.restore(kind)`. Queue dispatch, workflow starts, event emission and outgoing message calls are recorded instead of persisted while faked. Use `testing.recorded(kind, name)` to read JSON records with name, target and payload. An empty name selects all calls. Use only synthetic payloads. The AI fake covers all six providers and needs no base or key. In production, fakes are refused. For a provider-specific reply, use `testing.serviceReply("ai", "POST", path, status, body)` with the exact path, such as `/messages`, `/models/demo-1:generateContent` or `/models/demo-1:embedContent`. `openai`, `groq`, `mistral` and `deepseek` share `/chat/completions`, so their replies are consumed in call order. Each recorded payload includes the model. A faked stream reply is an event-stream body and must still end with the provider's completion marker. Media fakes use `/images/generations`, `/audio/speech` and `/audio/transcriptions`. A faked speech reply's UTF-8 text stands in for the audio bytes and is returned as base64. A recorded transcription lists its fields and the upload's name, type and size, never the audio.

```vela
testing.fake("queue")?
services.enqueue(database, "notify", "{}")?
testing.assertCount("queue", "notify", 1)?
testing.preventStrayRequests()?
testing.reply("GET", "/version", 200, "test")?
version = httpClient.requireSuccess(httpClient.get("/version")?)?
testing.answer("synthetic answer")?
answer = ai.prompt("demo", "test")?
```

`preventStrayRequests` resets the HTTP and AI fakes together. Replies are consumed in order for each method and path. An unexpected or exhausted request fails without a network fallback. `testing.embedding("[1,2]")` queues a synthetic embedding. For a tool loop, queue `testing.toolCalls(callsJson)?` with a Chat Completions function-call array, then `testing.answer("done")?`. Inspect the outgoing conversation in `testing.recorded("ai", "POST")?`. Fakes hold up to 256 calls and 256 responses per kind.

## Local verification

From the repository root, run `python3 -B -m unittest discover -s packages/vela-web -p 'test_services*.py'`. The tests use disposable databases, synthetic credentials and loopback TLS fixtures. Set `VELA_TEST_REDIS_SERVER` to a trusted TLS-enabled `redis-server` executable to include the disposable Redis tests, including cross-volume workers, concurrent schedulers and recovery from an append-only log. Run `python3 -B packages/vela-web/test_mail_http.py` for the Resend and Postmark adapters, reply validation and failover against loopback TLS endpoints. No real mailbox, SMS, Slack, mail provider or AI account is needed.
