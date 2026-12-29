"""Calendar schedules share the same write transaction as interval jobs."""

from datetime import datetime
from functools import lru_cache
import json
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def timezone(name):
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError(f"Unknown schedule timezone {name!r}") from None


def register(args, db):
    timezone(args.timezone)
    db.execute("""INSERT INTO _vx_calendar(task,name,payload,clock,zone,days,monthday) VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(task) DO UPDATE SET name=excluded.name,payload=excluded.payload,clock=excluded.clock,
        zone=excluded.zone,days=excluded.days,monthday=excluded.monthday""",
        (args.task, args.name, args.payload, args.clock, args.timezone, args.days, args.day_of_month))


@lru_cache(maxsize=64)
def warn_unavailable(zone):
    print(f"Skipping schedules in unavailable timezone {zone!r}", file=sys.stderr)


def local_times(zones, now):
    # Redis supplies UTC time. Scheduler hosts supply their own time zone data.
    for zone in zones:
        try:
            tz = timezone(zone)
        except ValueError:
            # A scheduler may have different tzdata from the registering host.
            warn_unavailable(zone)
            continue
        instant = datetime.fromtimestamp(now, tz)
        yield zone, (instant.date().isoformat(), instant.strftime('%H:%M'),
                     str(instant.isoweekday()), instant.day)


def tick_remote(call):
    # If Redis crosses a minute boundary during conversion, the function
    # rejects the stale sample before writing. Never repeat an ambiguous write.
    for _ in range(2):
        snapshot = call("schedule:clock")
        if not snapshot:
            raise ValueError("Update Redis queue functions with queue:install")
        sample = json.loads(snapshot)
        zones = dict(local_times(sample["zones"], sample["now"]))
        count = call("schedule:run", sample["now"], json.dumps(zones))
        if count != "stale":
            return count
    raise ValueError("Redis scheduler clock changed twice during a single tick")


def dispatch(db, now):
    # Only examine each zone once per tick. The local date also fences a repeated
    # hour at the end of DST. A missed wall time is skipped, never backfilled.
    count = 0
    zones = (zone for zone, in db.execute('SELECT DISTINCT zone FROM _vx_calendar'))
    for zone, (date, clock, weekday, monthday) in local_times(zones, now):
        due = db.execute("""SELECT task,name,payload FROM _vx_calendar
            WHERE zone=? AND clock=? AND instr(days,?)>0 AND monthday IN (0,?)
            AND (last_day IS NULL OR last_day<?) ORDER BY task""",
            (zone, clock, weekday, monthday, date)).fetchall()
        for key, name, payload in due:
            count += db.execute("""INSERT INTO _vx_jobs(name,payload,dedupe)
                VALUES (?,?,?) ON CONFLICT DO NOTHING""", (name, payload, 'calendar:' + key)).rowcount
            db.execute("UPDATE _vx_calendar SET last_day=? WHERE task=?", (date, key))
    return count
