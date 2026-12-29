# Route Slack controls to jobs

Use [slackControls](../starter/slackControls.vel) to attach a record ID to a Slack button or menu. For example, an assignment menu needs both the incident being changed and the person selected. The actor who clicked can be a third person. The record ID travels in the public action ID. Keep secrets and personal information out of it.

## Build the message

```vela
import slack
import slackControls

fn announce(database: string, incident: string) -> Result {
    menu = slack.usersMenu("assign", "Assign to")
    button = slack.actionButton("ack", "Acknowledge", "seen")
    row = slack.append(slack.row(), slackControls.bind(menu, incident))
    row = slack.append(row, slackControls.bind(button, incident))
    message = slack.actions(slack.message("Review incident " + incident), row)
    return slack.queue(database, message)
}
```

`bind` accepts action buttons, static dropdowns, overflow menus, user pickers and conversation pickers. Use a record key of 1–128 ASCII letters, digits, underscores or hyphens. The combined identifier `v1.RECORD.ACTION` must fit Slack's 255-byte action ID limit. The action name may include periods. Link buttons only open a URL and cannot carry a binding.

## Handle the signed request

Configure the [Slack signing secret and POST route](services.md#slack-interactions). Register each action name exactly once with its control type and a fixed job name. The example uses synthetic IDs and a small approval policy. Resolve the scope from your trusted installation records and replace the example checks with your own account permissions.

```vela
import slackControls
import web

fn routeControls(database: string) -> Result {
    scope = slackControls.Scope("A10", "T10", "C12")
    routes = stringVector()
    slackControls.on(mut routes, "assign", "users_select", "assignIncident")?
    slackControls.on(mut routes, "ack", "button", "acknowledgeIncident")?
    return slackControls.dispatch(database, scope, routes, fn[](s) {
        if s.user != "U11" || s.record != "7" { return false }
        if s.name == "assign" { return s.value == "U22" }
        return s.name == "ack" && s.value == "seen"
    })
}

fn receive(request: web.Request) -> web.Response {
    sent = routeControls(request.database)
    if sent.ok { return web.html(200, "") }
    if sent.error == "Slack control queue unavailable" {
        return web.error(503, "Please retry")
    }
    return web.error(403, "Rejected")
}
```

The scope fields are app, workspace and channel. The registry accepts up to 100 routes. The control kind must match exactly.

| Registered kind | `Selection.value` |
| --- | --- |
| `button` | Button value |
| `static_select` or `overflow` | Selected option value |
| `users_select` | Selected user ID |
| `conversations_select` | Selected conversation ID |

`dispatch` verifies the active request and checks 1–25 actions with distinct bound IDs. It checks every action against the scope, registry and authorization callback before writing the first job. Keep the callback fast and free of side effects. A negative decision rejects the whole request. Each approved action gets its own SQLite or Redis receipt and job. A queue error can leave earlier jobs committed. Replaying the signed request within its validity window skips those receipts. Keep messages small enough for the 16 KiB form limit and Slack's three-second acknowledgment window.

## Check the job

Register each job in `jobs.run`. Decode its payload using `slackControls.fromJob(scope, payload)?`. This checks the installation and parses the usual eight-field [action payload](services.md#slack-interactions). A `Selection` holds the registered `name`, `record` key, acting `user`, control `kind` and submitted `value`. Check the expected action and kind in each job, reload the record, verify the actor's current permissions and validate the selected value before applying an idempotent change.

For a single action with an immediate or [delayed reply](services.md#reply-from-a-queued-slack-job), keep using `slack.interaction()`. Call `slackControls.selection(scope, action)?` to read its binding before authorizing that reply. The multi-action dispatcher never grants a shared response URL to the jobs.

The [tests](../test_slack_controls.py) use synthetic signed requests, local databases and a private Redis TLS server. Set `VELA_TEST_REDIS_SERVER` to enable the Redis case.
