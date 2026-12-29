"""Private per-host outbox for standard SQS delays beyond 15 minutes."""

from contextlib import closing
import json
import sqlite3
from uuid import uuid4


def stage(database, url, messages):
    pending = []
    for message in messages:
        delay = message.get("DelaySeconds", 0)
        if not 900 < delay <= 31536000:
            raise ValueError("Submit long SQS delays separately from short delays")
        job = json.loads(message["MessageBody"])
        pending.append((url, job["name"], job["payload"], job["timeout"], delay))
    with closing(sqlite3.connect(database)) as db, db:
        db.executemany("""INSERT INTO _vx_sqs_delays(destination,name,payload,timeout,due)
                       VALUES (?,?,?,?,unixepoch()+?)""", pending)
    print(f"Scheduled {len(pending)} SQS submission(s)")


def manage(database, url, args):
    with closing(sqlite3.connect(database)) as db, db:
        if args.command == "queue:scheduled":
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT id,name,due,claimed FROM _vx_sqs_delays WHERE destination=?
                               ORDER BY claimed IS NULL,due,id LIMIT 100""", (url,))
            print(json.dumps([dict(row) for row in rows]))
            return
        if args.command == "queue:unschedule":
            changed = db.execute("""DELETE FROM _vx_sqs_delays WHERE destination=? AND id=?
                                    AND claimed IS NULL""", (url, args.id))
        else:
            # Do not let an operator release an in-flight network call. The
            # identifier and destination must still match the inspected row.
            action = "DELETE FROM" if args.accepted else "UPDATE"
            clear = "" if args.accepted else " SET claim=NULL, claimed=NULL"
            changed = db.execute(f"""{action} _vx_sqs_delays{clear}
                                   WHERE destination=? AND id=? AND claimed <= unixepoch()-300""", (url, args.id))
        if not changed.rowcount:
            raise ValueError("Expected a pending submission or a claim at least five minutes old")


def release(database, url, deliver):
    # A worker that dies after the claim may already have reached SQS. Keep
    # the row for reconciliation. Never automatically repeat that send.
    token = str(uuid4())
    with closing(sqlite3.connect(database)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT id,name,payload,timeout FROM _vx_sqs_delays
                             WHERE destination=? AND claimed IS NULL AND due<=unixepoch()
                             ORDER BY due,id LIMIT 1""", (url,)).fetchone()
            if not row:
                return False
            db.execute("UPDATE _vx_sqs_delays SET claimed=unixepoch(),claim=? WHERE id=?", (token, row[0]))
        try:
            deliver(*row[1:])
        except ValueError:
            raise ValueError(f"SQS submission {row[0]} unconfirmed. Reconcile before retrying.") from None
        with db:
            if not db.execute("DELETE FROM _vx_sqs_delays WHERE id=? AND claim=?", (row[0], token)).rowcount:
                raise ValueError(f"SQS submission {row[0]} claim changed. Check delivery.")
    return True
