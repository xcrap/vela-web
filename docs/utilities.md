# Dates, lotteries, strings and fixtures

The scaffold includes [dates.vel](../starter/dates.vel), [strings.vel](../starter/strings.vel) and the [synthetic fixture](#synthetic-fixtures) modules. Import any of them from a Vela Web handler, job or command. Operations that parse, allocate variable output or reject invalid arguments return a `Result`. Propagate failures with `?` or inspect `.ok` before using `.value`.

## Dates

Use Unix seconds in UTC for stored instants. `dates.now()` returns seconds, `dates.nowMs()` returns milliseconds, and `dates.iso(timestamp)` produces UTC text. `dates.parse` returns the whole-second timestamp as decimal text. Apply `dates.seconds` to a successful result to get a `u64`. This conversion expects checked decimal text and stops execution on malformed input. Use `parse` to check external dates first.

```vela
import dates

fn nextDay(input: string) -> Result {
    instant = dates.seconds(dates.parse(input)?)
    tomorrow = dates.seconds(dates.add(instant, "day", 1, "Atlantic/Azores")?)
    return dates.format(tomorrow, "Atlantic/Azores", "yyyy-MM-dd HH:mm:ss XXX")
}
```

Accepted input includes `2024-02-29` (midnight UTC), `2024-02-29T15:40:00Z` and `2024-02-29T14:40:00.500-01:00`. Date-times require an explicit offset. Up to nine fractional digits are accepted and discarded. Invalid dates, offsets beyond 14 hours and instants outside 1970–9999 UTC fail. A format uses Foundation date patterns and the POSIX locale. Choose a named time zone such as `America/New_York`.

- `dates.add(timestamp, unit, amount, zone)` and `dates.subtract(timestamp, unit, amount, zone)` return decimal seconds. Calendar units are `year`, `month`, `week` and `day`. The units `hour`, `minute` and `second` measure elapsed time. Adding one calendar day at a daylight-saving transition can move the clock by 23 or 25 hours.
- `dates.startOfDay(timestamp, zone)` and `dates.endOfDay(timestamp, zone)` return the first and last whole second of the local day as decimal text.
- `dates.difference(a, b)` returns the absolute distance in seconds. `dates.between(value, first, last)` includes both endpoints.

## Test clocks and pauses

`VELA_ENV=testing` enables a virtual clock for the active request or standalone command. `web test` sets this environment for its isolated HTTP server. The clock starts on real time. Freezing it also affects `support.unixTime()`. Request completion discards the override, including when a worker handles subsequent requests.

```vela
dates.freezeAt(900)?
dates.pause(1250)?
print(text(dates.nowMs()))
dates.advance(2)?
dates.rewind(3)?
dates.reset()?
```

The example prints `901250`. Freeze, advance and rewind use seconds. Reset restores real time. These four operations fail outside testing. `dates.pause(milliseconds)` accepts 0–5000 milliseconds. During tests it advances the virtual clock immediately. Elsewhere it blocks the calling worker. Prefer a workflow sleep for longer delays. The test clock leaves system time, authentication expiry, database clocks, scheduled jobs and worker deadlines unchanged.

## Lottery draws

Import [lottery](../starter/lottery.vel) to draw once for a visit. For example, `lottery.draw(1, 20)` returns true with a one-in-twenty probability. The total must be between 1 and 4,294,967,295. More wins than draws or an invalid total returns false. Use a [feature flag](services.md) if the decision should stay the same for one person.

To exercise both branches, set the outcomes inside a test handler or command. These controls require `VELA_ENV=testing`.

```vela
lottery.fix("[true, false]")?
if !lottery.draw(1, 20) { fail("Expected the first offer") }
if lottery.draw(1, 20) { fail("Expected no second offer") }
```

As in [Laravel Rust's lottery tests](https://laravel.com/rust/docs/lottery), the next draws consume the sequence in order. Supply a JSON array with 1 to 256 booleans in at most 4 KiB. Normal draws resume when it runs out. Use `lottery.alwaysWin()?` or `lottery.alwaysLose()?` to pin all valid draws until `lottery.reset()?`. Overrides also affect `support.chance` in the same request or command. A new request starts with independent random draws.

## Unicode text

```vela
import strings

fn label(input: string) -> Result {
    words = strings.squish(input)?
    parts = strings.split(words, " ")?
    return strings.join(parts, " · ")
}
```

| Operation | Behavior |
| --- | --- |
| `length(text)`, `take(text, n)`, `reverse(text)` | Count, take or reverse user-perceived characters. The language's `.len` still counts UTF-8 bytes. |
| `upper`, `lower`, `title`, `trim`, `squish` | Change case, trim surrounding whitespace or collapse runs of whitespace to one space. |
| `snake`, `kebab`, `camel`, `studly`, `slug` | Transform word boundaries or produce a transliterated URL slug. |
| `startsWith(text, prefix)`, `endsWith(text, suffix)` | Return booleans using exact UTF-8 comparison. |
| `split(text, delimiter)`, `join(arrayJson, separator)` | Split into a JSON string array preserving empty parts, or join up to 4096 strings. |
| `before(text, delimiter)`, `after(text, delimiter)` | Use the first literal match. Return the original text if absent. |
| `replace(text, match, replacement)` | Replace literal, non-overlapping matches. An empty match or delimiter fails. |
| `mask(text, symbol, start, count)` | Replace characters from a zero-based offset. The count clips at the end. |
| `padLeft(text, width, fill)`, `padRight`, `padBoth` | Pad to a minimum character count. Centering puts an odd extra character on the right. |
| `uuid()`, `isUuid(value)`, `random(length)` | Create a lowercase UUID, validate a UUID or return up to 4096 random ASCII letters and digits. |

For example, `strings.mask("A👨‍👩‍👧éB", "*", 1, 2)?` returns `A**B`. Masking and padding require one composed character of up to 64 UTF-16 units. Transform inputs are limited to 65,536 UTF-8 bytes each. Padding widths are limited to 65,536. Expanding operations check output size before joining repeated values. This module uses the platform's Unicode segmentation and case mappings.

## Synthetic fixtures

[faker.vel](../starter/faker.vel) and its companion modules derive test data from a `seed` and a row `index`. A pair always gives the same value, regardless of call order or process, so a split batch matches the whole. Each helper draws from its own part of the row, so fields in one row vary independently. The values are predictable. Use them only for fixtures, never for passwords, tokens or keys.

```vela
import json
import faker
import fakerFormats
import fakerPlaces
import fakerTime

fn customer(seed: u64, index: u64) -> Result {
    return success("{\"id\":" + json.quote(fakerFormats.uuid(seed, index)?) +
        ",\"email\":" + json.quote(faker.namedEmail(seed, index)?) +
        ",\"company\":" + json.quote(fakerPlaces.company(seed, index)?) +
        ",\"plan\":" + json.quote(faker.weighted(seed, index, "{\"free\":7,\"team\":2,\"enterprise\":1}")?) +
        ",\"joined\":" + json.quote(fakerTime.between(seed, index, "2024-01-01", "2024-12-31T23:59:59Z")?) + "}")
}
```

| Module | Helpers, each taking `seed` and `index` first unless shown |
| --- | --- |
| `faker` | `number`, `unique`, `pick`, `choose`, `weighted`, `chance`, `firstName`, `lastName`, `name`, `username`, `email`, `namedEmail`, `person`, `profile`, `sample`, `draw(seed, index, part)`, `padded(value, width)` |
| `fakerText` | `word`, `words(…, count)`, `sentence(…, words)`, `paragraph(…, sentences)`, `title(…, words)`, `slug` |
| `fakerFormats` | `uuid`, `hex(…, digits)`, `color`, `ipv4`, `ipv6`, `domain`, `url`, `phone`, `amount(…, low, high, places)`, `serial(prefix, index, width)`, `code(…, prefix, width)`, `pattern(…, template)` |
| `fakerTime` | `instant`, `dateTime`, `date`, `between`, `timeOfDay`, `after`, plus `utc(text)`, `iso(seconds)` and `day(seconds)` |
| `fakerPlaces` | `street`, `city`, `region`, `postcode`, `country`, `address`, `company`, `department`, `jobTitle` |

Each companion module imports `faker`, and `fakerFormats` also imports `fakerText`. Copy those files together if you assemble an application without the scaffold. Helpers that cannot fail return plain values: `sample`, `draw`, `email`, `padded`, `ipv4` and `postcode`. `chance` returns `Result<bool>`, while `number`, `unique`, `instant`, `after` and `utc` return `Result<u64>`. All other helpers return text or JSON in a `Result`.

### Choices and unique values

- `number(seed, index, low, high)` includes both bounds. `chance(seed, index, percent)` accepts 0 to 100.
- `pick(seed, index, choices)` selects from a nonempty JSON array of strings up to 64 KiB. `choose(seed, index, choices, count)` selects `count` distinct array positions and returns a JSON array of their strings in drawn order. Repeated inputs can produce repeated strings.
- `weighted(seed, index, weights)` takes an object such as `{"active":8,"suspended":1}`. It accepts up to 1,024 integer weights from 0 to 1,000,000 with a positive total. A zero weight is never chosen.
- `unique(seed, index, low, high)` gives distinct values for indexes from 0 through `high - low`. A keyed permutation gives the order, so consecutive values look unrelated. A larger index fails instead of repeating a value. The full `u64` range returns `sample`.
- `email` is unique for each seed and index. `username`, `namedEmail`, `slug`, `domain`, `url` and `serial` include the index, so they never repeat within one index range. `uuid` never repeats for one seed. `code(seed, index, "ORD-", 5)` draws distinct codes from `unique` over 10<sup>5</sup> values. Names, words, places and other picks may repeat.
- `draw(seed, index, part)` supplies an independent value for a custom field. Parts below 64 belong to the built-in helpers, so use 64 or higher.

### Formats and safety

Generated contact details use reserved or fictional ranges. Email addresses end in `@example.test`, domains end in `.example`, IPv4 addresses come from the RFC 5737 documentation networks, and IPv6 addresses come from `2001:db8::/32`. Phone numbers follow the form `+1-202-555-0142`, using the fictional 555-0100 to 555-0199 block. `uuid` uses the version 4 layout. Places and companies are invented combinations, although a real one may share the same name by chance. The pieces of `address` match `street`, `city`, `region`, `postcode` and `country` for the same seed and index.

`amount(seed, index, 199, 9999, 2)` returns a decimal between `1.99` and `99.99` from inclusive minor units. It supports up to nine places. `serial("INV-", 42, 6)` returns `INV-000042`. Digits widen past the width rather than wrapping. `pattern(seed, index, "??-####")` replaces `#` with a digit, `?` with a lowercase letter and `*` with either one. It copies all other bytes from templates of up to 1 KiB. `words` and `title` accept 1 to 64 and 1 to 16 words. `paragraph` accepts 1 to 16 sentences of 6 to 12 words, and `hex` produces 1 to 4,096 digits.

### Dates and times

These helpers use UTC Unix seconds from 1970 through `9999-12-31T23:59:59Z`, the same range as `dates`. They never read the clock, so the [test clock](#test-clocks-and-pauses) does not affect them.

- `instant(seed, index, first, last)` returns seconds within the inclusive range. `dateTime` formats it as `2024-02-29T15:40:09Z`.
- `date(seed, index, first, last)` returns `YYYY-MM-DD`. Every calendar day the range touches is equally likely.
- `between(seed, index, first, last)` accepts `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SSZ` bounds. A date alone means midnight.
- `timeOfDay(seed, index, first, last)` takes seconds after midnight, from 0 to 86,399, and returns `HH:MM:SS`.
- `after(seed, index, start, span)` returns an instant from `start` through `start + span`. For example, use it to make `updated_at` follow `created_at`.
- `utc(text)` parses the same two formats strictly. `iso(seconds)` formats a UTC timestamp ending in `Z`. `day(seconds)` returns the UTC date.

### Foreign keys in factories

[ormfactory.vel](../starter/ormfactory.vel) assigns related rows without implicit database IDs. `forParents(factory, key, parents, count)` gives the next `count` template positions the first parent, then the second, and so on. It starts again after the last parent. `forParentsWith(factory, key, parents, count, choose)` lets a checked callback choose a parent's zero-based position. The callback receives the absolute row index and the parent count.

Parents can be model rows with an `id`, such as the result of `orm.all`. They can also be a plain array of integer or text keys, such as the result of `orm.pluck`. Each key follows the [`forParent`](database.md#seeded-states-and-related-rows) rules. The list can be up to 1 MiB. Each assignment is merged into the current sequence states, replacing an earlier value for that key, and the result holds exactly `count` states. Apply it after `startingAt`, `sequence` and `sequenceWith`. Later `state` overrides still take precedence. Order the parent query so assignments repeat.

```vela
import json
import faker
import fakerText
import orm
import ormfactory

fn comments(db: string, seed: u64) -> Result {
    base = ormfactory.define("comments", "{\"id\":\"{index}\"}")
    texts = ormfactory.sequenceWith(base, 30, fn[seed](index) {
        return success("{\"body\":" + json.quote(fakerText.sentence(seed, index, 8)?) + "}")
    })?
    posts = orm.pluck(orm.orderBy(orm.table(db, "posts"), "id", false), "id")?
    linked = ormfactory.forParentsWith(texts, "post_id", posts, 30, fn[seed](index, total) {
        return faker.number(seed, index, 0, total - 1)
    })?
    return ormfactory.create(db, linked, 30)
}
```

The callback draws from the absolute index, so a batch that starts at row 16 assigns the same posts as rows 16 to 30 of the full batch. Apply `forParentsWith` again with another key and seed to add a second foreign key.

## Verification

Run `python3 -B packages/vela-web/test_utilities.py` from the repository root. Tests compile a temporary application, use an isolated loopback server and exercise calendar, clock, lottery, Unicode and bounds behavior.

`python3 -B packages/vela-web/test_faker.py` compiles a synthetic program and compares each generator with an independent Python reference. It also checks repeat runs, split batches, unique ranges and rejected inputs. It then writes a temporary SQLite graph and verifies its foreign keys with `PRAGMA foreign_key_check`.
