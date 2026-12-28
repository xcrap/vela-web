# Accounts and sessions

The [starter](../starter/auth.vel) supports password and linked-provider sign-in, authenticator apps, server-side sessions, named permissions and personal API tokens. Use synthetic credentials on loopback. The notebook is shared. Signing in does not make public notes private.

Run `./vela web migrate APP` before serving. [003_auth.sql](../starter/migrations/003_auth.sql) creates the account tables. [004_auth_security.sql](../starter/migrations/004_auth_security.sql) adds authenticator credentials, one-time challenges and linked provider identities. [006_auth_accounts.sql](../starter/migrations/006_auth_accounts.sql) adds flash data, token abilities and provider registration. It preserves current session values and migrates existing single-permission tokens. SQLite is the default even when application models use a different database. Use [shared authentication](#shared-authentication) to put account state on PostgreSQL.

Production closes public registration by default. Set `VELA_REGISTRATION=1` to allow it. Set `VELA_REGISTRATION=0` to close registration during development. The browser sign-in page is `/account`.

## Shared authentication

Build the full starter with PostgreSQL client headers and keep the client library available at runtime. Use Homebrew `libpq` on macOS or `libpq-dev` and `libpq5` on Debian. Set **`VELA_AUTH_DATABASE_URL`** on every host to point to one PostgreSQL database for this app and environment. The ORM's `VELA_DATABASE_URL` setting is independent. A load balancer can route each request to any host.

1. Provision a private PostgreSQL database and a dedicated runtime role such as `vela_accounts`. As the schema owner, run `psql -X -v ON_ERROR_STOP=1 -f APP/database/auth_postgres.sql` once against the chosen database. The [schema](../starter/database/auth_postgres.sql) creates the `vela_auth` namespace. The runtime doesn't create tables or require owner rights.
2. As the owner, grant the runtime role access. Keep administrative permission changes separate from the server role.

```sql
GRANT USAGE ON SCHEMA vela_auth TO vela_accounts;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA vela_auth TO vela_accounts;
REVOKE INSERT, UPDATE, DELETE ON vela_auth.auth_schema, vela_auth.auth_permissions FROM vela_accounts;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA vela_auth TO vela_accounts;
```

3. Configure the same HTTPS origin, application key, previous keys, registration policy and provider settings on each host. Synchronize clocks for authenticator codes. Pass a private database URL through the service environment. A sample with credentials supplied by libpq's password file is `postgresql://vela_accounts@db.example.org/fieldbook?sslrootcert=/etc/vela/db-ca.pem`. Keep credentials out of source control and process arguments. TCP uses [certificate and hostname verification](https://www.postgresql.org/docs/current/libpq-ssl.html). For local tests use a private [Unix socket](https://www.postgresql.org/docs/current/libpq-connect.html).
4. Continue running normal app migrations on each local volume. Use new volumes for a new account store. No automatic import moves SQLite accounts, password hashes, permissions or uploads. Reusing an old upload directory with unrelated numeric user IDs can give access to someone else's files.

Shared state includes credentials, CSRF, session values and flash messages, permissions, personal tokens, MFA and recovery, provider identities and handshakes, verification and reset codes, login limits and `context.throttle` buckets. The database supplies session expiry time and a stable cookie namespace. Rows are locked during credential changes and one-time proof consumption. Each worker uses a dedicated connection, separate from model transactions. Omit the variable entirely to use local authentication. Empty, invalid or unavailable shared stores deny access and return 503 from the JSON auth routes. A failed operation is never replayed.

Application data, upload directories and mail outboxes remain local unless configured separately. Run the mail worker on every host that queues recovery mail. A failed outbox insert aborts the account change. PostgreSQL commits before the local outbox becomes visible. A crash or disk failure between those commits may leave a changed password without a confirmation message, or require requesting a fresh code. These are separate databases with no distributed commit.

## Browser walkthrough

Use the [account pages](../starter/authPages.vel) with the starter app. To exercise every local flow, first generate an [application key](#rotate-the-application-key) and configure any desired providers.

| Page | Action |
| --- | --- |
| `/account` | Sign in with a password or connected provider. Sign out from the private-files page. |
| `/account/register` | Create an account if registration is open. Provider registration has a separate opt-in. |
| `/account/security` | Send a verification code, manage the authenticator, connect or disconnect a provider, and open the token manager. |
| `/account/verify` | Paste the verification code from your latest message. |
| `/account/forgot` and `/account/reset` | Request a reset code, then enter it with a new password and confirmation. |
| `/account/tokens` | Create named API tokens, choose permissions, inspect expiration dates or revoke a token. |

The browser sends codes in POST bodies. Verification and recovery email messages contain a page address and a separate code, keeping secrets out of the URL. The starter uses the same account operations for these pages and the JSON endpoints below.

## Sign in

1. Request `GET /auth/csrf`. Keep the session cookie and read the `csrf` string from the JSON response.
2. Send `POST /auth/register` or `POST /auth/login` with `email` and `password`. Include the cookie and send the token as `X-CSRF-Token` or a body field named `_token`. A nonempty header takes precedence. The starter accepts JSON objects and URL-encoded forms.
3. Registration returns 201. Completed password login returns 200. Both return the user ID and normalized email. A 202 with `{"two_factor":true}` requires the [second step](#authenticator-apps) below. Save the replacement cookie and request `GET /auth/csrf` again. The old session, values and token have been invalidated.
4. Request `GET /auth/me` for the current identity. Use `POST /auth/logout` with the cookie and current CSRF token to end this browser session.

Registration accepts common ASCII mailbox addresses. The account name is case-insensitive. Passwords require at least 15 Unicode code points and fit in 1,024 UTF-8 bytes. The server uses PBKDF2-HMAC-SHA256 with a fresh 16-byte salt and 600,000 iterations. CommonCrypto on macOS and OpenSSL on Linux read and write the same hashes. Each email has five registration or login attempts per 60-second window. Success clears the counter. Further attempts return 429.

## Verify an email or reset a password

Each POST below requires a browser session and its CSRF token. A guest session works for recovery. Use the same cookie jar across requests. Keep the one-time token in the request body, separate from the CSRF header.

| Request | Action |
| --- | --- |
| `POST /auth/email/send` with `{"email":"demo@example.org"}` | Queue a verification code for an unverified account. |
| `POST /auth/email/verify` with `{"token":"…"}` | Mark the account associated with that code as verified. |
| `GET /auth/email/status` | Read `{"verified":true}` or `{"verified":false}` for the current identity. |
| `POST /auth/password/forgot` with `{"email":"demo@example.org"}` | Queue a reset code for a registered account. |
| `POST /auth/password/reset` with `{"token":"…","password":"…"}` | Replace the password using the registration policy. Revoke sessions, API tokens, provider links, pending login challenges and outstanding email codes. Keep the authenticator and its recovery codes. Sign in again after reset. |

Both request endpoints return the same 202 response for eligible and unknown addresses. A new code replaces the previous one for the same purpose. Codes expire in 15 minutes and can be consumed once. Each address has five send attempts per purpose per minute. Confirmation attempts are limited per browser session.

In production, verification, reset and password-change messages enter the private outbox. Configure the [TLS SMTP worker](services.md) and run `./vela web mail:work APP` with the production storage settings. The worker clears the message body on successful delivery. Restrict database and backup access because pending messages contain secrets. The CLI hides private mail contents.

The local outbox simulates a mailbox. Recovery messages use the `local` state, which excludes them from `mail:send`. The authentication table stores a digest. The message body contains the actual code, so keep this development database private. To test a flow with a disposable account, read that account's latest message locally and copy the final line into the `token` field.

```sh
sqlite3 APP/storage/app.sqlite3 "SELECT body FROM _vx_mail WHERE state='local' AND recipient='demo@example.org' ORDER BY id DESC LIMIT 1"
```

These flows use [OWASP's password recovery guidance](https://cheatsheetseries.owasp.org/cheatsheets/Forgot_Password_Cheat_Sheet.html) for generic replies, single-use codes and session revocation. Verification is optional for the starter routes.

## Protect routes

Add `auth.field()` inside a form to emit a hidden CSRF input. In the controller or [middleware](../starter/middleware.vel), choose the checks the action needs.

| Check | Behavior |
| --- | --- |
| `auth.verify(request)` | Checks the CSRF token and the current browser session. Guest sessions also qualify. |
| `auth.user()` | Returns a `Result` containing the signed-in user's JSON object. Use `.ok` before reading `.value`. |
| `auth.authenticated(request)` | For writes, requires a signed-in browser with CSRF or a valid personal token. |
| `auth.verified()` | Requires an authenticated identity with a confirmed email. |
| `auth.allows("admin")` | Checks the current user's permission and, for bearer credentials, the token's scope. |

For a private write requiring a permission, use both checks.

```vela
if !auth.authenticated(request) { return web.error(403, "Sign in and verify the request") }
if !auth.allows("edit") { return web.error(403, "Forbidden") }
```

Registration grants no permissions. The example `GET /auth/admin` requires `admin`. To test it, grant the permission to a previously registered synthetic account in the app's SQLite database. With shared auth use `vela_auth.auth_permissions` and `vela_auth.auth_users` as the owner.

```sql
INSERT INTO auth_permissions(user_id, permission)
SELECT id, 'admin' FROM auth_users WHERE email = 'demo@example.org';
```

Sign in again after changing a permission. Grants, revocations and password-hash updates invalidate that user's sessions and personal tokens.

### Resource policies

The [policy helpers](../starter/authPolicy.vel) return a response compatible with `middleware.before`. A status of zero lets the handler continue. Use `authPolicy.require("edit")` for one ability, or load a resource's owner from a trusted record and apply an ownership policy.

```vela
if !auth.authenticated(request) { return web.error(403, "Sign in and verify the request") }
decision = authPolicy.resource(ownerId, "edit", "manage-all")
if decision.status != 0 { return decision }
```

This example permits owners who hold `edit` and users who hold `manage-all`. An empty override string disables the exception. Other users receive 404 to avoid confirming a record exists. Build custom policy functions with `authPolicy.allow()`, `authPolicy.deny(message)` and `authPolicy.hidden()`. Bearer requests must also carry the corresponding token ability. See [Laravel Rust authorization](https://laravel.com/rust/docs/authorization).

## Store browser session values

`auth.put("locale", "pt")` and `auth.forget("locale")` return a boolean. `auth.get("locale")` returns a `Result`. An empty stored string is valid. Keys are limited to 128 bytes and each JSON-encoded string to 4,096 bytes. Session values stay in SQLite and are never permissions.

Sessions use random 32-byte IDs and separate CSRF tokens. The browser cookie has `HttpOnly`, `SameSite=Lax` and `Path=/`. The server stores only the session ID digest and expires sessions after 30 minutes idle or eight hours total. The cookie name includes a database-specific suffix to reduce clashes between local apps. Browser cookies are shared across ports on the same host. Production uses the `__Host-` prefix and sets `Secure` on issue and deletion. It requires the private socket behind a TLS reverse proxy. The development HTTP server omits `Secure`. Keep real credentials and tokens off that server.

### Flash data

Use `auth.flash("status", "Saved")` before a redirect, then read `auth.get("status")` on the next request. The value survives the current and next browser request, even if the next handler never reads it. Flash data shares the session key space. Writing the same key with `auth.put` makes it persistent again.

| Operation | Lifetime |
| --- | --- |
| `auth.now(key, value)` | Available during this request only. |
| `auth.keep(key)` | Extend a flashed key through the next request. |
| `auth.reflash()` | Extend every flashed value through the next request. |
| `auth.pull(key)` | Read and remove a session value in one transaction. Returns a `Result`. |

A request carrying an Authorization header leaves browser flash values untouched. Concurrent requests sharing one cookie can consume the next-request window. Use durable storage for critical business events. See [Laravel Rust session flash data](https://laravel.com/rust/docs/session).

### Preference cookies

Production `web.setCookie` and `web.cookie` automatically encrypt and authenticate preferences. A missing key or [libsodium](#signed-links-and-encrypted-values) returns a failure. The default development helpers use plain values. To use the same protection in both environments, import [`authCookies`](../starter/authCookies.vel).

```vela
authCookies.setEncrypted("locale", "pt", 3600)?
locale = authCookies.encrypted("locale")
authCookies.setSigned("theme", "dark", 3600)?
theme = authCookies.signed("theme")
authCookies.forget("theme")?
```

Signed values are readable. Use encrypted cookies for private data. Both modes bind the name and expiry to the value, reject duplicates and enforce a 3,800-byte encoded value limit. Reads return a `Result`. The browser receives host-only, HttpOnly cookies with SameSite=Lax and a root path. Production also sets Secure when clearing a cookie. Server-side session IDs are separate random credentials. See [Laravel Rust cookies](https://laravel.com/rust/docs/cookies).

## Personal tokens

Manage tokens with a signed-in browser session and a CSRF token on **every** management request, including the list. Omit the Authorization header for management. Create tokens within 15 minutes of signing in or renewing the session through an account security change. After that window, sign in again.

| Request | Result |
| --- | --- |
| `POST /auth/tokens` with `{"name":"Notebook reader"}` | Returns 201 and a secret in `token` exactly once. Supply an optional `permission` or an `abilities` array of up to 16 distinct permissions already held by the account. |
| `GET /auth/tokens` with `X-CSRF-Token` | Returns the account's active token IDs, names, scopes and expiration times in Unix seconds. |
| `DELETE /auth/tokens/{id}` | Revokes the named token immediately. Other users' IDs return 404. |

For example, send `{"name":"Notebook editor","abilities":["read","edit"]}` to limit the token to those grants. An empty set grants authenticated access only. Routes that require a specific ability must call `auth.allows` or a policy. The browser form offers the first 100 eligible permissions in alphabetical order. See [Laravel Rust token scopes](https://laravel.com/rust/docs/api-authentication).

Send the secret as `Authorization: Bearer <secret>` on a protected route. Any Authorization header disables browser session fallback. A malformed, expired or revoked token cannot inherit a signed-in cookie. A token can identify its owner on routes using `auth.user()` or `auth.authenticated(request)`. Only explicitly scoped tokens can pass a named permission check. Tokens last 30 days and each user may have 32 active tokens. Browser logout leaves personal tokens active until revoked or expired.

## Rotate the application key

Authenticator enrollment, protected cookies, signed links and encrypted values require `VELA_APP_KEY` containing 32 random bytes encoded in standard base64. Generate a private key file with `./vela web key:generate PATH` and supply it to the [production launcher](deployment.md) with `--key-file PATH`. For local development, export the contents as `VELA_APP_KEY` before starting the server. Keep one stable key per application and environment outside source control. Back it up separately.

1. Generate a new key at a different private path. Keep the existing key available.
2. Restart with `--key-file NEW --previous-key-file OLD`. Repeat `--previous-key-file` for additional prior keys. Both `start` and `service:plan` accept these flags. Local processes can set `VELA_APP_PREVIOUS_KEYS` to a comma-separated list of the earlier base64 keys.
3. New writes always use the current key. Readers try the primary key first, then each previous key. A valid authenticator code automatically rewraps that user's seed with the current key. A recovery code cannot migrate the seed.
4. Migrate dormant and pending authenticator setups with `auth:rewrap`. Back up the account store first. Use a maintenance window and ensure every server writes with the new primary key. The command takes a SQLite writer lock or PostgreSQL table locks. Set the same `VELA_AUTH_DATABASE_URL` as the servers for shared authentication and run the command once per account store.

```sh
./vela web auth:rewrap APP --storage DATA --key-file NEW --previous-key-file OLD
./vela web auth:rewrap APP --storage DATA --key-file NEW --previous-key-file OLD --apply
./vela web auth:rewrap APP --storage DATA --key-file NEW
```

The first command verifies every stored seed and reports `store`, `confirmed`, `pending`, `needs_rewrap` and `updated` without changing the records. Check the store and counts before applying. The second runs the same check and commits the necessary updates together. A missing key, invalid seed or failed update rolls back the transaction. Rerunning the command skips seeds already protected by the primary key. In a release directory, use `./web auth:rewrap` with the same options and omit `APP`.

For the last check, unset `VELA_APP_PREVIOUS_KEYS` in the maintenance shell. Expect `needs_rewrap` to be zero. To reverse a planned rotation while both keys are available, pause writes and repeat the preview and apply steps with the old and new key files exchanged.

The command covers the framework's stored authenticator seeds only. Before retiring a prior key, migrate application ciphertext by decrypting and encrypting it again, and allow old signed links and cookies to expire. Database-backed session IDs and password hashes are independent of this key.

Retaining a compromised key would keep its signatures valid. Treat a compromise as an incident requiring revocation and credential replacement. See [Laravel Rust key rotation](https://laravel.com/rust/docs/encryption).

## Authenticator apps

Open **Account security** from **Private files**. Enter your password under **Two-factor authentication** and select **Set up authenticator**. Scan the QR code or expand the manual setup key. Enter the current six digits, then save the eight recovery codes immediately. Revisit this page to replace the codes or switch off the factor. The browser prompts for a second factor after password or provider sign-in.

For the JSON API, use a signed-in browser cookie and the current CSRF token for each management POST. Bearer credentials cannot manage factors.

1. Send `POST /auth/two-factor/enroll` with the current `password`. Use the base64 PNG in `qr_png`, the `otpauth://` URI in `uri`, or the manual base32 `secret` to configure the authenticator. Display this response privately. The server generates the QR locally.
2. Within ten minutes, send `POST /auth/two-factor/confirm` from the same browser with `{"code":"012345"}`. Keep leading zeroes. A valid code activates the factor and returns eight `recovery_codes`. Store them offline now. The database holds only their SHA-256 digests.
3. On the next password or provider login, a 202 response gives you a new guest cookie. Refresh the CSRF token using that cookie and `GET /auth/csrf`. Within five minutes, send `POST /auth/two-factor/challenge` with the six-digit `code` or one unused recovery code in the same field. Wait for a new code if the last one was already accepted. A successful challenge sets a new signed-in cookie.
4. Save the new cookie and refresh the CSRF token after every rotation. A challenge grants no access to the user's data until it succeeds.

| Browser request | Behavior |
| --- | --- |
| `GET /auth/two-factor` | Read `enabled` and the number of `remaining` recovery codes. |
| `POST /auth/two-factor/cancel` | Discard incomplete setup in this browser. |
| `POST /auth/two-factor/recoveries` | Supply `password` and `code` to replace all recovery codes. Save the returned list immediately. |
| `POST /auth/two-factor/disable` | Supply `password` and `code` to remove both the authenticator and the recovery codes. |

Confirmation, regeneration and removal revoke all other sessions, personal tokens and pending challenges for the account. Each rotates the current session. Password rechecks and code checks have separate limits of five unsuccessful attempts per minute per account. A password reset alone cannot bypass an active second factor.

The implementation follows [RFC 6238](https://www.rfc-editor.org/rfc/rfc6238.html) and [OWASP guidance on authenticator secrets](https://cheatsheetseries.owasp.org/cheatsheets/Multifactor_Authentication_Cheat_Sheet.html). CommonCrypto on macOS and OpenSSL on Linux compute six digits with HMAC-SHA1 at 30-second intervals and protect the random seed with RFC 3394 AES-256 key wrap. QR generation uses Core Image on macOS or libqrencode and libpng on Linux. No secret is sent to an image service. Each user has a separate wrapping key. The server accepts one adjacent time step on either side and rejects previously accepted steps. Keep the server clock synchronized. See also [Laravel Rust two-factor authentication](https://laravel.com/rust/docs/two-factor-authentication).

## Provider sign-in

The [provider routes](../starter/authProviders.vel) support `google`, `github`, `microsoft`, `gitlab`, `discord`, `linkedin` and `custom`. Register the exact callback URI at your provider. For example, use `https://notes.example.org/auth/oauth/github/callback` for a deployment with origin `https://notes.example.org`. Set `VELA_OAUTH_GITHUB_CLIENT_ID` and `VELA_OAUTH_GITHUB_CLIENT_SECRET` on the server. Substitute the uppercase provider name for other providers. A missing configuration disables that provider.

| Provider | Identity source | Subject type | Scope | PKCE |
| --- | --- | --- | --- | --- |
| [Google](https://developers.google.com/identity/openid-connect/openid-connect) | UserInfo `sub` | String | `openid profile` | S256 |
| [GitHub](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps) | Authenticated user `id` | Positive integer | `read:user` | S256 |
| [Microsoft](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-auth-code-flow) | [Graph user](https://learn.microsoft.com/en-us/graph/api/user-get) `id` | String | `User.Read` | S256 |
| [GitLab](https://docs.gitlab.com/api/oauth2/) | [Current user](https://docs.gitlab.com/api/users/) `id` on gitlab.com | Positive integer | `read_user` | S256 |
| [Discord](https://discord.com/developers/docs/topics/oauth2) | [Current user](https://discord.com/developers/docs/resources/user) `id` | Decimal snowflake string | `identify` | S256 |
| [LinkedIn](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/sign-in-with-linkedin-v2) | OpenID UserInfo `sub` | String | `openid profile` | None |
| Custom | UserInfo `sub` | String | `openid profile` | S256 |

Each built-in provider accepts only the JSON type listed for its subject. A GitLab `"42"` or a Discord numeric `42` fails with 502 rather than matching a linked `42`. Integer IDs must be JSON integers from 1 to 2<sup>53</sup> − 1 and are stored as decimal text. Snowflakes are decimal strings without a leading zero. LinkedIn's web authorization code flow doesn't offer PKCE, so the one-time state and the client secret in the token request bind its callback. The built-in endpoints are fixed. Setting `VELA_OAUTH_GITLAB_URL` or another built-in provider's URL disables that provider. Only `VELA_ENV=testing` accepts a loopback HTTP origin, which keeps the vendor's paths, scope and subject type. For self-managed GitLab, use a named provider as described below.

The browser shows only configured providers. Choose **Connect** on the security page, confirm the account password and continue to the provider. On the next visit, use the same provider from the sign-in page. HTML callbacks redirect to the account, second-factor challenge or registration form. JSON clients receive the callback status directly.

For a custom provider, set `VELA_OAUTH_CUSTOM_URL` to a trusted HTTPS origin without a trailing slash. It must support `/authorize`, `/token` and `/userinfo`, PKCE S256, client credentials in the token request body and JSON bearer token responses. Only `VELA_ENV=testing` permits a loopback HTTP provider.

To add named providers, list lowercase identifiers such as `campus,partner` in `VELA_OAUTH_PROVIDERS`. Each has a separate trusted origin, client credentials, callback and subject namespace. The following example changes the default endpoint paths and profile field. Supply `VELA_OAUTH_CAMPUS_CLIENT_ID` and `VELA_OAUTH_CAMPUS_CLIENT_SECRET` privately.

```sh
export VELA_OAUTH_PROVIDERS=campus
export VELA_OAUTH_CAMPUS_URL=https://identity.example.org
export VELA_OAUTH_CAMPUS_AUTHORIZE_PATH=/v2/authorize
export VELA_OAUTH_CAMPUS_TOKEN_PATH=/v2/oauth/token
export VELA_OAUTH_CAMPUS_PROFILE_PATH=/profile/me
export VELA_OAUTH_CAMPUS_SUBJECT=uid
export VELA_OAUTH_CAMPUS_SCOPE=profile:read
```

The profile field must hold a stable nonempty ASCII identifier. Never use an email or display name for this field. Paths stay on the configured origin. No client input chooses the host.

Listing `gitlab`, `discord` or `linkedin` in `VELA_OAUTH_PROVIDERS` keeps the named configuration in place of the built-in provider. It reads that provider's URL, path, subject and scope settings, and existing links keep the `gitlab:https://gitlab.example.org` namespace. Remove the name from the list to use the built-in provider. Built-in identities use a separate namespace, so link the account again.

### Existing accounts

1. Sign in to an existing account. Send `POST /auth/oauth/{provider}/link` with the current password and CSRF token. Navigate the same browser to the returned `url`. The provider returns to `GET /auth/oauth/{provider}/callback`. A successful link rotates the cookie. Each account can link one identity per provider.
2. To sign in later, obtain a guest cookie and CSRF token. Send `POST /auth/oauth/{provider}/start`, then navigate to the returned `url`. The JSON callback returns 200 with a signed-in cookie or 202 requiring the authenticator challenge. Unknown provider identities cannot create accounts or merge by email.
3. To remove the link, send `POST /auth/oauth/{provider}/unlink` with the current browser session, password and CSRF token. This revokes other sessions, personal tokens and pending login challenges. Revoke provider-side consent separately.

Only the latest authorization attempt in one browser is active. Its state is bound to the session and provider, expires after five minutes and is consumed before exchange. The server uses [PKCE S256](https://cheatsheetseries.owasp.org/cheatsheets/OAuth2_Cheat_Sheet.html) wherever the table lists it, fetches the profile directly and discards access tokens. Exclude callback query strings from proxy logs. The automated tests exercise synthetic loopback providers, including fixtures that mirror the GitLab, Discord and LinkedIn paths and profile shapes. They do not certify live vendor configuration. See [Laravel Rust social login](https://laravel.com/rust/docs/social-login).

### Optional provider registration

Registration through a provider is off by default. Enable `VELA_OAUTH_REGISTRATION=1` alongside open account registration. Visitors choose **Create a new account with…** on `/account/register`. This is a separate action from signing in. The starter verifies the chosen address independently, even if the provider returns an email claim.

1. Send `POST /auth/oauth/{provider}/enroll` with `email`, a guest cookie and CSRF proof. Complete the provider flow in that browser.
2. A successful callback returns 202 with `{"enrollment":true}` and a new guest cookie. Refresh the CSRF token. If both the address and provider identity are unused, a single-use code is queued for the chosen mailbox.
3. Within 15 minutes, send `POST /auth/oauth/confirm` from the same browser with `token`, a new `password` and the current CSRF token. Success returns 201, creates the verified account, links the provider and rotates to a signed-in cookie.

A provider login never merges existing accounts by email. A duplicate registration or a competing signup cannot take over a provider link. Existing users should sign in and link the provider from **Account security**.

## Signed links and encrypted values

Import [`crypto`](../starter/crypto.vel) from a web app. Generate links only after authorizing the requested resource. Validate each incoming link in its handler before serving that resource.

```vela
link = crypto.signedUrl("/reports/42?format=csv", 300)?
```

```vela
if !crypto.validSignature() { return web.error(403, "Invalid or expired link") }
```

The absolute URL uses the configured production origin or the validated loopback host. HMAC-SHA256 covers the origin, GET method, exact path, ordered query and expiration. HEAD follows GET. Use a lifetime of one second to 365 days. The complete request target including expiration and signature must fit in 2,048 bytes. Pass an origin-relative path with canonical percent-encoding, unique ASCII query names and no fragments, empty segments, dot segments, `expires` or `signature`. Preserve the exact request target through the proxy. Anyone with the link can reuse it until expiration.

```vela
sealed = crypto.encrypt(contact, "profile.contact")?
contactAgain = crypto.decrypt(sealed, "profile.contact")?
```

Encryption uses [libsodium XChaCha20-Poly1305](https://doc.libsodium.org/secret-key_cryptography/aead/chacha20-poly1305/xchacha20-poly1305_construction) with a fresh 24-byte nonce and a separate application subkey. Linux links the system libsodium at build time. The macOS adapter loads `/opt/homebrew/opt/libsodium/lib/libsodium.dylib` on demand. Missing keys or unavailable encryption return failure. Use a trusted purpose string of 1–256 bytes to bind values to a context, such as a field and owner ID. Text can contain up to 1 MiB of UTF-8. Changing the ciphertext or purpose causes decryption to fail. Encrypted values have no automatic expiration.

## Tests

Run `python3 -m unittest discover -s packages/vela-web -p 'test_auth*.py'` from the repository root. Tests use isolated databases, compiled Vela apps and loopback HTTP.

For two independent native servers with separate local volumes, set `VELA_WEB_TEST_SERVERS=1` and `VELA_TEST_PGBIN` to a PostgreSQL 14+ bin directory containing `initdb`, `postgres`, `psql` and `pg_isready`. Then run `python3 packages/vela-web/test_auth_shared.py`. The test creates a disposable cluster without TCP listeners. It covers session rotation, permissions, revocation, MFA, outbox failures, concurrent code use, rate limits, a severed connection and denied database access.

The implementation follows the [OWASP password storage](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html), [session management](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html) and [CSRF prevention](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html) guidance for password derivation, session renewal and synchronizer tokens.
