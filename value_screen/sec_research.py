"""Retrieve a bounded set of public SEC filings for an existing research queue."""

import argparse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .evidence import MAX_SOURCE_BYTES, SOURCE_LIMIT, _database
from .inputs import timestamp
from .research import show_cycle
from .sec_import import ACCESSION


MAX_ATTEMPTS_PER_URL = 3
REQUEST_WINDOW_SECONDS = 20
MAX_RUN_SECONDS = 1800
EVENT_ITEMS = {"1.01", "1.02", "2.02", "2.03", "2.04", "2.06", "8.01"}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS sec_collection_cycles (
           cycle TEXT PRIMARY KEY REFERENCES research_cycles(cycle), cutoff TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS sec_collection_sources (
           cycle TEXT NOT NULL, issuer_id TEXT NOT NULL, url TEXT NOT NULL,
           accession TEXT NOT NULL, form TEXT NOT NULL, published_at TEXT NOT NULL,
           position INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
           state TEXT NOT NULL DEFAULT 'planned',
           retry_at REAL NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0,
           document_sha256 TEXT REFERENCES research_documents(sha256),
           retrieved_at TEXT, error TEXT,
           PRIMARY KEY (cycle, issuer_id, url),
           FOREIGN KEY (cycle, issuer_id) REFERENCES research_jobs(cycle, issuer_id)
       )""",
    """CREATE TABLE IF NOT EXISTS sec_request_window (
           singleton INTEGER PRIMARY KEY CHECK (singleton = 1), next_request REAL NOT NULL
       )""",
)


def _utc(instant):
    return instant.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _candidate_sources(submissions, issuer, cutoff, question):
    if int(submissions["cik"]) != int(issuer):
        raise ValueError(f"submissions CIK does not match {issuer}")
    recent = submissions["filings"]["recent"]
    fields = ("form", "accessionNumber", "acceptanceDateTime", "primaryDocument")
    categories = {}
    groups = {"10-K": "annual", "10-Q": "quarterly", "8-K": "event"}
    items = recent.get("items", [""] * len(recent["form"]))
    for form, accession, accepted, document, item_text in zip(
        *(recent[field] for field in fields), items, strict=True
    ):
        if (form not in groups or not accepted or not ACCESSION.fullmatch(accession)
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*\.(?:html?|txt)", document, re.I)):
            continue
        if form == "8-K" and not EVENT_ITEMS.intersection(part.strip() for part in item_text.split(",")):
            continue
        available = timestamp(accepted)
        if not cutoff - timedelta(days=400) <= available <= cutoff:
            continue
        group = groups[form]
        candidate = (_utc(available), accession, form,
                     f"https://www.sec.gov/Archives/edgar/data/{int(issuer)}/"
                     f"{accession.replace('-', '')}/{document}")
        if group not in categories or candidate > categories[group]:
            categories[group] = candidate
    if question == "cash_shortfall":
        order = ("annual", "quarterly", "event")
    else:
        order = ("quarterly", "annual", "event")
    return [categories[group] for group in order if group in categories]


def _plan_sources(database, cycle, cutoff, cache):
    plan = show_cycle(Path(database), cycle)
    if cutoff < timestamp(plan["screen_cutoff"]):
        raise ValueError("collection cutoff must be at or after screening")
    rows, gaps = [], []
    for job in plan["jobs"]:
        issuer = job["issuer_id"]
        if not re.fullmatch(r"[0-9]{10}", issuer) or not int(issuer):
            gaps.append({"issuer_id": issuer, "reason": "issuer_has_no_sec_cik"})
            continue
        cached = Path(cache) / f"CIK{issuer}-submissions.json"
        try:
            submissions = json.loads(cached.read_text(encoding="utf-8"))
            sources = _candidate_sources(submissions, issuer, cutoff, job["question"]["kind"])
        except FileNotFoundError:
            gaps.append({"issuer_id": issuer, "reason": "missing_cached_submissions"})
            continue
        except (OSError, ValueError, TypeError, KeyError) as error:
            gaps.append({"issuer_id": issuer, "reason": "invalid_cached_submissions", "detail": str(error)})
            continue
        if not sources:
            gaps.append({"issuer_id": issuer, "reason": "no_matching_filings"})
        for position, (published, accession, form, url) in enumerate(sources, 1):
            rows.append((cycle, issuer, url, accession, form, published, position))

    with _database(database, write=True) as db:
        for declaration in SCHEMA:
            db.execute(declaration)
        db.execute("INSERT OR IGNORE INTO sec_request_window VALUES (1, 0)")
        db.execute("INSERT OR IGNORE INTO sec_collection_cycles VALUES (?, ?)", (cycle, _utc(cutoff)))
        saved = db.execute("SELECT cutoff FROM sec_collection_cycles WHERE cycle = ?", (cycle,)).fetchone()
        if saved[0] != _utc(cutoff):
            raise ValueError(f"SEC collection for {cycle} is already planned at another cutoff")
        existing = {row[0] for row in db.execute(
            "SELECT DISTINCT issuer_id FROM sec_collection_sources WHERE cycle = ?", (cycle,)
        )}
        db.executemany(
            """INSERT INTO sec_collection_sources
               (cycle, issuer_id, url, accession, form, published_at, position)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (row for row in rows if row[1] not in existing),
        )
    return [gap for gap in gaps if gap["issuer_id"] not in existing]


def _claim(database, cycle, now):
    with _database(database, write=True) as db:
        db.execute(
            """UPDATE sec_collection_sources SET state = 'retry', error = 'interrupted request'
               WHERE state = 'fetching' AND lease_until <= ?""", (now,)
        )
        next_request = db.execute("SELECT next_request FROM sec_request_window").fetchone()[0]
        if next_request > now:
            return None, next_request - now
        if db.execute("SELECT 1 FROM sec_collection_sources WHERE state = 'fetching' LIMIT 1").fetchone():
            return None, 0

        candidates = db.execute(
            """SELECT s.issuer_id, s.url, s.attempts, s.retry_at
               FROM sec_collection_sources s JOIN research_jobs j USING (cycle, issuer_id)
               WHERE s.cycle = ? AND s.state IN ('planned', 'retry')
               ORDER BY s.attempts, j.position, s.position""", (cycle,)
        ).fetchall()
        spent = dict(db.execute(
            "SELECT issuer_id, SUM(attempts) FROM sec_collection_sources WHERE cycle = ? GROUP BY issuer_id",
            (cycle,),
        ))
        for issuer, url, attempts, retry_at in candidates:
            source = db.execute(
                """SELECT document_sha256, retrieved_at FROM sec_collection_sources
                   WHERE url = ? AND state = 'archived' LIMIT 1""", (url,)
            ).fetchone()
            if source:
                db.execute(
                    """UPDATE sec_collection_sources SET state = 'archived', document_sha256 = ?,
                       retrieved_at = ?, error = NULL WHERE cycle = ? AND issuer_id = ? AND url = ?""",
                    (*source, cycle, issuer, url),
                )
                continue
            if (attempts >= MAX_ATTEMPTS_PER_URL or spent[issuer] >= SOURCE_LIMIT
                    or sum(spent.values()) * REQUEST_WINDOW_SECONDS >= MAX_RUN_SECONDS):
                db.execute(
                    """UPDATE sec_collection_sources SET state = 'budget_exhausted'
                       WHERE cycle = ? AND issuer_id = ? AND url = ?""", (cycle, issuer, url)
                )
                continue
            if retry_at > now:
                continue
            db.execute(
                """UPDATE sec_collection_sources SET state = 'fetching', attempts = attempts + 1,
                   lease_until = ? WHERE cycle = ? AND issuer_id = ? AND url = ?""",
                (now + REQUEST_WINDOW_SECONDS + 15, cycle, issuer, url),
            )
            db.execute("UPDATE sec_request_window SET next_request = ?", (now + 0.2,))
            return (issuer, url, attempts + 1), 0
    return None, 0


class FetchFailure(Exception):
    def __init__(self, message, *, retry=False, provider_delay=0):
        super().__init__(message)
        self.retry = retry
        self.provider_delay = provider_delay


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _retry_delay(header):
    if header:
        try:
            return max(1, int(header))
        except ValueError:
            try:
                return max(1, (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError):
                pass
    return 60


def fetch_document(url, user_agent, timeout):
    deadline = time.monotonic() + timeout
    request = Request(url, headers={"User-Agent": user_agent, "Accept-Encoding": "identity"})
    try:
        with build_opener(_NoRedirect()).open(request, timeout=min(timeout, 5)) as response:
            allowed = {"text/html", "text/plain", "application/xhtml+xml"}
            if response.headers.get_content_type() not in allowed:
                raise FetchFailure("unexpected SEC response content type")
            content = bytearray()
            while time.monotonic() < deadline:
                chunk = response.read1(min(65536, MAX_SOURCE_BYTES + 1 - len(content)))
                if not chunk:
                    break
                content.extend(chunk)
                if len(content) > MAX_SOURCE_BYTES:
                    raise FetchFailure("SEC document exceeds 10 MiB")
            else:
                raise FetchFailure("SEC document timed out", retry=True)
            if not content:
                raise FetchFailure("SEC returned an empty document")
            return bytes(content)
    except HTTPError as error:
        with error:
            provider_delay = _retry_delay(error.headers.get("Retry-After")) if error.code in {429, 503} else 0
            raise FetchFailure(f"SEC HTTP {error.code}", retry=error.code in {408, 429, 500, 502, 503, 504},
                               provider_delay=provider_delay) from error
    except (TimeoutError, URLError, OSError) as error:
        raise FetchFailure(f"SEC request failed: {error}", retry=True) from error


def _finish(database, cycle, task, *, content=None, failure=None):
    issuer, url, attempts = task
    now = time.time()
    with _database(database, write=True) as db:
        row = db.execute(
            "SELECT state, attempts FROM sec_collection_sources WHERE cycle = ? AND issuer_id = ? AND url = ?",
            (cycle, issuer, url),
        ).fetchone()
        if row != ("fetching", attempts):
            return
        if failure is None:
            fingerprint = sha256(content).hexdigest()
            db.execute("INSERT OR IGNORE INTO research_documents VALUES (?, ?)", (fingerprint, content))
            db.execute(
                """UPDATE sec_collection_sources SET state = 'archived', document_sha256 = ?,
                   retrieved_at = ?, error = NULL WHERE cycle = ? AND issuer_id = ? AND url = ?""",
                (fingerprint, _utc(datetime.fromtimestamp(now, timezone.utc)), cycle, issuer, url),
            )
        else:
            state = "retry" if failure.retry else "unavailable"
            db.execute(
                """UPDATE sec_collection_sources SET state = ?, retry_at = ?, error = ?
                   WHERE cycle = ? AND issuer_id = ? AND url = ?""",
                (state, now + 2 ** attempts, str(failure), cycle, issuer, url),
            )
            if failure.provider_delay:
                db.execute("UPDATE sec_request_window SET next_request = MAX(next_request, ?)",
                           (now + failure.provider_delay,))


def _status(database, cycle):
    with _database(database) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            """SELECT issuer_id, url, accession, form, published_at, attempts, state,
                      document_sha256, retrieved_at, error
               FROM sec_collection_sources WHERE cycle = ? ORDER BY issuer_id, position""", (cycle,)
        )]


def collect(database, cycle, cache, cutoff, user_agent, *, seconds=MAX_RUN_SECONDS, download=fetch_document):
    if cutoff.utcoffset() is None:
        raise ValueError("collection cutoff needs a UTC offset")
    if not user_agent.strip() or not 1 <= seconds <= MAX_RUN_SECONDS:
        raise ValueError("specify an SEC User-Agent and a runtime between 1 and 1800 seconds")
    deadline = time.monotonic() + seconds
    gaps = _plan_sources(database, cycle, cutoff, cache)
    while deadline - time.monotonic() >= 1:
        task, delay = _claim(database, cycle, time.time())
        if delay and delay <= 0.25:
            time.sleep(delay)
            continue
        if task is None:
            break
        try:
            content = download(task[1], user_agent, max(1, min(REQUEST_WINDOW_SECONDS, deadline - time.monotonic())))
        except FetchFailure as failure:
            _finish(database, cycle, task, failure=failure)
        else:
            _finish(database, cycle, task, content=content)
    return {"cycle": cycle, "cutoff": _utc(cutoff), "sources": _status(database, cycle), "gaps": gaps}


def archived_bytes(database, cycle, issuer, accession):
    with _database(database) as db:
        row = db.execute(
            """SELECT content FROM sec_collection_sources JOIN research_documents
               ON document_sha256 = sha256 WHERE cycle = ? AND issuer_id = ? AND accession = ?""",
            (cycle, issuer, accession),
        ).fetchone()
    if row is None:
        raise ValueError("SEC source was not archived for this job")
    return row[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="plan and retrieve candidate filings")
    run.add_argument("cycle")
    run.add_argument("--db", type=Path, required=True)
    run.add_argument("--cache", type=Path, required=True)
    run.add_argument("--as-of", required=True)
    run.add_argument("--sec-user-agent", required=True)
    run.add_argument("--seconds", type=int, default=MAX_RUN_SECONDS)
    status = commands.add_parser("status", help="show saved filing status without network requests")
    status.add_argument("cycle")
    status.add_argument("--db", type=Path, required=True)
    source = commands.add_parser("source", help="write the archived filing bytes to stdout")
    source.add_argument("cycle")
    source.add_argument("issuer")
    source.add_argument("accession")
    source.add_argument("--db", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "source":
            sys.stdout.buffer.write(archived_bytes(args.db, args.cycle, args.issuer, args.accession))
        elif args.command == "status":
            print(json.dumps(_status(args.db, args.cycle), indent=2, sort_keys=True))
        else:
            result = collect(args.db, args.cycle, args.cache, timestamp(args.as_of),
                             args.sec_user_agent, seconds=args.seconds)
            print(json.dumps(result, indent=2, sort_keys=True))
    except (OSError, KeyError, ValueError, TypeError, sqlite3.Error) as error:
        parser.exit(2, f"SEC research: {error}\n")


if __name__ == "__main__":
    main()
