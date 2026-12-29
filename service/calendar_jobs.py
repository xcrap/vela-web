"""Calendar schedules share the same write transaction as interval jobs."""

from datetime import datetime
from functools import lru_cache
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


def dispatch(db, now):
    # Only examine each zone once per tick. The local date also fences a repeated
    # hour at the end of DST. A missed wall time is skipped, never backfilled.
    count = 0
    for zone, in db.execute('SELECT DISTINCT zone FROM _vx_calendar'):
        try:
            tz = timezone(zone)
        except ValueError:
            # A scheduler may have different tzdata from the registering host.
            warn_unavailable(zone)
            continue
        instant = datetime.fromtimestamp(now, tz)
        date = instant.date().isoformat()
        due = db.execute("""SELECT task,name,payload FROM _vx_calendar
            WHERE zone=? AND clock=? AND instr(days,?)>0 AND monthday IN (0,?)
            AND (last_day IS NULL OR last_day<?) ORDER BY task""",
            (zone, instant.strftime('%H:%M'), str(instant.isoweekday()), instant.day, date)).fetchall()
        for key, name, payload in due:
            count += db.execute("""INSERT INTO _vx_jobs(name,payload,dedupe)
                VALUES (?,?,?) ON CONFLICT DO NOTHING""", (name, payload, 'calendar:' + key)).rowcount
            db.execute("UPDATE _vx_calendar SET last_day=? WHERE task=?", (date, key))
    return count
