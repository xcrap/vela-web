# Verify SQS jobs with ElasticMQ

Use the Vela Web build tools, Python 3 with boto3, OpenSSL, a Java runtime,
the standalone [ElasticMQ 1.7.1 JAR](https://github.com/softwaremill/elasticmq/releases/tag/v1.7.1)
and [Caddy 2](https://caddyserver.com/download). The check has run with
Temurin 21 and boto3 1.42.97. From the Vela repository root, run

```sh
export VELA_TEST_ELASTICMQ=/absolute/path/to/elasticmq-server-all-1.7.1.jar
export VELA_TEST_CADDY=/absolute/path/to/caddy
export JAVA_HOME=/absolute/path/to/java-runtime
./vela web providers:verify sqs
```

If `JAVA_HOME` is unset, the runner uses `java` on the search path.
For the standalone check, run `python3 -B integrations/sqs.py` from
`packages/vela-web`. The last line is a JSON report. Missing tools and
failed checks produce a nonzero exit status.

The runner starts a private, in-memory ElasticMQ server. Caddy terminates
HTTPS using a temporary certificate and forwards requests over HTTP
to ElasticMQ on a second loopback port. Both ports are random. The runner
disables Caddy's admin API, automatic certificate management and SDK
instance metadata. It injects synthetic credentials and ignores existing
AWS configuration. Vela accepts the local HTTPS queue URL only in testing
mode. Both a production-mode local send and a send without the trusted CA
must fail.

The [compiled producer and handler](sqs/main.vel) exercise standard queues
and FIFO queues. A native push and an SDK batch reach two workers. The check
reads the resulting SQLite notifications and verifies that acknowledged
messages disappear. Releasing a receipt returns the same job with attempt
number two. A failing handler and an unacknowledged second receipt exhaust
the configured retry policy. The runner checks the job in the dead-letter
queue. Two FIFO sends with the same deduplication key must yield one job
before the next distinct message.

The runner stops both servers and removes their state. ElasticMQ exercises
the SQS protocol locally. AWS account permissions, production signing
enforcement and managed redrive tasks require separate verification.
