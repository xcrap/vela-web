# Redis commands and notifications

Use [the Redis connection settings](services.md#redis-data-structures) and choose a trusted scope for each group of related keys. Every key and channel receives the prefix `vela:data:{namespace:scope}:`. A colon or a hash tag inside an application key cannot change its prefix or cluster slot. Protect the server and its channels with Redis ACLs as well.

## Work with multiple keys

`redis.command` accepts a single JSON array containing a command name followed by string arguments. Use application-chosen commands and keys. Quote dynamic values with `json.quote`. Vela returns text for individual strings and numbers, JSON arrays for collections and the text `null` for a missing value. Use `redis.get` to distinguish a missing key from the literal string `null`.

```vela
import redis
import json

fn rememberLocation(city: string, region: string) -> Result {
    redis.command("shop", "[\"MSET\",\"city\"," + json.quote(city) +
        ",\"region\"," + json.quote(region) + "]")?
    return redis.command("shop", "[\"MGET\",\"city\",\"region\"]")
}
```

The same commands work in pipelines and transactions. `MGET`, `MSET`, `MSETNX`, `SUNION`, `SINTER`, `SDIFF`, `DEL`, `EXISTS` and `UNLINK` accept up to 64 keys per command. `SMOVE`, `RPOPLPUSH` and `RENAMENX` scope both source and destination. The [command list](../native/services_redis_data.m) also covers single-key strings, counters, hashes, lists, sets and sorted sets.

Typed helpers include `get`, `set`, `setEx` with a positive lifetime in seconds, `setNx`, `exists`, `ttl`, `incr` and `decr`. Counter and TTL results are signed decimal strings. Redis returns a TTL of `-1` for a persistent key and `-2` for a missing key.

## Apply a conditional plan

Use `redis.whenEqual` to run a plan only when a string key matches an expected value. Use `redis.whenMissing` to run it only when the key is absent. Both return the JSON array of replies on success or the text `null` when the guard fails.

```vela
import redis

fn approve() -> Result {
    return redis.whenEqual("shop", "status", "waiting",
        "[[\"SET\",\"status\",\"approved\"],[\"INCR\",\"approvals\"]]")
}
```

A fixed Lua script runs the comparison and commands atomically. The guard and plan can reference up to 128 keys in total, counting repeated keys. Redis must permit `EVAL` and each command. Application values travel separately from the Lua source. Arbitrary Lua and administrative commands are excluded. As with Redis transactions, an execution error may leave earlier writes in place. Check state before retrying.

## Wait for a message or list item

On standalone Redis, `redis.publish(scope, channel, message)` returns the number of subscribers. `redis.subscribe(scope, channel)` opens a private connection, waits for one message and closes. It fails if no message arrives before the five-second connection and exchange deadline. Redis drops messages sent without a subscriber. For delivery across restarts use [queued jobs](services.md).

`redis.blpop(scope, key, ms)` and `redis.brpop(scope, key, ms)` remove the first or last item. Choose a wait of 1 to 3,000 milliseconds. A timeout returns a failure. Empty text is a valid item. If the connection fails after submitting a pop, the server may have removed the item.

Run waits in dedicated workers since each occupies the calling worker. Blocking pops and Pub/Sub are unavailable in clusters, pipelines, transactions and conditional plans. The [integration tests](../test_redis_extended.py) use disposable Redis with verified TLS and synthetic credentials.
