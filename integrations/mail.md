# Verify SMTP delivery with Mailpit

Use the Vela Web build tools, Python 3, OpenSSL and a local
[Mailpit v1.35.1 executable](https://github.com/axllent/mailpit/releases/tag/v1.35.1).
Choose the archive for your platform and verify its release checksum.
From the Vela repository root, run

```sh
export VELA_TEST_MAILPIT=/absolute/path/to/mailpit
./vela web providers:verify mail
```

For the standalone check, run `python3 -B integrations/mail.py` from
`packages/vela-web` with the same environment variable. The script prints a
JSON result and exits nonzero on missing tools or failed checks.

The runner starts a fresh [Mailpit sink](https://mailpit.axllent.org/docs/configuration/runtime-options/)
with an authenticated, TLS-only SMTP listener and a separate HTTPS inbox.
Both listen on random loopback ports. Recipients are restricted to synthetic
`example.test` addresses. The process receives no forwarding configuration
or existing mail credentials. Reverse DNS and update checks are disabled.

The [compiled Vela program](mail/main.vel) queues an invoice twice using
the same `mail.queueOnce` key. The check expects one outbox row. A first
attempt with an unrelated CA must leave the row pending and Mailpit empty.
The correct CA allows the next `mail:send` to deliver the invoice. A
subsequent worker pass must leave exactly one message in the inbox.

The runner compares the stored message ID, recipients, reply address,
Unicode subject, plain and HTML alternatives, and binary attachment. Mailpit
adds a Bcc header from the delivery envelope. The runner checks the blind
recipient in the inbox and verifies that the original MIME content omits
that address. It removes the temporary database, credentials and certificates
afterwards. This local test does not measure internet deliverability.
