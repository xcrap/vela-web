# Slack workspace installations

Use [slackApps](../starter/slackApps.vel) when each customer installs your bot into a Slack workspace. The bot posts only to the channel selected during installation. A single team’s deployment alerts can keep using the [configured bot or incoming webhook](services.md#slack-notifications).

## Configure Slack

Register an HTTPS callback such as `https://app.example.org/slack/callback` with [Slack OAuth v2](https://docs.slack.dev/authentication/installing-with-oauth/). Enable the `chat:write` and `incoming-webhook` bot scopes. The webhook scope allows Slack to prompt for a channel. Web discards the webhook URL. This adapter supports workspace bots with non-expiring tokens. Enterprise-wide installs and Slack token rotation require a different integration.

Set `VELA_SLACK_APPS=1`, `VELA_SLACK_APP_ID`, `VELA_SLACK_CLIENT_ID` and `VELA_SLACK_REDIRECT_URI`. The two browser handlers also need `VELA_SLACK_CLIENT_SECRET`. Use a simple HTTPS URL with a hostname and absolute path, without query parameters. Configure the framework’s session migrations, libsodium and `VELA_APP_KEY`. Use a separate key per application and environment.

Production requests go to `https://slack.com` with TLS verification and no redirects. Development is offline. In testing, set both `VELA_SLACK_API_TEST_PORT` and `VELA_SLACK_API_TEST_CA` for a private HTTPS endpoint on `127.0.0.1` with an absolute CA path. Production rejects these overrides.

## Connect an account

Check the signed-in user's permission to manage the account in **both** handlers. Derive a stable account key on the server, using 1–128 ASCII letters, digits, underscores, dots or hyphens. Keep credentials, authorization codes and callback query strings out of logs.

1. On a POST with an `X-CSRF-Token` header, call `slackApps.authorizeUrl(account)`. Return the URL privately to the browser and navigate to it. Web records a five-minute, single-use state bound to the browser session, account and app settings. Starting another OAuth flow in that session replaces the first.
2. On the registered GET callback, call `slackApps.install(account)` using the same account key. Web consumes the state before exchanging the code and checks the session again after the exchange. If this fails, start a new flow.
3. Save the returned `Installation` fields `team`, `channel` and `grant` together in an access-controlled application record. The grant contains an encrypted bot credential bound to the app, account, team and channel. Never return the grant to the browser. Check your workspace ownership policy before replacing a route. Revoke the grant at Slack and remove the record when disconnecting.

## Send to an installation

Load the current route from the authorized account’s record. A worker can do this at delivery time, keeping even the encrypted grant out of job payloads.

```vela
import slack
import slackApps

fn notify(account: string, team: string, channel: string, grant: string) -> Result {
    route = slackApps.Installation(team, channel, grant)
    message = slack.section(slack.message("Paid"), "Payment received")
    return slackApps.post(account, route, message)
}
```

The synchronous call sends one `chat.postMessage` request and returns its message timestamp. It checks the destination on the acknowledgment. Reconcile an unconfirmed post before retrying. Changing the account, team or channel invalidates the grant. During application key rotation, previous keys remain readable through `VELA_APP_PREVIOUS_KEYS`. Reinstall before retiring the old key. The notification fake records `slack.post`, a team and channel target and the message envelope. It bypasses grant verification and network delivery.

## Delayed action replies across hosts

The [slackJobs API](services.md#reply-from-a-queued-slack-job) also works with a shared Redis queue. Set `VELA_QUEUE_DRIVER=redis` and configure the same namespace, queue, app key, `VELA_SLACK_RESPONSES=1` and `VELA_SLACK_JOB_RESPONSES=1` on HTTP and queue workers. Reinstall the updated queue functions with `queue:install` and restart workers before enabling delayed replies. Keep server clocks synchronized.

A single Redis operation records the receipt, job and sealed response path. Each reservation receives a different claim. Only the matching live worker may consume the grant. Cancellation, terminal failure and expiry invalidate it. The claim is consumed **before** the HTTPS request. A crash or uncertain outcome can lose the reply. A worker retry cannot send it again. Use idempotent application operations. Keep the queue private, authenticated and durable. SQS cannot enforce this protocol.

The [loopback tests](../test_slack_install.py) cover authorization state, routing, key rotation, provider errors, Redis claim races and delayed responses. Set `VELA_TEST_REDIS_SERVER` to a TLS-enabled Redis 7+ executable to run Redis cases.
