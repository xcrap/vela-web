# Verify Meilisearch locally

Use the Vela Web build prerequisites, Python 3, OpenSSL and an executable
[Meilisearch 1.60.2](https://github.com/meilisearch/meilisearch/releases/tag/v1.60.2)
for your platform. The check has run on macOS and Debian 13 on ARM64.
From the Vela checkout, set the absolute path to the executable and run

```sh
export VELA_TEST_MEILISEARCH=/absolute/path/to/meilisearch
./vela web providers:verify search
```

For the standalone check, run `python3 -B integrations/search.py` from
`packages/vela-web` with the same environment variable. The script prints a
JSON result and exits nonzero if the executable is missing or a check fails.

The runner starts a fresh server on a random loopback port with analytics
disabled and a temporary HTTPS certificate. It generates an admin key for
setup, then passes the compiled [Vela client](search/main.vel) two keys
scoped to the `books` index. The runner ignores existing provider settings
and removes its temporary database, keys and certificates on exit.

The client publishes synthetic SQLite rows through `ormsearch.indexPage`.
The check confirms that private rows and columns stay out of the index and
the search key cannot delete documents. It checks Unicode pagination,
partial updates that keep existing fields, replacements that remove omitted
fields and deletion of a single record. Each write must reach a successful
`ormsearch.task` result before the next query.
