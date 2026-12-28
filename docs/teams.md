# Teams starter

Create a local team, invite another signed-in account and record invoices in euro cents. Owners manage access. Owners and admins can issue invoices and mark an open invoice paid or void. Members can read invoices. The ledger records a decision in SQLite. It has no payment processor and never transfers money.

From the workspace root, choose a new app directory.

```sh
app=.build/field-team
./vela web new "$app" --teams
./vela web test "$app"
./vela web migrate "$app"
./vela web serve "$app"
```

Add `--typed` to `web new` to include the checked request pipeline and feed. These options use the full starter on Apple Silicon or [Linux ARM64](../LINUX.md).

For the [browser suite](testing.md#browser-checks), install Playwright and Chromium in your development environment. The scaffold includes [a synthetic owner workflow](../teams/browser.json) at `tests/browser/teams.json`. Run `./vela web suite "$app" --jobs 2 --browser` to exercise account creation, team setup and recording an invoice payment in a fresh database. The regular `web test` command only runs HTTP fixtures.

## Try it with two accounts

1. Open `/account/register` and register a synthetic owner. Follow **Your teams** from the account page and create a team.
2. In a separate browser profile, register a second account. On `/teams`, copy that account's number. Return to the owner's team page and invite the number. Confirm the recipient's identity before granting access to the ledger.
3. Refresh `/teams` as the recipient and choose **Join team**. Only this account can accept the invitation, which expires after 24 hours. Every new participant starts as a member. The owner can cancel invitations, promote or demote admins, and remove members. Each team has one fixed owner and up to 50 places including pending invitations.
4. As owner, choose **Make admin** for the second account. As the admin, enter a description and `1250` to issue a €12.50 invoice. Choose **Mark paid** to record settlement or **Void** to cancel it. A closed invoice cannot change status. Void invoices contribute to neither total.
5. The **My private files** link opens the existing upload page. Receipts uploaded there remain private to the uploader, even when both accounts belong to the same team.

Open a second terminal and run the worker from the workspace root. Refresh `/teams` to see inbox messages. Pending invitations appear directly from the ledger even while the worker is stopped.

```sh
./vela web queue:work .build/field-team
```

## HTTP API

Use a browser session from [Accounts and sessions](auth.md). Send the current CSRF token as `X-CSRF-Token` with each JSON POST. A form may use `_token` instead. Form submissions redirect back to the team. Personal API tokens cannot act as team administrators or members in this example. Requests from nonmembers receive 404 for team details. Insufficient privileges return 403, conflicting changes return 409 and invalid fields return 422.

| Endpoint | Action |
| --- | --- |
| `GET /api/teams` | Read the current account number, teams, pending invitations and inbox. |
| `POST /api/teams` | Create a team with `{"name":"Field survey"}`. The current account becomes owner. |
| `GET /api/teams/{team}` | Read the caller's role, open and paid totals, and the latest 100 invoices. Owners also see members and invitations. |
| `POST /api/teams/{team}/invitations` | Owner invites an existing account with `{"user_id":2}`. |
| `POST /api/teams/{team}/invitations/{invite}/accept` | The invited account joins once. |
| `POST /api/teams/{team}/invitations/{invite}/cancel` | Owner withdraws a pending invitation. |
| `POST /api/teams/{team}/members/{member}` | Owner sends `{"role":"admin"}`, `{"role":"member"}` or `{"role":"remove"}`. |
| `POST /api/teams/{team}/invoices` | Owner or admin sends `{"label":"Printing","cents":1250}`. Valid amounts range from 1 to 100,000,000 cents. |
| `POST /api/teams/{team}/invoices/{invoice}` | Owner or admin sends `{"status":"paid"}` or `{"status":"void"}`. |

## Implementation and limits

[teams.vel](../teams/teams.vel) validates sessions, roles and fields before dispatch. [teamLedger.vel](../teams/teamLedger.vel) checks permissions again in the SQL write. [The migration](../teams/migrations/007_teams.sql) enqueues `notify` jobs in the same SQLite transaction. If a queue insert fails, the corresponding change rolls back. Each delivery uses the [existing job handler](../starter/jobs.vel) with the job ID as its operation key. Notifications contain record numbers and actions. They never include private files, invoice descriptions or amounts.

The team ledger and inbox use a single local SQLite volume. Leave `VELA_QUEUE_DRIVER` unset or set it to `sqlite`. The sample rejects mutations with a remote queue driver to avoid silently stranding jobs. Using [shared authentication](auth.md#shared-authentication) shares identities only. Keep the same account store for the lifetime of a team's data because permissions and private uploads refer to account IDs. The examples display the newest 100 teams, invitations, invoices and inbox entries. Invoice totals cover all records.

Run `python3 packages/vela-web/test_teams.py` for permission checks, invitation expiry, invoice bounds, queue rollback and delivery, cross-account file isolation, escaped HTML forms and the typed scaffold.
