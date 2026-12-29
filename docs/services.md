# Jobs, workflows, messages and clients

[services.vel](../starter/services.vel) exposes the application's queue, outbox, inbox and cache. Use `?` in a function returning `Result` or inspect `.ok` in a controller. The migration command also prepares the framework's `_vx_` tables. These live in `storage/app.sqlite3` even if an application model uses a different database. Use persistent local storage on each host. Multiple processes on that host may share it. The default worker uses SQLite. For workers on different hosts, configure [Redis](#workers-on-different-hosts) or [Amazon SQS](#amazon-sqs).

## Verify local providers

Use `./vela web providers:verify` from a Vela source checkout to run compiled Vela programs against local services. Each check creates a fresh workspace, test credentials, private TLS trust and synthetic records. Mail stays in Mailpit. The storage and queue checks use compatible servers on loopback. No hosted account is needed.

Install the tools in the linked guides and export their absolute paths. The command runs all five checks by default. To run a subset, pass the names in the order you want.

```sh
./vela web providers:verify search mail
./vela web providers:verify
```

| Name | Local service and setup | What the check exercises |
| --- | --- | --- |
| `ai` | [llama.cpp and local models](../integrations/ai.md) | Text generation, streaming, structured output, embeddings and SQLite retrieval |
| `search` | [Meilisearch](../integrations/search.md) | Scoped indexing and search keys, async tasks, pagination, updates and deletion |
| `storage` | [RustFS](../integrations/storage.md) | Signed S3 requests, multipart transfer, range reads and object operations |
| `mail` | [Mailpit](../integrations/mail.md) | Authenticated SMTP over TLS, MIME, attachments, retries and delivery records |
| `sqs` | [ElasticMQ, Java, Caddy and boto3](../integrations/sqs.md) | SDK interoperability, redelivery, FIFO deduplication and dead-letter handling |

The command prints one JSON object. Each provider has a `status` and either a check count or a setup or execution error. A missing prerequisite or failed check produces a nonzero exit code. Use the individual scripts for a detailed report. Run this command separately from the standard test suite. It is available in the source checkout only.

The local suite checks real processes and protocol behavior. Hosted IAM policies, quotas, DNS, sending domains and delivery to outside recipients need verification in the deployment environment.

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

## Job batches and chains

Use [batches.vel](../starter/batches.vel) when a group of jobs needs one progress record. Choose a **chain** when the second job must wait for the first one to succeed. Use a **parallel batch** for independent jobs. Use a [workflow](#durable-workflows) when a later step needs a result from an earlier step.

This example runs two jobs already registered in the starter. Each job has a handler name and a text payload. Here the payload is itself a JSON document.

```sh
plan='[{"name":"notify","payload":"{\"recipient\":\"ana\",\"message\":\"First update\"}"},{"name":"notify","payload":"{\"recipient\":\"ana\",\"message\":\"Second update\"}"}]'
./vela web batch:start "$app" digest-42 "$plan" --chain
./vela web queue:work "$app" --concurrency 2
./vela web batch:status "$app" digest-42
./vela web notifications:list "$app" ana
```

The status contains `state`, `total`, `pending`, `completed`, `failed` and `cancelled`. It omits payloads. The same key and identical plan acknowledge a duplicate submission, including after a worker restart. Use a fresh key for a new run.

```vela
import batches

fn sendDigest(database: string, key: string, plan: string) -> Result {
    batches.dispatch(database, key, plan, false)?
    batches.after(database, key, "done", "digestReady")?
    return batches.status(database, key)
}
```

Register `digestReady` in [jobs.run](../starter/jobs.vel). It receives the batch key as text. A hook queues a separate job once per batch, event and handler. The events are `done`, `failed` and `cancelled`. Registering a hook when its event already matches the current state also queues it. Like other queued jobs, hook deliveries may repeat after a crash.

| Operation | Behavior |
| --- | --- |
| `batch:start APP KEY PLAN` | Dispatch in parallel. An exhausted job stops new reservations for the batch. Already leased jobs may finish. |
| `--allow-failures` | Let other jobs finish before marking the batch failed. Pass `true` as the last argument to `batches.dispatch`. |
| `--chain` | Use `batches.chain(database, key, plan)`. Earlier jobs keep their place through backoff and retries. |
| `batch:add APP KEY TOKEN PLAN` | Append to a running batch. A nonempty token identifies one addition. Reusing the token with a different plan fails. |
| `batch:after APP KEY EVENT HANDLER` | Register a handler for a batch event. |
| `batch:retry APP KEY` | Reset exhausted jobs and resume blocked work. Completed jobs stay complete. |
| `batch:cancel APP KEY` | Cancel pending jobs and invalidate their leases. Committed effects remain. |
| `batch:forget APP KEY` | Delete a terminal batch, releasing its key. Pending members or outstanding hook jobs keep the key reserved. |
| `batch:prune APP --hours 24` | Remove completed and cancelled batches older than the retention period. Keep retryable failures and batches with outstanding hooks. |

Use `batches.add`, `status`, `retry`, `cancel` and `forget` from Vela with the same argument order, replacing the app path with the database path. Use the batch commands to retry and cancel members. For a failed hook, use `queue:retry` or `queue:cancel` on its individual job ID before removing the batch. `queue:stats` counts waiting chain members as blocked.

Both SQLite and Redis support batches. Run `web migrate` after upgrading existing local storage. For Redis, reinstall the queue functions with `queue:install` on all primaries before starting producers and workers. Amazon SQS supports individual jobs. Each plan is a nonempty JSON array of at most 1 MiB. SQLite accepts 1,000 jobs per submission and 100,000 per batch. Redis caps the entire batch at 256 jobs and 32 hooks to bound each atomic operation. Each job accepts a required `name`, a text `payload` up to 16 KiB, `tries` from 1 to 100 and `timeout` from 1 to 3,600 seconds. The defaults are an empty payload, three attempts and 30 seconds.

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

Each queue's eight base keys share the hash tag `{namespace:queue}`. [Stale cache entries and their counters](#stale-while-revalidate-request-memos-and-counters) and [Slack action receipts](#slack-interactions) use the same tag so one Redis function can update an entry and enqueue work atomically. Spread independent queues across slots by choosing different names. Direct `services.redisPut` entries, coordination locks and counters, and broadcast streams route by their own keys. The CLI and native host follow at most four [Redis Cluster redirects](https://redis.io/docs/latest/operate/oss_and_stack/reference/cluster-spec/) for the expected slot and configured nodes. Grant `ASKING` to runtime users for live slot moves. Workers can remember a moved slot. An `ASK` applies to one command on one connection.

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

Use `services.enqueue` for immediate jobs. Standard queues also accept `services.delayed` or `--delay` up to 900 seconds by default. For longer waits, enable [local scheduling](#schedule-long-sqs-delays). For a queue ending in `.fifo`, set `VELA_SQS_GROUP_ID`. Use `services.unique` or `--unique` to supply a [FIFO deduplication ID](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SendMessage.html). The group and ID each allow 1–128 ASCII letters, digits, dots, underscores, colons or hyphens. A regular enqueue generates a new ID. FIFO deduplication lasts five minutes. FIFO queues reject per-message delay.

The worker checks the redrive policy before consuming jobs. It sets visibility to the handler timeout plus 30 seconds before running the registered handler. Success deletes that receipt. Failure sets visibility to the retry delay. A crash or uncertain acknowledgement leaves AWS to determine redelivery. Queue statistics are approximate. Use a shared idempotency store for effects across hosts.

SQS supports `queue:push`, `queue:work`, `queue:stats`, bulk submission and dead-letter recovery. It rejects per-job `--tries`, debounce, tracked batches, workflows, schedules, events and flags. Use SIGTERM to drain a worker.

### Sending several SQS jobs

Use `queue:push-many` to submit one to ten independent jobs in a single [SendMessageBatch](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SendMessageBatch.html) request. Each entry takes a required `name`, optional text `payload`, `timeout` in seconds and either a standard-queue `delay` or FIFO `unique` key. Supply a distinct FIFO key per entry. The CLI validates the entire list before sending.

```sh
jobs='[{"name":"notify","payload":"{\"recipient\":\"ana\",\"message\":\"Ready\"}"},{"name":"notify","payload":"{\"recipient\":\"lee\",\"message\":\"Ready\"}","delay":60}]'
./vela web queue:push-many "$app" "$jobs"
```

The result maps zero-based input indexes to message IDs under `sent` and lists rejected indexes under `failed`. A partial failure exits with an error after printing the result. Retry only the rejected jobs. If the reply is missing or incomplete, check what the downstream handler already processed before sending again.

### Schedule long SQS delays

For a standard queue, set `VELA_SQS_LONG_DELAYS=1` on producers and workers and run `web migrate` on each host. Delays of 901 to 31,536,000 seconds use a [local SQLite outbox](../service/sqs_delays.py). Shorter delays still go directly to SQS. An array passed to `queue:push-many` must use one delivery method throughout. The outbox stores the entire long-delay array in one transaction. Workers submit each job separately when due.

Keep the storage volume persistent and run `queue:work --watch` on every producer host with permission to send and receive. Each submission counts against the worker limit. The outbox only releases jobs for the original queue URL. Changing the URL or disabling the setting leaves pending rows in place. A successful call to `services.delayed` for a long delay confirms local storage. SQS assigns a message ID later.

```sh
export VELA_SQS_LONG_DELAYS=1
./vela web queue:push "$app" notify '{"recipient":"ana","message":"Follow up"}' --delay 7200
./vela web queue:scheduled "$app"
```

The list shows up to 100 local IDs, job names, due times and claim times. Cancel a pending job with `queue:unschedule APP ID`. A crash or an unconfirmed send leaves the claim in place to prevent an automatic duplicate. Check delivery before resolving it. After five minutes use `queue:resolve APP ID --accepted` to remove a confirmed submission or `--retry` to allow a new attempt after confirming non-delivery. Keep handlers idempotent. Standard SQS itself can deliver a message more than once.

### Recovering failed SQS jobs

After correcting a failing handler, use [dead-letter redrive](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_StartMessageMoveTask.html) to move messages back to the configured queue. The command operates on the **entire dead-letter queue**. It requires a dedicated dead-letter queue of the same type, in the same AWS account and region. Grant the operator permission to read the redrive policy, list source queues, manage move tasks and send and receive the affected messages.

```sh
./vela web queue:redrive-status "$app"
./vela web queue:redrive "$app" --rate 10
./vela web queue:redrive-status "$app"
```

The rate ranges from 1 to 500 messages per second and defaults to 10. Status reports up to ten recent moves for this destination. Use `queue:redrive-cancel APP` to request cancellation of a running move. Already moved messages can still run. Keep an application operation ID in the payload to deduplicate side effects across redrives.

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

### Workflow inbox

A workflow can receive a named signal before it reaches its wait step. For a SQLite or [Redis run](workflow-inbox.md), inspect pending signals with `workflow.inbox(database, key)?`, read an individual payload with `workflow.entry(database, key, signal)?`, or inspect a wait with `workflow.suspension(database, key)?`. Use `workflow.withdraw` to remove an early signal before it wakes the run. [The inbox tests](../test_workflow_inbox.py) cover delivery and consumption.

[workflowInbox.vel](../starter/workflowInbox.vel) signs a local GET link with a fixed signal, payload and lifetime. Register a GET route for the same path and return `workflowInbox.respond(request)` in its handler.

```vela
link = workflowInbox.link(database, "/resume", "order-7", "opened", "yes", 3600)?
```

The payload is visible in the URL. Anyone with the link can deliver the signal, including a mail scanner prefetching the page. A withdrawn signal can be submitted again before expiry. Use an authenticated confirmation and a separate POST for decisions that require explicit user intent.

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

A new interval schedule is due immediately. Run `schedule:run` periodically or keep `schedule:work` running. A tick enqueues due work and advances the clock atomically. Missed intervals and pending occurrences coalesce. Each handler has one interval in seconds. Updating it preserves its next execution time. Vela exposes `services.schedule(database, name, payload, seconds)` and `services.unschedule(database, name)`.

[Events](../starter/events.vel) map names to queued handlers. Use `events.listen(database, event, job)`, `events.emit(database, event, payload)` and `events.forget(database, event, job)`. One operation queues all listeners in the selected store. Redis accepts up to 256 registered event and handler pairs per queue. The equivalent CLI commands are `event:listen`, `event:emit`, `event:forget` and `event:list`.

[Feature flags](../starter/features.vel) support JSON values and scoped overrides. Define one with `features.define(database, name, scope, value, percent)`. An empty scope is global. `features.value(database, name, scope)` selects an explicit override first and returns JSON `false` for missing or excluded subjects. A stable hash of name and scope assigns rollout buckets from 0 to 99. `features.enabled` checks for boolean true and returns false on lookup failure. Use a stable authenticated ID for scope. Keep access control separate. `features.forget(database, name, scope)`, `flag:forget APP NAME --scope ID` and `flag:list APP` manage overrides.

### Calendar jobs

To send a weekday notice at 09:00 in the Azores, use a named calendar job with SQLite or Redis. The task name is separate from the handler name, so one handler can have several schedules.

```sh
./vela web schedule:at "$app" morning notify '{"recipient":"ana","message":"Good morning"}' 09:00 --timezone Atlantic/Azores --days 12345
./vela web schedule:list "$app"
./vela web schedule:work "$app"
```

Run `queue:work` in a separate process to consume the jobs. Remove this schedule with `schedule:remove-at APP morning`. Times use a 24-hour clock. The default zone is UTC. ISO weekday 1 is Monday and 7 is Sunday. Add `--day-of-month 1` for the first day of a month. When you select both a month day and weekdays, both must match.

```vela
import schedule

fn morning(database: string, message: string) -> Result {
    return schedule.weekdays(database, "morning", "notify", message, "09:00", "Atlantic/Azores")
}
```

Use `schedule.daily` with the same arguments. For `schedule.weekly` or `schedule.monthly`, append a weekday or a day of the month. `schedule.at` accepts both the weekday string and the month day, with zero meaning any month day. `schedule.remove(database, task)` removes one calendar entry.

Install matching time zone data on the registering host and scheduler. If the scheduler cannot resolve a zone, it reports and skips that zone while the other jobs continue. The scheduler checks the current local minute. A missing hour in spring or a day absent from a short month is skipped. A repeated hour in autumn fires once. A stopped scheduler does not replay past calendar times. Pending occurrences coalesce, and editing a schedule preserves its last local firing date. [The calendar tests](../test_calendar_jobs.py) cover both clock changes.

For Redis, run `queue:install` after upgrading and use identical namespace and queue settings on each scheduler. Each queue supports 256 calendar tasks with keys up to 160 UTF-8 bytes. The scheduler converts Redis server time to each configured zone. Redis rejects a sample from an earlier minute before writing anything. A single function advances the local firing dates and enqueues the due jobs, even when several schedulers poll simultaneously. An active reservation or retry keeps its task key occupied. The [distributed tests](../test_services_distributed.py) cover concurrent schedulers, retries and Redis Cluster routing.

### Debounce event listeners

Use [events.vel](../starter/events.vel) to delay delivery or collapse repeated changes into one queued job. This example queues a single reindex operation for repeated edits to a post.

```vela
events.debounce(database, "post.edited", "reindex", 30)?
events.dispatch(database, "post.edited", payload, "post-" + id, 0)?
```

A new event replaces the pending payload and restarts the delay. A running job keeps its existing payload. Choose keys that identify the edited resource. `events.emitLater(database, "order.paid", payload, 600)?` delays every listener by ten minutes. For an atomic group, stage entries with `events.stage` and submit them with `events.commit`. Use `events.fakeOnly` to record selected events while the others still reach their listeners.

Delayed, keyed and grouped dispatch work on SQLite and Redis. Reinstall Redis functions with `queue:install` before using them. A Redis group accepts up to 256 events and 1 MiB of encoded input. The worker validates the whole group before inserting at most 1,024 jobs with at most 4 MiB of total payload. See the [event tests](../test_event_listeners.py) for retries, staged writes and test doubles.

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

### Redis data structures

Use the [Redis module](../starter/redis.vel) to store hashes, ordered lists, sets and ranked sets. Configure the Redis connection above and set `VELA_REDIS_NAMESPACE` for your application and environment. These commands work independently of the queue driver. They do not require `queue:install`.

```vela
import redis

fn record(book: string, author: string) -> Result {
    redis.hset("library", "authors", book, author)?
    redis.rpush("library", "recent", book)?
    redis.sadd("library", "catalog", book)?
    redis.zadd("library", "ratings", 90, book)?
    return redis.zrange("library", "ratings", 0, -1)
}
```

The first argument selects a scope. Both the namespace and scope accept 1 to 64 ASCII letters, digits, dots, underscores or hyphens. Vela stores keys under `vela:data:{namespace:scope}:`. Keys in one scope share a Redis Cluster slot, separate from the direct cache and queue key names.

| Structure | Vela helpers |
| --- | --- |
| Hash | `hset`, `hget`, `hdel`, `hgetall` |
| List | `lpush`, `rpush`, `lpop`, `rpop`, `lrange` |
| Set | `sadd`, `srem`, `sismember`, `smembers` |
| Sorted set | `zadd`, `zrem`, `zscore`, `zrange` |
| Expiration and removal | `expire` in seconds, `forget` |

Ranges include both endpoints. Use `-1` for the last item. Collections return JSON arrays. `hgetall` alternates field names and values. A missing single value returns a failed result, while an empty string is a hit.

Use `redis.pipeline` to send several commands together. Use `redis.transaction` for a [MULTI/EXEC transaction](https://redis.io/docs/latest/develop/using-commands/transactions/) that prevents other clients from interleaving their commands. Both calls take a JSON array of command rows and return one JSON array in submission order. A missing value appears as `null`. Each argument must be a string, including numbers. Use `json.quote` when constructing a plan from user data.

```vela
import redis

fn recordVisit() -> Result {
    plan = "[[\"HINCRBY\",\"visits\",\"today\",\"1\"],[\"EXPIRE\",\"visits\",\"86400\"]]"
    return redis.transaction("library", plan)
}
```

The [command list](../native/services_redis_data.m) covers single-key and [scoped multi-key operations](redis-data.md). Use standalone Redis for blocking pops and Pub/Sub. Each plan contains 1 to 64 commands. Keys accept 1 to 1024 UTF-8 bytes. Arguments cannot contain embedded NULs. Requests and replies are each limited to 1 MiB. The reply parser accepts up to 4096 elements including nested arrays. Keep full-collection reads small.

Vela validates every command before sending. The host writes the batch before reading data replies. Authentication happens first. Cluster connections also use a read-only `EXISTS` probe to locate the slot. A moving slot can reject the batch before dispatch. After dispatch, command errors, oversized replies and connection failures can leave some writes applied, even inside a transaction. The client never automatically replays a dispatched batch. Check application state before retrying. The [integration tests](../test_redis_data.py) cover these cases with isolated Redis and TLS fixtures.

### Stale while revalidate, request memos and counters

[`cache`](../starter/cache.vel) supplies stale reads, request memos and signed counters. By default SQLite creates cache tables on first use. With `VELA_QUEUE_DRIVER=redis`, entries and counters are shared across hosts in the same namespace and queue. Reinstall the queue functions with `queue:install` when upgrading. Existing SQLite entries stay local. `cache:clear` empties only the local tables. Use `cache.forget` and `cache.resetCounter` for individual shared keys.

Keys are 1 to 1024 bytes. Redis values accept up to 1 MiB of text without embedded NULs. Fresh windows range from one second to 365 days, and stale windows from zero to 365 days. The entries are separate from `services.put` and `services.redisPut`. Coordination counters and locks are independent.

`cache.flexible` works with SQLite and Redis. Fresh and stale hits return immediately. The first stale reader claims a refresh lease and queues one job. With Redis, a single function claims the lease and enqueues the handler on the same cluster slot. Run `queue:work` on a host that can load the source data. The handler must be one your job runner already dispatches, and it calls `cache.revalidate`. On a miss or after the stale window, `load` runs in the current request and the first insert wins, as with `remember`.

```vela
fn report(database: string) -> Result {
    return cache.flexible(database, "report", 60, 600, "cacheRefresh", fn[database](key) {
        return buildReport(database)
    })
}

// In the job runner
if name == "cacheRefresh" {
    return cache.revalidate(database, payload, fn[database](key) { return buildReport(database) })
}
```

`revalidate` stores only while its lease is current. It returns `false` if the lease or stale window has expired, another writer stored a value or a newer reader claimed the entry. A failed load keeps the lease, so a queue retry can still store. The value stays stale until then, and the lease lapses after 300 seconds so that another reader can queue a new attempt. A failed local enqueue releases the lease. A lost Redis reply may follow a successful enqueue, so check the queue before attempting manual recovery.

Without a queue, use `cache.lookup(database, key, leaseSeconds)` directly. It returns an `Entry` with `value`, `fresh` and `lease`, or `cache miss`. Exactly one concurrent reader of a stale entry receives a non-empty lease. That caller computes the value and calls `cache.refresh(database, key, lease, value, fresh, stale)`, or `cache.release` to give the lease up. Other readers serve the stale value. `cache.store` writes unconditionally and clears any lease. `cache.forget` removes an entry.

`cache.memo(mut seen, mut values, key, load)` reuses successful loads within one request. Create `seen = dict()` and `values = stringVector()` in the handler and pass them to each call. They end with the request, so nothing is shared across requests or workers. Failures are not memoized. `cache.memoPut` overwrites an entry and `cache.memoForget` drops it after a write. Past 4096 entries, further loads run uncached.

`cache.increment(database, key, by, ttl)` atomically adds an `i64` and returns the new total. The first increment opens the TTL window and later increments keep its deadline. After expiry the next increment starts again from `by`. `cache.decrement`, `cache.counter` (zero when absent or expired) and `cache.resetCounter` complete the set. A result outside the `i64` range fails with `cache counter overflow` and leaves the counter unchanged. The [tests](../test_cache_helpers.py) compile a synthetic app and cover expiry, concurrent leases and increments, queued refreshes and request isolation.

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
| `slack` | Choose an incoming webhook or a bot with one configured channel. Keep the webhook URL and bot token secret. |
| `sms` | Set `VELA_SMS_URL` to a full HTTPS endpoint, `VELA_SMS_FROM` and `VELA_SMS_TOKEN`. Default requests use a bearer token and JSON fields `from`, `to`, `body`. Setting `VELA_SMS_ACCOUNT` selects Basic authentication and form fields `From`, `To`, `Body` for a Twilio-compatible Messages endpoint. Use international numbers with a leading plus. Set `VELA_SMS_PROVIDER=telnyx` to use Telnyx instead, described below. |

### Slack notifications

Use `services.slack(database, "Payment received")?` for a single text message.
For [Block Kit](https://docs.slack.dev/reference/block-kit/blocks/), import
`slack` and give the message a useful fallback for notifications and assistive
readers.

```vela
import slack

fn payment(database: string, operation: string) -> Result {
    m = slack.message("Invoice 42 paid, total €30")
    m = slack.header(m, "Payment received")
    m = slack.section(m, "The receipt is available.")
    items = stringVector()
    push(mut items, "Invoice 42")
    push(mut items, "Total €30")
    m = slack.fields(m, items)
    m = slack.divider(m)
    m = slack.context(m, "Billing")
    return slack.queueOnce(database, m, operation)
}
```

Use a stable operation key such as `billing:42:paid` for retries. The first
outbox row with that key wins while it exists. Use `slack.queue(database, m)?`
for a new message each time. The `notification` fake records the envelope under
`slack` without writing it. The worker validates the versioned `slack.v1`
envelope again before sending. Existing `slack` rows remain plain text, even
when they contain JSON.

Vela checks UTF-8 bytes. Allow up to 4,000 for the fallback, 150 per header,
3,000 per section or context and 2,000 per field, with 1–10 fields per group.
Each message allows up to 50 blocks and a 256 KiB encoded envelope. The builders
use plain text. Link and media previews are disabled.

Configure one transport in the worker environment. The default
`VELA_SLACK_PROVIDER=webhook` reads `VELA_SLACK_WEBHOOK`, an HTTPS incoming
webhook for the intended destination. To use
[chat.postMessage](https://docs.slack.dev/reference/methods/chat.postMessage/),
set `VELA_SLACK_PROVIDER=bot`, supply `VELA_SLACK_BOT_TOKEN` through the worker's
secret store and set `VELA_SLACK_CHANNEL` to an accessible conversation ID
starting with C, G or D. Grant the bot `chat:write` and invite it to the channel.
The bot uses `https://slack.com/api/chat.postMessage` unless the operator
sets `VELA_SLACK_BOT_URL` to a trusted HTTPS endpoint. `VELA_NOTIFY_CA` selects
a certificate authority file for either mode. A queued message cannot override
the destination or token.

Run `./vela web mail:work APP --channel slack` when ready to deliver. Webhooks
accept a successful HTTP status. Bot delivery also requires an affirmative
response with the configured channel and a message timestamp. Rate limits and
connection setup failures use the outbox's bounded retry policy. Reconcile
ambiguous responses with Slack before using `mail:retry --confirmed`.
The operation key deduplicates local writes. Slack may receive a duplicate if
you retry a message it already accepted.

### Slack layouts and threads

Use an [actions block](https://docs.slack.dev/reference/block-kit/blocks/actions-block/)
to put up to 25 buttons and menus side by side. Slack wraps a row when space
runs out. Give each control in the row a distinct action ID. The existing
`slack.button` and menu shortcuts still create one block per control.

This example prints the outbox envelope locally.

```vela
import slack

fn review() -> slack.Message {
    m = slack.message("Invoice 42 needs review")
    icon = slack.imageElement("https://example.test/receipt.png", "Receipt")
    m = slack.accessory(m, "Invoice 42 totals €30", icon)
    m = slack.image(m, "https://example.test/chart.png", "Monthly total €30")
    view = slack.linkButton("view", "View invoice", "https://example.test/invoices/42")
    refund = slack.actionButton("refund", "Refund", "42")
    controls = slack.row()
    controls = slack.append(controls, slack.primary(view))
    controls = slack.append(controls, slack.confirm(slack.danger(refund), "Refund €30?"))
    controls = slack.append(controls, slack.usersMenu("assign", "Assign"))
    return slack.actions(m, controls)
}

fn main() {
    print(slack.envelope(review())?)
}
```

`slack.accessory(m, text, element)` pairs a section with one button, menu
or image. Build menus with `selectMenu`, `overflowMenu`, `usersMenu` or
`conversationsMenu` using the same arguments as the corresponding shortcut
after the message. Give images 1–2,000 bytes of alternative text. Buttons
accept `primary`, `danger` and a `confirm` prompt of 1–300 bytes. Confirmation
is a user interface safeguard. Always authorize the action in your handler.

Use trusted public HTTPS URLs of 12–3,000 bytes for images and links. Supply
a lowercase DNS host with at least two labels, no user information or port,
and a slash before any path, query or fragment. Percent-encode spaces and
non-ASCII bytes. Vela sends these URLs to Slack without fetching them.
Keep tokens and private links out of the message. The builders reject Slack
webhook hosts. The worker validates the stored envelope again before delivery.

A [link button](https://docs.slack.dev/reference/block-kit/block-elements/button-element/)
can also trigger a signed callback. After checking the app, team and channel,
acknowledge `a.kind == "link"` with an empty HTTP 200. Its `value` is empty.
Links cannot dispatch an action job or use the response helpers.

For a [thread reply](https://docs.slack.dev/reference/methods/chat.postMessage/),
call `slack.queueThread(database, review(), parentTimestamp, false)?`.
Use the parent message’s `ts` as a string such as `"1234567890.000123"`.
To deduplicate local writes, append an operation ID as the last argument to
`slack.queueThreadOnce`. Both bots and incoming webhooks support threads.
Set the broadcast flag to `true` only with a bot to also show the reply in
the channel. A webhook worker rejects a broadcast before making a request.
The [loopback tests](../test_slack_bot.py) exercise both delivery paths.

### Slack interactions

To keep a record ID separate from a menu selection or a button value, use [bound Slack controls](slack-controls.md). They support signed requests with up to 25 actions and check every selection before queuing jobs. For one action with a reply, use the handler below.

Add a [button or menu](https://laravel.com/rust/docs/slack#buttons-and-menus)
to a [Slack notification](#slack-notifications). The action ID identifies
the operation. Put a public record ID in the value.
Anyone who can see the message can click it.

```vela
import slack
import web

fn requestReview(database: string) -> Result {
    m = slack.message("Invoice 42 needs review")
    m = slack.section(m, "Invoice 42 needs review")
    m = slack.button(m, "review", "Review invoice", "42")
    return slack.queueOnce(database, m, "billing:42:review")
}

fn receive(request: web.Request) -> web.Response {
    found = slack.interaction()
    if !found.ok { return web.error(403, "Invalid interaction") }
    a = found.value
    if a.app != "A10" || a.team != "T10" || a.channel != "C12" ||
        a.action != "review" || a.kind != "button" {
        return web.error(403, "Not allowed")
    }
    queued = slack.queueAction(request.database, a, "reviewInvoice")
    if !queued.ok { return web.error(503, "Queue unavailable") }
    return web.html(200, "")
}
```

Replace the example IDs with the Slack app, workspace and conversation IDs
you trust. Register a POST route such as `/api/slack/interactions` that calls
`receive` in the starter's `dispatch`. Set its public HTTPS URL under
**Interactivity & Shortcuts** in the Slack app and turn off Socket Mode.
Provide `VELA_SLACK_SIGNING_SECRET` from **Basic Information** to the HTTP
worker (16–256 printable ASCII bytes without spaces). Keep the bot token or
webhook URL in the delivery worker. The starter provides no default callback
route or signing secret.

`slack.interaction()` checks the [Slack request signature](https://docs.slack.dev/authentication/verifying-requests-from-slack/)
over the exact URL-encoded POST bytes and accepts timestamps within five
minutes of the server clock. Keep the clock synchronized. Send one `payload`
form field containing a `block_actions` object with one action. The 16 KiB
form limit includes percent encoding and Slack's copy of the message. Keep
interactive messages small. Malformed, unsigned and stale requests fail.

Each shortcut below adds one actions block. Action IDs accept 1–255 ASCII letters,
digits, periods, underscores or hyphens. Limits below count UTF-8 bytes.

| Builder | Control and returned `value` |
| --- | --- |
| `slack.button(m, id, label, value)` | Button with a label up to 75 bytes and a value up to 2,000 |
| `slack.select(m, id, placeholder, labels, values)` | Static menu with 1–100 options. Returns the selected option's value |
| `slack.overflow(m, id, labels, values)` | Overflow menu with 1–5 options. Returns the selected option's value |
| `slack.usersSelect(m, id, placeholder)` | User picker. Returns the selected user ID |
| `slack.conversationsSelect(m, id, placeholder)` | Conversation picker. Returns the selected conversation ID |

Supply matching `stringVector` lists of labels (up to 75 bytes) and distinct
values (up to 150 bytes). Placeholders accept up to 150 bytes. Labels,
values and placeholders must be nonempty.

Slack expects an acknowledgment within three seconds. Queue the work before
returning an empty 200. Register the fixed `reviewInvoice` job in `jobs.run`
and start `./vela web queue:work APP --watch`. The job receives a JSON object
with string fields `app`, `team`, `channel`, `user`, `kind`, `action`, `value`
and `timestamp` (Slack's `action_ts`). The queue omits tokens, the response
URL and the original message. Map `team` and `user` to a local account, load
the record, then check current permissions before acting. Choose the job
name in application code. Treat selections as input.

`queueAction` accepts the same app, team, channel, user, action ID and
action timestamp only once per queue for 601 seconds. This covers the full
five-minute clock tolerance in both directions. A repeat gets the same
successful acknowledgment even after the job finishes or is cancelled.
Job delivery remains at-least-once, so make effects idempotent.

- **SQLite** is the default. The receipt and job commit together. The next
  submission clears expired receipts.
- **Redis 7+** shares receipts across HTTP hosts. Set `VELA_QUEUE_DRIVER=redis`
  and use the same [namespace and queue](#workers-on-different-hosts) for
  every producer and worker. Run `./vela web queue:install APP` after upgrading.
  One `FCALL` enqueues the job and stores a receipt with its own expiration.
  The runtime needs `GET` and `SET` on the receipt keys and `ZCARD` on the
  ready set in addition to the queue's write permissions. The Redis call
  has a two-second deadline. If the reply is lost, return an error so the
  same interaction can be retried against the same queue.
- **SQS** is unavailable for Slack actions. Standard queues have no send
  deduplication and the five-minute FIFO window is shorter than the receipt
  lifetime. Unsupported drivers and failed remote calls return errors
  without writing local jobs.

The queue fake records attempts without storing receipts.
[Loopback tests](../test_slack_actions.py) cover verification, menu choices,
replay, worker dispatch, SQLite rollback and remote errors. Set
`VELA_TEST_REDIS_SERVER` to a TLS-enabled Redis executable to include the
shared queue test. Use [Slack installations](slack-apps.md) for workspace OAuth and per-account delivery.

### Reply to a Slack action

For an immediate [response to a verified click](https://laravel.com/rust/docs/slack#replying-to-the-user),
enable `VELA_SLACK_RESPONSES=1` in the production HTTP worker. The default
is off. Call one of these helpers inside the signed callback, after checking
the app, team, channel, action and user's permissions.

| Call | Effect |
| --- | --- |
| `slack.reply(a, m)` | Send a private message visible to the person who clicked |
| `slack.update(a, m)` | Replace the original message, preserving its visibility |
| `slack.delete(a)` | Remove the original message |

Use `slack.message(text)` for plain text or add blocks with the same builders
as an outgoing notification. For example, after the application has checked
the interaction, it can privately direct a reviewer to their inbox.

```vela
import slack

fn reviewHint(a: slack.Interaction) -> Result {
    m = slack.message("Open your review inbox to see this invoice.")
    m = slack.section(m, "The invoice is in your review inbox.")
    return slack.reply(a, m)
}
```

Return an empty HTTP 200 to Slack within three seconds even when sending
a reply. Each helper checks that `a` still matches the active signed request.
The worker accepts only `https://hooks.slack.com/actions/` URLs with the
signed app or team ID, a numeric identifier and a token. It sends a verified
HTTPS POST with a two-second deadline. It sends no bot token or browser
credentials and follows no redirects. A 200 response containing `ok` confirms
the submission. On an unconfirmed outcome, check delivery before retrying.

The worker permits one network attempt per HTTP request. A new HTTP delivery
can repeat that attempt. The `queueAction` receipts cover queued jobs only.
Keep business effects idempotent and avoid long work in this callback.
The [Slack response URL](https://docs.slack.dev/interactivity/handling-user-interaction/)
is a credential. Never log the incoming form or raw body. The helper keeps
the destination out of `Interaction`, fakes, errors and job payloads. For
delayed replies, use a [queued Slack job](#reply-from-a-queued-slack-job).

With `testing.fake("notification")?`, inspect `slack.reply`, `slack.update`
or `slack.delete` using `testing.recorded`. The fake records the outgoing JSON
and an empty target. In `VELA_ENV=testing`, actual requests require explicit
opt-in, `VELA_SLACK_RESPONSE_TEST_PORT` and an absolute
`VELA_SLACK_RESPONSE_TEST_CA` path. The destination is always TLS loopback
on `127.0.0.1` in that mode. See the [response tests](../test_slack_responses.py).

### Reply from a queued Slack job

For slower work on SQLite or Redis, import `slackJobs`. In the [signed action
handler](#slack-interactions), after checking the installation, action and
user, replace the `slack.queueAction` call with
`slackJobs.queue(request.database, a, "reviewInvoice")`. Return an empty
HTTP 200 within three seconds after a successful handoff. Use one response
path per action. The existing `slack.queueAction` API never grants a reply.

Enable `VELA_SLACK_RESPONSES=1` and `VELA_SLACK_JOB_RESPONSES=1` in both the
HTTP and queue workers. They need the same SQLite database or [Redis queue](slack-apps.md#delayed-action-replies-across-hosts), an application
key (`VELA_APP_KEY`) and libsodium. Keep the signing secret in the HTTP
worker. Run `./vela web queue:work APP --watch` and register the fixed job
name in `jobs.run`. It receives the same eight action fields as
`queueAction`. In the job, check current permissions again and complete
the business operation idempotently before responding.

```vela
import slack
import slackJobs

fn reviewComplete(database: string) -> Result {
    return slackJobs.reply(database, slack.message("Your review was recorded."))
}
```

`slackJobs.reply` is private to the user who clicked. To change the original
message, choose `slackJobs.update(database, m)` or `slackJobs.delete(database)`.
The receipt, job and a separately encrypted response path commit together.
The path uses XChaCha20-Poly1305 with a dedicated key domain and is bound
to the job name, action data, storage scope, destination and expiry. SQLite also binds the job ID. The job
payload and command line never carry the response URL. Protect the worker
environment, storage and backups.

The grant expires 30 minutes after the earlier of the signed request time
and acceptance. A repeat within that window adds no job. Only the current
reservation can claim the response before its own deadline.
Cancellation, completion and exhausted attempts discard unused grants.
New submissions clear expired grants. A retry before the claim can still
reply. The worker commits the claim **before** the HTTPS POST. A crash or
an unconfirmed result can cost the reply. Job retries cannot send it again,
and cancellation after the claim cannot recall it.

SQS and queue, HTTP or notification fakes cannot issue or exercise
these grants. In testing, use the same explicit [TLS loopback
settings](#reply-to-a-slack-action) in both processes. See the [queued
response tests](../test_slack_jobs.py).

### Telnyx SMS

With `VELA_SMS_PROVIDER=telnyx` the SMS worker posts JSON fields `from`, `to` and `text` to `https://api.telnyx.com/v2/messages`, or to `VELA_TELNYX_URL`. Set `VELA_TELNYX_API_KEY` in the worker environment only and `VELA_SMS_FROM` to the sending number in international form. Optional `VELA_TELNYX_PROFILE` adds a messaging profile ID. Configuration is checked before any item is claimed, and a recipient that is not an international number or equals the sender fails without a request. Only a 2xx reply carrying a Telnyx message ID marks an item `sent`. A 429 retries. Other 4xx replies fail, except 408 and 409. A 5xx reply, a 2xx reply without an ID or a lost connection after submission leaves the item `uncertain`, because a resubmission could deliver a second message. The key never appears in the outbox, the worker output or an error.

TLS uses system trust or the `VELA_SMTP_CA`, `VELA_NOTIFY_CA`, `VELA_TELNYX_CA`, `VELA_RESEND_CA` and `VELA_POSTMARK_CA` PEM files. The HTTPS workers refuse redirects. An accepted submission confirms relay acceptance only. A timeout after submission or a crashed worker can leave an `uncertain` item. Reconcile with the provider before running `mail:retry APP ID --confirmed`. A confirmed rejection may retry automatically up to three attempts. Inspect `mail:list APP`, requeue a failed item with `mail:retry APP ID`, or submit a specific pending or failed email with `mail:send APP ID`.

Development account codes have state `local` and never leave the outbox. **Anyone with database or local CLI access can read development codes** using `mail:show APP ID`. Keep output out of logs. In production, body inspection is disabled. Production verification and recovery rows stay private across retries. The worker clears private bodies after acceptance or when it finds an expired item after 15 minutes. Protect the database, backups and worker environment.

For a release bundle, point every process at the same migrated storage. Run the following as separate supervised processes. Start only configured channels intended to contact providers.

```sh
./vela web queue:work "$bundle" --storage "$storage" --watch
./vela web schedule:work "$bundle" --storage "$storage"
./vela web mail:work "$bundle" --storage "$storage" --channel mail --watch
./vela web mail:work "$bundle" --storage "$storage" --channel slack --watch
./vela web mail:work "$bundle" --storage "$storage" --channel sms --watch
```

### Multi-channel notifications

[Notifications](../starter/notifications.vel) routes one notice to each selected destination. `Notice(key, channels, subject, message)` takes a comma list of distinct channels from `mail`, `sms`, `inbox` and `slack`. `Recipient(id, email, phone)` names the inbox owner. An empty email or phone skips that channel. `send` and `sendMany` count selected routes, including retries, duplicate operations and fakes. A missing destination contributes zero. `sendMany` takes parallel string vectors and rejects duplicate ids.

```vela
notice = notifications.Notice("invoice-42-paid", "mail,sms,inbox", "Invoice paid", "Invoice 42 is paid.")
person = notifications.Recipient(user, email, phone)
notifications.send(database, person, notice)?
```

Vela validates every recipient and writes the inbox and outbox rows in one SQLite transaction. If a write fails, all new rows roll back. Each external delivery happens separately. The inbox accepts 16 KiB, email 1 MiB, SMS 1,600 bytes and Slack 4,000 bytes. Use plain ASCII email addresses.

Use an event key such as `invoice-42-paid` for every retry. The first stored row for a key, recipient ID and channel wins while it exists. Slack sends one notice per event key to the configured destination. If tenants share a database, include the tenant in both the event key and recipient ID. Test fakes record attempts outside the transaction. [Notification tests](../test_notifications.py) cover concurrent retries, rollback and mixed fake and real channels.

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

**Bcc recipients never appear in a message header.** SMTP submits them only as envelope recipients. Resend, Postmark and SES receive them in their dedicated Bcc fields. `mail:list` shows the first To address only. In development, `mail:show` prints the entire envelope, including Bcc and attachments. Delivered envelopes stay in the outbox like plain bodies, so remove old rows according to your retention policy.

An SMTP relay can refuse some recipients and accept the others. The message is then `sent`, and the log records how many recipients were refused, without naming them. It is never resubmitted. If every recipient is refused, the item is retried only when all of the refusals were temporary 4xx replies.

### Transactional mail providers

The mail worker can submit plain-text and [full messages](#full-mail-messages) through [Resend](https://resend.com/docs/api-reference/emails/send-email), [Postmark](https://postmarkapp.com/developer/api/email-api) or [Amazon SES](https://docs.aws.amazon.com/ses/latest/APIReference-V2/API_SendEmail.html). Set `VELA_MAIL_PROVIDERS` to an ordered, comma-separated list of distinct names. Leaving it unset keeps the SMTP-only default. `VELA_MAIL_FROM` must be a sender verified with each provider. Inject credentials from a secret manager.

| Name | Request | Configuration |
| --- | --- | --- |
| `smtp` | Implicit TLS SMTP submission | As in the table above |
| `resend` | `POST` with a bearer key, the outbox envelope as `Idempotency-Key` and tag `vela_outbox` set to the outbox ID. Full messages add `cc`, `bcc`, `reply_to`, `html` and `attachments` with `content_type`. | `VELA_RESEND_KEY`, optional `VELA_RESEND_URL` (`https://api.resend.com/emails`), `VELA_RESEND_CA` |
| `postmark` | `POST` with `X-Postmark-Server-Token`, open and link tracking disabled and metadata `vela_outbox` set to the outbox ID. Full messages add `Cc`, `Bcc`, `ReplyTo`, `HtmlBody` and `Attachments`. | `VELA_POSTMARK_TOKEN`, optional `VELA_POSTMARK_URL` (`https://api.postmarkapp.com/email`), `VELA_POSTMARK_STREAM` (`outbound`), `VELA_POSTMARK_CA` |
| `ses` | [SES v2 SendEmail](https://docs.aws.amazon.com/ses/latest/APIReference-V2/API_SendEmail.html) with AWS Signature Version 4, UTF-8 plain or HTML content, attachments and an outbox ID tag named `vela_outbox` | `VELA_SES_REGION`, `VELA_SES_ACCESS_KEY`, `VELA_SES_SECRET_KEY`, optional `VELA_SES_SESSION_TOKEN` and `VELA_SES_CONFIGURATION_SET` |

```sh
export VELA_MAIL_FROM=app@example.test VELA_MAIL_PROVIDERS=resend,postmark
./vela web mail:work "$bundle" --storage "$storage" --channel mail --watch
```

The worker checks every listed provider's configuration before it claims a message. Credentials must be printable ASCII without spaces. Endpoints must be HTTPS without embedded credentials or a fragment. Error messages name the variable, never its value.

**Failover happens only before submission.** The worker tries compatible providers in order for every attempt. Resend templates require the Resend transport. It moves to the next one only when a DNS, TCP or TLS connection fails, or when an SMTP connection drops before the message is submitted. Once a request has been sent, its outcome is final for that attempt:

| Reply | State |
| --- | --- |
| 2xx with Resend `id` or Postmark `MessageID` and `ErrorCode` 0, or HTTP 200 with SES `MessageId` | `sent`. The log names the provider. |
| 429 | Retried later from the first provider, up to three attempts |
| Other 3xx or 4xx, such as 401, 422 or a redirect | `failed` |
| 408, 409, 5xx, a 2xx without a valid ID, a reply over 64 KiB, a timeout or a dropped connection | `uncertain` |

Resend reuses the stable outbox envelope as its idempotency key and returns its first reply to a repeated key for 24 hours. Postmark and SES have no idempotency key. Reconcile an `uncertain` item through the provider's activity log, using the outbox ID tag or metadata, before running `mail:retry APP ID --confirmed`. Providers keep message content under their own retention policies. Private verification and recovery codes leave the host once submitted, just as with SMTP.

For SES, grant `ses:SendEmail` for the verified sender in the selected region. The worker signs requests to `https://email.<region>.amazonaws.com/v2/email/outbound-emails` with the explicit SES credentials. Supply the session token with temporary credentials and restart the worker with fresh credentials before expiry. The worker does not discover instance roles or refresh credentials. It accepts SES delivery only on HTTP 200 with a valid `MessageId`. SES has no idempotency key. Reconcile uncertain submissions before retrying. Tests can use `VELA_SES_URL=https://127.0.0.1:PORT/v2/email/outbound-emails` and an optional `VELA_SES_CA` only with `VELA_ENV=testing`.

### Published Resend templates

Include `resend` in `VELA_MAIL_PROVIDERS`. Pass a published [Resend template](https://resend.com/docs/api-reference/emails/send-email) ID or alias and a JSON object of variables. Use `{}` when the template needs no variables. Set a subject and leave both bodies empty. The sender and subject override template defaults.

```vela
import mail

fn receipt(database: string) -> Result {
    m = mail.message("ana@example.test", "Invoice paid")
    return mail.queueTemplateOnce(database, m, "receipt", "{\"NAME\":\"Ana\",\"TOTAL\":17.5}", "receipt-42")
}
```

Use `mail.queueTemplate(database, m, id, variables)` for a new outbox row on each call. The `Once` form deduplicates by operation. Vela allows up to 128 distinct variable names of 1–50 ASCII letters, digits or underscores and rejects `FIRST_NAME`, `LAST_NAME`, `EMAIL` and `UNSUBSCRIBE_URL`. Values may be strings of up to 2,000 characters or decimal numbers between −9,007,199,254,740,991 and 9,007,199,254,740,991 without exponent notation. Template IDs use up to 128 ASCII letters, digits, underscores or hyphens. The outbox retains variables and attachments. Only Resend receives template rows. Without a configured Resend transport the worker marks the row failed. Connection failures retry through Resend without sending an empty body through a fallback provider.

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

The [Vela adapters](../starter/aiProviders.vel) support single-turn text prompts and streaming for eight allowlisted providers across three protocols. Configure only the HTTPS endpoints approved to receive your input. Include the API version prefix in the base URL. Each provider has its own base, key and optional private PEM root. Only the `ollama` key is optional. A provider never falls back to another provider's settings. For example, `groq` fails with `set VELA_GROQ_KEY` even when `VELA_AI_KEY` is present. In production, a CA setting must be an absolute path.

| Name | Operation | Base, key and optional trust root |
| --- | --- | --- |
| `openai` | OpenAI-compatible Chat Completions | `VELA_AI_BASE`, `VELA_AI_KEY`, `VELA_AI_CA` |
| `groq` | [Chat Completions](https://console.groq.com/docs/api-reference#chat-create) through the OpenAI protocol | `VELA_GROQ_BASE`, `VELA_GROQ_KEY`, `VELA_GROQ_CA` |
| `mistral` | [Chat Completions](https://docs.mistral.ai/api/#tag/chat) through the OpenAI protocol | `VELA_MISTRAL_BASE`, `VELA_MISTRAL_KEY`, `VELA_MISTRAL_CA` |
| `deepseek` | [Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion) through the OpenAI protocol. Reasoning content is never returned. | `VELA_DEEPSEEK_BASE`, `VELA_DEEPSEEK_KEY`, `VELA_DEEPSEEK_CA` |
| `xai` | [Chat Completions](https://docs.x.ai/docs/api-reference#chat-completions) through the OpenAI protocol. Reasoning content is never returned. | `VELA_XAI_BASE`, `VELA_XAI_KEY`, `VELA_XAI_CA` |
| `ollama` | [OpenAI-compatible Chat Completions](https://docs.ollama.com/api/openai-compatibility) behind an HTTPS proxy. Reasoning content is never returned. | `VELA_OLLAMA_BASE`, optional `VELA_OLLAMA_KEY`, `VELA_OLLAMA_CA` |
| `anthropic` | [Messages](https://platform.claude.com/docs/en/api/messages/create), version `2023-06-01`, 4,096 output token default | `VELA_ANTHROPIC_BASE`, `VELA_ANTHROPIC_KEY`, `VELA_ANTHROPIC_CA` |
| `gemini` | [generateContent, streamGenerateContent](https://ai.google.dev/api/generate-content) and [embedContent](https://ai.google.dev/api/embeddings) | `VELA_GEMINI_BASE`, `VELA_GEMINI_KEY`, `VELA_GEMINI_CA` |

**Ollama.** Ollama serves plain HTTP on `127.0.0.1:11434`, and the adapters send AI input only over HTTPS. Keep Ollama bound to loopback and put a local TLS reverse proxy in front of it, for example this Caddyfile.

```text
localhost:8443 {
    tls internal
    reverse_proxy 127.0.0.1:11434 {
        header_up Host localhost:11434
    }
}
```

Then set `VELA_OLLAMA_BASE=https://localhost:8443/v1` and point `VELA_OLLAMA_CA` at the proxy's root, a PEM file with one certificate. Caddy stores it as `pki/authorities/local/root.crt` in its data directory. The proxy certificate must name the host in the base URL. Without `VELA_OLLAMA_KEY`, requests carry no `Authorization` header. When it is set, the key travels as a bearer token, for example to a proxy that checks it or to a hosted Ollama endpoint. `VELA_AI_KEY` never substitutes for it.

For example, use `https://api.groq.com/openai/v1`, `https://api.mistral.ai/v1`, `https://api.deepseek.com/v1`, `https://api.x.ai/v1`, `https://api.anthropic.com/v1` or `https://generativelanguage.googleapis.com/v1beta`. Choose models available to your deployment. Pass the Gemini model ID without a `models/` prefix. Other model IDs, such as Groq's `openai/gpt-oss-20b` or Ollama's `llama3.2:3b`, travel only in the JSON body. The native client sends each key only to its own base, as a bearer token, `x-api-key` or `x-goog-api-key`. AI requests accept only a `Content-Type` header, so application code cannot attach another credential. Adapter errors name the setting or HTTP status, never a key or a provider error body. The following example accepts model IDs from trusted application code.

```vela
answer = ai.promptWith("anthropic", primaryModel, input)?
chain = "[{\"provider\":\"anthropic\",\"model\":" + json.quote(primaryModel) +
    "},{\"provider\":\"gemini\",\"model\":" + json.quote(backupModel) + "}]"
reply = ai.failover(chain, input)?
answeringProvider = json.getString(reply, "provider")?
answerText = json.getString(reply, "text")?
```

As in the [Laravel Rust provider guide](https://laravel.com/rust/docs/ai), the application chooses the order. The two calls above are independent examples. `failover` validates 1–4 provider and model pairs in up to 4 KiB of JSON before sending anything. It returns JSON fields `provider`, `model` and `text`. Each attempt has its own 30-second limit. Only HTTP 408, 429, 500, 502, 503, 504 and 529 advance to the next entry, plus 498 from `groq`, which reports that its flex tier is at capacity. A transport or configuration error, failed authentication, malformed response or incomplete generation stops the chain. Grant access to every fallback deliberately. Each attempted provider can receive the entire prompt and charge for it.

**Response controls.** `ai.promptUsing(provider, model, input, options)`, `ai.failoverUsing(chain, input, options)` and `ai.streamUsing(provider, model, input, options, callback)` accept a JSON object with optional `maxTokens` (1–65536) and `temperature`. Temperature must be a plain decimal with up to four fractional digits. The range is 0–2, or 0–1 for `anthropic`. Empty text keeps provider defaults. Unknown fields, exponents and out-of-range values fail before any request. `failoverUsing` checks the controls against every entry first. The adapters send `max_completion_tokens` to `openai`, `groq` and `xai`, `max_tokens` to `mistral`, `deepseek`, `ollama` and `anthropic`, and `generationConfig.maxOutputTokens` to `gemini`. A provider may enforce a narrower model limit.

```vela
answer = ai.promptUsing("groq", model, input, "{\"maxTokens\":256,\"temperature\":0.2}")?
```

```vela
ai.streamTo("gemini", model, input, fn[](piece) {
    print(piece)
    return success("")
})?
```

The callback receives visible text as it arrives. Returning a failed result closes the stream and passes the failure back to the caller. The reader checks provider completion markers and fails on premature EOF. OpenAI-protocol streams, including Groq, Mistral, DeepSeek, xAI and Ollama, must send a `stop` finish reason followed by `[DONE]`. A usage-only event may come between them. An `error` event, another finish reason or a missing marker fails the call, even after partial text. A stream is never replayed to another provider.

`ai.structuredWith(provider, model, input, schema)` uses the same schema rules as `structured`. `openai`, `groq`, `mistral`, `xai` and `ollama` receive a strict `json_schema` response format. `gemini` receives `responseMimeType` `application/json` with `responseJsonSchema`. `anthropic` and `deepseek` fail before sending. `ai.embedWith(provider, model, input)` accepts only `openai` (Embeddings) or `gemini`, which uses native `embedContent` and returns `embedding.values` as a nonempty JSON array of numbers. Automatic model tool calls use the `openai` profile. Tests use synthetic loopback HTTPS endpoints, so verify live model IDs, permissions and quotas before deployment.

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

* [Application encoders](embedding-providers.md) support checked local callbacks and the explicitly configured OpenAI-compatible profile with tenant-aware caching.
* `embeddings.batch(provider, model, inputs, mut output)?` submits 1–32 nonempty strings totaling at most 128 KiB to `openai` or `gemini`. Results are appended in input order after validation.
* `embeddings.cached(database, tenant, provider, model, input, ttl)?` caches a single vector. The key hashes the tenant, provider, model and input. The vector itself is stored in plain form in the local cache. Apply the same retention and access controls as for the original data.

The [tests](../test_ai_data.py) use local HTTPS fixtures and exercise invalid responses, cache isolation and ranking.

### Conversation memory

[conversations.vel](../starter/conversations.vel) stores the turns of an `ai.chat` conversation in SQLite. Each conversation belongs to one tenant and one user. No default migration creates the tables. Call `conversations.install(database)?` once from your own migration. It can be run again safely.

```vela
id = conversations.create(db, tenant, user, "Trip to Pico")?
reply = conversations.chat(db, tenant, user, id, 0, "demo", "Name an island")?
print(conversations.read(db, tenant, user, id)?)
```

* Tenants and users use 1–128 bytes, and titles 1–200 bytes, with no control characters. Ids are 32 random lowercase hex characters. A conversation owned by someone else returns `unknown conversation`, just like one that does not exist.
* `list(db, tenant, user, limit)` returns 1–100 rows with `id`, `title`, `version`, `turns` and `updated_at`, most recently updated first. It does not include turn contents. `rename` changes the title, and `delete` removes the conversation and its turns in one transaction. Each owner can keep up to 1,000 conversations.
* `read` returns `{"id","title","version","turns":[{"role","content"}]}` in the order the turns were written. Only the newest 100 turns are kept, and each turn holds 1–64 KiB.
* `chat(db, tenant, user, id, expected, model, input)` sends the stored turns and the new input to `ai.chat`. Pass the `version` that the client last read as `expected`. The user turn and the reply are written together, and only if the reply is complete and nonempty. If anything else has written to the conversation since that version, whether before the model call or while the reply is in flight, the call fails with `conversation changed; reload and retry` and stores nothing.
* To use another provider, call `prepare(db, tenant, user, id, input)?` to get `version` and the `messages` JSON, then store the result with `append(db, tenant, user, id, version, input, reply)?`. `append` applies the same version check and returns the new version.

The [tests](../test_conversations.py) run a compiled program against real SQLite with fake replies. They cover isolation, invalid input, incomplete replies, stale writes and the turn limit.

### Model tool calls

See [AI tools](ai-tools.md) for dynamic tool registration, scoped similarity search and hosted tools on OpenAI or Gemini.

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

### Agent steps and delegation

[agentSteps.vel](../starter/agentSteps.vel) gives a parent agent a bounded set of callable sub-agents. Define them in application code. Each one needs a name, description, model, instructions, tool allowlist and round limit. The caller must explicitly allow the sub-agent name.

```vela
import agentSteps

fn answer(question: string, catalog: string) -> Result {
    team = "[{\"name\":\"researcher\",\"description\":\"Look up a product.\"," +
        "\"model\":\"demo-small\",\"instructions\":\"Use only the catalog.\"," +
        "\"tools\":[\"catalog_lookup\"],\"rounds\":2}]"
    return agentSteps.ask("demo", question, "[\"researcher\"]", catalog, team, agentSteps.defaults())
}
```

Replace the example model names with configured models. The defaults allow four tool-bearing turns, 16 steps across the whole run, one level of delegation, 32 messages and 128 KiB of history per turn. The runner prunes older turns to fit the budget. `agentSteps.run` accepts a progress callback and a pre-call check that can reject a specific tool or its arguments. The [agent tests](../test_agent_steps.py) exercise the callbacks and limits without contacting a model provider.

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

### Generate an image with Gemini

[`aiImages.generate(provider, model, prompt)`](../starter/aiImages.vel) returns the same `media.Image` for `"gemini"` and `"openai"`. Set `VELA_GEMINI_BASE=https://generativelanguage.googleapis.com/v1beta` and provide `VELA_GEMINI_KEY` through the server environment. A private endpoint can use `VELA_GEMINI_CA` with an absolute path. Gemini sends its own `x-goog-api-key` header. The OpenAI branch continues to use `VELA_AI_*` and `media.image`.

```vela
import aiImages
import media

fn illustration(prompt: string) -> Result<media.Image> {
    options = aiImages.geminiOptions()
    options.aspectRatio = "16:9"
    options.imageSize = "2K"
    return aiImages.geminiWith("gemini-3.1-flash-image", prompt, options)
}
```

Empty options use model defaults. Choose an aspect ratio supported by the model, an image size of `512`, `1K`, `2K` or `4K`, and optionally a background of `AUTO`, `OPAQUE` or `TRANSPARENT`. Support varies across [Gemini image models](https://ai.google.dev/gemini-api/docs/image-generation). The [generateContent API](https://ai.google.dev/api/generate-content) receives a text prompt of 1–32,000 UTF-8 bytes and an image-only response request. The complete HTTPS response must fit in 16 MiB, including base64 and JSON.

The adapter requires one completed candidate and one visible inline image. It checks canonical base64 and the PNG, JPEG or WebP signature against the declared MIME type. It ignores thought previews and text, rejects file references and leaves `revisedPrompt` empty. The [loopback HTTPS tests](../test_ai_gemini_images.py) exercise the provider protocol with synthetic bytes and no paid calls.

### ElevenLabs speech and transcription

For [speech synthesis](https://elevenlabs.io/docs/api-reference/text-to-speech/convert) and [transcription](https://elevenlabs.io/docs/api-reference/speech-to-text/convert), configure `VELA_ELEVENLABS_KEY`. The adapter uses `https://api.elevenlabs.io` by default. Override `VELA_ELEVENLABS_BASE` for a dedicated HTTPS endpoint and `VELA_ELEVENLABS_CA` for a private certificate authority. These calls use separate credentials from OpenAI.

```vela
options = media.voiceOptions()
options.language = "pt"
voice = "21m00Tcm4TlvDq8ikWAM"
audio = media.elevenlabsSpeechWith("eleven_multilingual_v2", "Olá", voice, options)?
transcript = media.elevenlabsTranscribe("scribe_v1", "mp3", audio.base64)?
```

The [media API](../starter/media.vel) validates voice options, upload formats and size limits. [Integration tests](../test_elevenlabs.py) cover the wire format, headers and error responses with a private TLS server. Check voice permissions, available models and account limits with your provider before deployment.

## Test doubles

Use `testing.fakeFor(kind, callback)` to isolate one service during a callback. It restores the outer calls and pending replies after success or a returned failure. Nest up to 16 scopes. Use `testing.assertConsumed(kind)?` to reject unused HTTP or AI replies. `testing.assertRecorded(kind, name, matches)?` passes the target and payload to a callback returning `Result<bool>` and succeeds on the first match. See the [scope tests](../test_fake_scopes.py).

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
