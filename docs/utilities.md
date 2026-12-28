# Dates, lotteries and strings

The scaffold includes [dates.vel](../starter/dates.vel) and [strings.vel](../starter/strings.vel). Import either module from a Vela Web handler, job or command. Operations that parse, allocate variable output or reject invalid arguments return a `Result`. Propagate failures with `?` or inspect `.ok` before using `.value`.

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

## Verification

Run `python3 -B packages/vela-web/test_utilities.py` from the repository root. Tests compile a temporary application, use an isolated loopback server and exercise calendar, clock, lottery, Unicode and bounds behavior.
