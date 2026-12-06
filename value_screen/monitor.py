"""Track holdings, refresh price comparisons, and reserve thesis reviews."""

import argparse
from datetime import timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3

from .decision import recheck
from .evidence import _database, _digest, _utc, dossier
from .inputs import named, timestamp
from .research import _json
from .screen import MARKET
from .sec_import import _filings
from .valuation import amount


KINDS = {"holding", "watchlist", "inactive"}
EVENT_KINDS = {"material_change", "filing_release"}
REVIEW_INTERVAL = timedelta(days=365)
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS tracked_issuers (
        issuer_id TEXT NOT NULL, recorded_at TEXT NOT NULL,
        decision_id TEXT NOT NULL REFERENCES investment_decisions(decision_id),
        kind TEXT NOT NULL, resolved_events TEXT NOT NULL,
        PRIMARY KEY (issuer_id, recorded_at)
    )""",
    """CREATE TABLE IF NOT EXISTS thesis_events (
        issuer_id TEXT NOT NULL, event_id TEXT NOT NULL, available_at TEXT NOT NULL,
        details TEXT NOT NULL, PRIMARY KEY (issuer_id, event_id)
    )""",
    """CREATE TABLE IF NOT EXISTS monitor_quotes (
        issuer_id TEXT NOT NULL, available_at TEXT NOT NULL, details TEXT NOT NULL,
        PRIMARY KEY (issuer_id, available_at)
    )""",
    """CREATE TABLE IF NOT EXISTS review_reserve_cycles (
        cycle TEXT PRIMARY KEY, capacity INTEGER NOT NULL, last_run TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reserved_reviews (
        cycle TEXT NOT NULL REFERENCES review_reserve_cycles(cycle), issuer_id TEXT NOT NULL,
        reserved_at TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY (cycle, issuer_id)
    )""",
)


def _initialize(db):
    for statement in SCHEMA:
        db.execute(statement)


def _stamp(instant):
    if instant.utcoffset() is None:
        raise ValueError("monitor timestamps require a UTC offset")
    return instant.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _version(db, issuer, cutoff):
    return db.execute(
        """SELECT kind, decision_id, resolved_events, recorded_at
           FROM tracked_issuers WHERE issuer_id = ? AND recorded_at <= ?
           ORDER BY recorded_at DESC LIMIT 1""", (issuer, cutoff),
    ).fetchone()


def track(database, decision_id, kind, as_of, *, resolve=()):
    if kind not in KINDS:
        raise ValueError("tracking kind must be holding, watchlist, or inactive")
    cutoff = _stamp(as_of)
    with _database(database, write=True) as db:
        _initialize(db)
        row = db.execute(
            "SELECT issuer_id, details FROM investment_decisions WHERE decision_id = ?", (decision_id,)
        ).fetchone()
        if row is None:
            raise ValueError("unknown saved investment decision")
        issuer, details = row
        decision = json.loads(details)
        if timestamp(decision["as_of"]) > as_of:
            raise ValueError("saved decision was unavailable on the tracking date")
        previous = _version(db, issuer, "9999")
        if previous and previous[3] > cutoff:
            raise ValueError("tracking changes must be recorded in chronological order")
        resolved = set(json.loads(previous[2])) if previous else set()
        for event_id in set(resolve) - resolved:
            event = db.execute(
                "SELECT available_at FROM thesis_events WHERE issuer_id = ? AND event_id = ?",
                (issuer, event_id),
            ).fetchone()
            review = decision["review"]
            if event is None or review is None or timestamp(review["reviewed_at"]) < timestamp(event[0]):
                raise ValueError("resolving an event requires a dated review at or after the event")
            resolved.add(event_id)
        archived = _json(sorted(resolved))
        if previous and previous[3] == cutoff and previous[:3] != (kind, decision_id, archived):
            raise ValueError("tracking timestamp already has a different record")
        db.execute("INSERT OR IGNORE INTO tracked_issuers VALUES (?, ?, ?, ?, ?)",
                   (issuer, cutoff, decision_id, kind, archived))
    return {"issuer_id": issuer, "kind": kind, "decision_id": decision_id,
            "recorded_at": cutoff, "resolved_events": sorted(resolved)}


def _store_event(db, issuer, record):
    event = {key: named(record, key) for key in ("kind", "summary", "source")}
    if event["kind"] not in EVENT_KINDS:
        raise ValueError("event kind must be material_change or filing_release")
    event["available_at"] = _utc(record, "available_at")
    event["event_id"] = _digest(event)
    db.execute("INSERT OR IGNORE INTO thesis_events VALUES (?, ?, ?, ?)",
               (issuer, event["event_id"], event["available_at"], _json(event)))
    return event


def record_event(database, issuer, record):
    with _database(database, write=True) as db:
        _initialize(db)
        if _version(db, issuer, "9999") is None:
            raise ValueError("issuer has no holdings or watchlist history")
        return _store_event(db, issuer, record)


def _read_filings(db, issuer, cache, reviewed, as_of):
    if cache is None:
        return None
    if not re.fullmatch(r"[0-9]{10}", issuer) or not int(issuer):
        return "missing_sec_cik"
    path = Path(cache) / f"CIK{issuer}-submissions.json"
    try:
        filings = json.loads(path.read_text(encoding="utf-8"))
        if int(filings["cik"]) != int(issuer):
            raise ValueError("issuer does not match SEC cache")
        releases = _filings(filings)
    except FileNotFoundError:
        return "missing_cached_submissions"
    except (OSError, KeyError, TypeError, ValueError):
        return "invalid_cached_submissions"
    for accession, (form, _, accepted) in releases.items():
        if form in {"10-K", "10-K/A", "10-Q", "10-Q/A"} and reviewed < accepted <= as_of:
            _store_event(db, issuer, {
                "kind": "filing_release", "summary": f"SEC accepted a {form} filing.",
                "available_at": accepted.isoformat(),
                "source": (f"https://www.sec.gov/Archives/edgar/data/{int(issuer)}/"
                           f"{accession.replace('-', '')}/{accession}-index.htm"),
            })
    return None


def _store_quotes(db, quotes, cutoff):
    for issuer, quote in quotes.items():
        if _version(db, issuer, cutoff) is None:
            raise ValueError(f"{issuer} was not tracked at the monitoring cutoff")
        available_at = _utc(quote, "available_at")
        if quote["currency"] != "USD" or amount(quote, "price", minimum=0) == 0:
            raise ValueError("quote must be a positive USD price")
        named(quote, "source")
        contents = _json({**quote, "available_at": available_at})
        db.execute("INSERT OR IGNORE INTO monitor_quotes VALUES (?, ?, ?)",
                   (issuer, available_at, contents))
        existing = db.execute("SELECT details FROM monitor_quotes WHERE issuer_id = ? AND available_at = ?",
                              (issuer, available_at)).fetchone()
        if existing[0] != contents:
            raise ValueError(f"{issuer} has a different quote at the same timestamp")


def _latest_quote(db, issuer, cutoff, saved_quote):
    row = db.execute(
        """SELECT details FROM monitor_quotes WHERE issuer_id = ? AND available_at <= ?
           ORDER BY available_at DESC LIMIT 1""", (issuer, cutoff),
    ).fetchone()
    updated = json.loads(row[0]) if row else None
    if updated and (not saved_quote or timestamp(updated["available_at"]) >= timestamp(saved_quote["available_at"])):
        return updated
    return saved_quote


def _view(db, database, issuer, version, cutoff, as_of, cache):
    kind, decision_id, resolved, _ = version
    details = db.execute("SELECT details FROM investment_decisions WHERE decision_id = ?",
                         (decision_id,)).fetchone()[0]
    saved = json.loads(details)
    quote = _latest_quote(db, issuer, cutoff, saved["quote"])
    original_review = saved["review"]
    reviewed = timestamp(original_review["reviewed_at"] if original_review else saved["as_of"])
    annual_review = reviewed + REVIEW_INTERVAL
    due_at = min(annual_review, timestamp(original_review["valid_until"])) if original_review else reviewed
    gap = _read_filings(db, issuer, cache, reviewed, as_of)
    cleared = set(json.loads(resolved))
    events = [
        json.loads(details) for event_id, details in db.execute(
            """SELECT event_id, details FROM thesis_events WHERE issuer_id = ? AND available_at <= ?
               ORDER BY available_at, event_id""", (issuer, cutoff),
        ) if event_id not in cleared
    ]
    record = dossier(database, saved["cycle"], issuer)
    result = recheck(record, saved, quote, as_of)
    original_evidence = set(saved["evidence_ids"])
    new_challenges = [
        entry["evidence_id"] for entry in record["evidence"]
        if entry["direction"] == "challenges" and entry["evidence_id"] not in original_evidence
        and timestamp(entry["retrieved_at"]) <= as_of
    ]
    if any(entry["kind"] == "material_change" for entry in events) or new_challenges:
        trigger = "material_change"
        reason = "Reassess the recorded business change against the thesis."
    elif events:
        trigger = "filing_release"
        reason = "Review the new filing and update the assumptions it affects."
    elif result["assessment_id"] != saved["assessment_id"]:
        trigger = "evidence_changed"
        reason = "Review the updated evidence assessment before using the valuation."
    elif as_of >= due_at:
        trigger = "review_due"
        reason = "Refresh the dated thesis review and valuation."
    else:
        trigger = None
        reason = result["reason"]
    return {
        "issuer_id": issuer, "ticker": record["job"]["ticker"], "kind": kind,
        "decision_id": decision_id, "research_cycle": saved["cycle"], "prior_action": saved["action"],
        "action": "needs_research" if trigger else result["action"], "reason": reason,
        "next_review_at": _stamp(due_at), "review_trigger": trigger,
        "thesis_review_trigger": original_review.get("review_trigger") if original_review else None,
        "valuation_stale": trigger is not None,
        "review_price": None if trigger else result["review_price"], "quote": result["quote"],
        "open_events": events, "new_challenge_ids": sorted(new_challenges), "filing_check_gap": gap,
        "review_task": None,
    }


def _reserve(db, views, cycle, cutoff, budget):
    db.execute("INSERT OR IGNORE INTO review_reserve_cycles VALUES (?, ?, ?)", (cycle, budget, cutoff))
    capacity, last_run = db.execute(
        "SELECT capacity, last_run FROM review_reserve_cycles WHERE cycle = ?", (cycle,),
    ).fetchone()
    if capacity != budget or cutoff < last_run:
        raise ValueError("use the saved cycle's budget and run in chronological order")
    db.execute("UPDATE review_reserve_cycles SET last_run = ? WHERE cycle = ?", (cutoff, cycle))
    reserved = dict(db.execute("SELECT issuer_id, reserved_at FROM reserved_reviews WHERE cycle = ?", (cycle,)))
    order = {"material_change": 0, "filing_release": 1, "evidence_changed": 2, "review_due": 3}
    pending = sorted(
        (view for view in views if view["review_trigger"]),
        key=lambda view: (order[view["review_trigger"]], view["kind"] != "holding", view["issuer_id"]),
    )
    for view in pending:
        issuer = view["issuer_id"]
        if issuer not in reserved and len(reserved) < capacity:
            db.execute("INSERT INTO reserved_reviews VALUES (?, ?, ?, ?)",
                       (cycle, issuer, cutoff, view["review_trigger"]))
            reserved[issuer] = cutoff
        view["review_task"] = {
            "status": "reserved" if issuer in reserved else "deferred",
            "reserved_at": reserved.get(issuer),
        }
    return {"capacity": capacity, "reserved": len(reserved), "remaining": capacity - len(reserved)}


def run_monitor(database, as_of, *, quotes=None, cache=None, review_budget=2):
    if type(review_budget) is not int or review_budget < 0:
        raise ValueError("review budget must be a nonnegative integer")
    cutoff = _stamp(as_of)
    cycle = as_of.astimezone(MARKET).strftime("%Y-%m")
    with _database(database, write=True) as db:
        _initialize(db)
        _store_quotes(db, quotes or {}, cutoff)
        issuers = db.execute(
            "SELECT DISTINCT issuer_id FROM tracked_issuers WHERE recorded_at <= ? ORDER BY issuer_id",
            (cutoff,),
        ).fetchall()
        views = []
        for (issuer,) in issuers:
            version = _version(db, issuer, cutoff)
            if version[0] != "inactive":
                views.append(_view(db, database, issuer, version, cutoff, as_of, cache))
        reserve = _reserve(db, views, cycle, cutoff, review_budget)
    return {"cycle": cycle, "as_of": cutoff, "review_reserve": reserve, "positions": views}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    enroll = commands.add_parser("track", help="track or stop tracking a saved decision")
    enroll.add_argument("decision_id")
    enroll.add_argument("--kind", choices=sorted(KINDS), required=True)
    enroll.add_argument("--as-of", required=True)
    enroll.add_argument("--resolve-event", action="append", default=[])
    event = commands.add_parser("event", help="record a material development for a tracked issuer")
    event.add_argument("issuer")
    event.add_argument("--record", type=Path, required=True)
    run = commands.add_parser("run", help="inspect current holdings and reserve thesis reviews")
    run.add_argument("--as-of", required=True)
    run.add_argument("--quotes", type=Path)
    run.add_argument("--sec-cache", type=Path)
    run.add_argument("--review-budget", type=int, default=2)
    for command in (enroll, event, run):
        command.add_argument("--db", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "track":
            report = track(args.db, args.decision_id, args.kind, timestamp(args.as_of), resolve=args.resolve_event)
        elif args.command == "event":
            report = record_event(args.db, args.issuer, json.loads(args.record.read_text(encoding="utf-8")))
        else:
            quotes = json.loads(args.quotes.read_text(encoding="utf-8")) if args.quotes else None
            report = run_monitor(args.db, timestamp(args.as_of), quotes=quotes,
                                 cache=args.sec_cache, review_budget=args.review_budget)
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, sqlite3.Error) as error:
        parser.exit(2, f"monitor: {error}\n")


if __name__ == "__main__":
    main()
