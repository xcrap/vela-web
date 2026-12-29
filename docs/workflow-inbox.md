# Workflow signals across workers

A [workflow](services.md#durable-workflows) can receive a named signal before the worker reaches the corresponding wait. The inbox holds the payload until the worker consumes it and saves it as that step’s result. SQLite uses the application database. With the [Redis queue](services.md#workers-on-different-hosts), all hosts sharing a namespace and queue can inspect the same inbox. Run `queue:install` after upgrading to load the new Redis functions on every primary. SQS has no workflow store.

## Inspect and withdraw signals

Use a distinct run key for each operation. Each wait name can occur once per plan. For example, an order could wait for `approved` and then `shipped`.

| Operation | Result |
| --- | --- |
| `workflow.awaits(db, key, signal)` | Whether a live run has the current or a future wait with that name, even if a signal has already arrived. |
| `workflow.inbox(db, key)` | A JSON array of pending entries with `name` and `payload`, sorted by name. |
| `workflow.entry(db, key, signal)` | The delivered payload, including an empty string. A missing entry returns a failure. |
| `workflow.suspension(db, key)` | The current wait, its Unix deadline (zero for no timeout), and the `paused` and `delivered` flags. A run outside a wait returns a failure. |
| `workflow.withdraw(db, key, signal)` | Removes an early signal. Once the wait has been reached, withdrawal fails even if the run is paused. |

Redis checks and removes an early signal in one operation. When withdrawal races with a worker, either the worker consumes the signal or withdrawal succeeds and the worker waits. A paused run can receive its signal and continue when unpaused. An inbox snapshot is limited to 1 MiB of encoded JSON on Redis. If the combined entries exceed that size, read the named signals individually. Each payload can hold up to 16 KiB.

## Link to an active wait

After checking the caller’s permission to view this order, create a link to acknowledge a non-sensitive message. Register a GET handler at `/resume` that returns `workflowInbox.respond(request)`.

```vela
import workflow
import workflowInbox

fn acknowledgeLink(database: string, key: string) -> Result {
    waiting = workflow.suspension(database, key)?
    if waiting.signal != "opened" || waiting.delivered {
        return failure("No pending acknowledgment")
    }
    return workflowInbox.link(database, "/resume", key, "opened", "yes", 300)
}
```

Link creation checks that the wait still exists. Delivery rechecks the run and rejects duplicate or completed signals. A withdrawn signal can be sent again while the link is valid. Use the same application key and public origin across hosts. Keep secrets out of payloads. Anyone with the URL, including an automated mail scanner, can trigger the GET. Use a separate authenticated POST for approvals and other sensitive actions.

The [Redis tests](../test_redis_workflow_inbox.py) exercise shared state, concurrent withdrawal, deadlines, pause and resume, signed requests and queue isolation with a private TLS server. The [SQLite tests](../test_workflow_inbox.py) exercise local delivery.
