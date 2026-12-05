"""Archive local sources and review evidence for a queued research question."""

import argparse
from contextlib import closing, contextmanager
from datetime import timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlsplit

from .inputs import named, timestamp
from .research import _json


SOURCE_LIMIT = 4
MAX_SOURCE_BYTES = 10 * 1024 * 1024
DIRECTIONS = {"supports", "challenges", "inconclusive"}
CONCLUSIONS = {"supported", "mixed", "contradicted", "unknown"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS research_documents (
    sha256 TEXT PRIMARY KEY,
    content BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS research_evidence (
    cycle TEXT NOT NULL,
    issuer_id TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    source_url TEXT NOT NULL,
    document_sha256 TEXT NOT NULL REFERENCES research_documents(sha256),
    details TEXT NOT NULL,
    PRIMARY KEY (cycle, issuer_id, evidence_id),
    FOREIGN KEY (cycle, issuer_id) REFERENCES research_jobs(cycle, issuer_id)
);
CREATE TABLE IF NOT EXISTS research_assessments (
    cycle TEXT NOT NULL,
    issuer_id TEXT NOT NULL,
    assessment_id TEXT NOT NULL,
    reviewed_at TEXT NOT NULL,
    details TEXT NOT NULL,
    PRIMARY KEY (cycle, issuer_id, assessment_id),
    FOREIGN KEY (cycle, issuer_id) REFERENCES research_jobs(cycle, issuer_id)
);
"""


@contextmanager
def _database(path, *, write=False):
    mode = "rw" if write else "ro"
    uri = f"{Path(path).resolve().as_uri()}?mode={mode}"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        if write:
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
        yield db


def _utc(record, key):
    return timestamp(named(record, key)).astimezone(timezone.utc).isoformat(timespec="microseconds")


def _digest(record):
    return sha256(_json(record).encode("utf-8")).hexdigest()


def _job(db, cycle, issuer):
    row = db.execute(
        """SELECT research_jobs.details, research_cycles.details
           FROM research_jobs JOIN research_cycles USING (cycle)
           WHERE research_jobs.cycle = ? AND research_jobs.issuer_id = ?""",
        (cycle, issuer),
    ).fetchone()
    if row is None:
        raise ValueError(f"{issuer} has no research job for {cycle}")
    job, plan = map(json.loads, row)
    return job, plan["screen_cutoff"]


def _evidence_details(metadata, content):
    details = {
        field: named(metadata, field)
        for field in ("source_url", "locator", "claim", "observation", "direction",
                      "limitations", "reviewer")
    }
    url = urlsplit(details["source_url"])
    if url.scheme not in {"https", "http"} or not url.hostname or url.username is not None:
        raise ValueError("source_url needs a public HTTP(S) source reference")
    # Multiple passages from one document share the same source reservation.
    details["source_url"] = url._replace(fragment="").geturl()
    if details["direction"] not in DIRECTIONS:
        raise ValueError("direction must be supports, challenges, or inconclusive")
    details["published_at"] = _utc(metadata, "published_at")
    details["retrieved_at"] = _utc(metadata, "retrieved_at")
    if details["published_at"] > details["retrieved_at"]:
        raise ValueError("publication must precede or equal retrieval")
    details["document_sha256"] = sha256(content).hexdigest()
    details["evidence_id"] = _digest(details)
    return details


def add_evidence(database, cycle, issuer, metadata, source):
    """Attach an archived document and an evidence observation to a queued issuer."""
    with Path(source).open("rb") as file:
        content = file.read(MAX_SOURCE_BYTES + 1)
    if not 0 < len(content) <= MAX_SOURCE_BYTES:
        raise ValueError("source document must contain 1 byte to 10 MiB")
    details = _evidence_details(metadata, content)
    origin = (details["source_url"], details["document_sha256"])
    with _database(database, write=True) as db:
        _job(db, cycle, issuer)
        sources = set(db.execute(
            """SELECT DISTINCT source_url, document_sha256 FROM research_evidence
               WHERE cycle = ? AND issuer_id = ?""",
            (cycle, issuer),
        ))
        if origin not in sources and len(sources) >= SOURCE_LIMIT:
            raise ValueError(f"source budget exhausted for {issuer} in {cycle}")
        db.execute(
            "INSERT INTO research_documents VALUES (?, ?) ON CONFLICT DO NOTHING",
            (details["document_sha256"], content),
        )
        db.execute(
            "INSERT INTO research_evidence VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (cycle, issuer, details["evidence_id"], *origin, _json(details)),
        )
    return details


def _evidence(db, cycle, issuer):
    return [
        json.loads(row[0]) for row in db.execute(
            """SELECT details FROM research_evidence
               WHERE cycle = ? AND issuer_id = ? ORDER BY evidence_id""",
            (cycle, issuer),
        )
    ]


def record_assessment(database, cycle, issuer, metadata):
    """Append a human conclusion and cite evidence available at review time."""
    details = {field: named(metadata, field) for field in ("conclusion", "rationale", "reviewer")}
    details["reviewed_at"] = _utc(metadata, "reviewed_at")
    if details["conclusion"] not in CONCLUSIONS:
        raise ValueError("conclusion must be supported, mixed, contradicted, or unknown")
    ids = metadata.get("evidence_ids", [])
    if not isinstance(ids, list) or any(not isinstance(item, str) or not item for item in ids):
        raise ValueError("evidence_ids must be an array of evidence IDs")
    details["evidence_ids"] = sorted(set(ids))
    if details["conclusion"] != "unknown" and not ids:
        raise ValueError("a conclusion other than unknown requires evidence")
    details["assessment_id"] = _digest(details)
    with _database(database, write=True) as db:
        _job(db, cycle, issuer)
        available = {
            entry["evidence_id"] for entry in _evidence(db, cycle, issuer)
            if entry["retrieved_at"] <= details["reviewed_at"]
        }
        if set(ids) - available:
            raise ValueError("assessment refers to evidence unavailable for this job at review time")
        db.execute(
            "INSERT INTO research_assessments VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (cycle, issuer, details["assessment_id"], details["reviewed_at"], _json(details)),
        )
    return details


def _cutoff_relation(entry, cutoff):
    if timestamp(entry["published_at"]) > cutoff:
        return "published_after_screen"
    if timestamp(entry["retrieved_at"]) > cutoff:
        return "collected_after_screen"
    return "available_at_screen"


def dossier(database, cycle, issuer):
    with _database(database) as db:
        db.execute("BEGIN")
        job, cutoff_text = _job(db, cycle, issuer)
        initialized = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'research_evidence'"
        ).fetchone()
        entries = _evidence(db, cycle, issuer) if initialized else []
        assessments = [
            json.loads(row[0]) for row in db.execute(
                """SELECT details FROM research_assessments
                   WHERE cycle = ? AND issuer_id = ? ORDER BY reviewed_at, rowid""",
                (cycle, issuer),
            )
        ] if initialized else []

    cutoff = timestamp(cutoff_text)
    for entry in entries:
        entry["screen_relation"] = _cutoff_relation(entry, cutoff)
    latest = assessments[-1] if assessments else None
    cited_ids = set(latest["evidence_ids"]) if latest else set()
    source_count = len({(entry["source_url"], entry["document_sha256"]) for entry in entries})
    return {
        "cycle": cycle,
        "job": job,
        "screen_cutoff": cutoff_text,
        "source_budget": {"limit": SOURCE_LIMIT, "used": source_count},
        "evidence": entries,
        "assessments": assessments,
        "latest_assessment": latest,
        "uncited_evidence_ids": [
            entry["evidence_id"] for entry in entries if entry["evidence_id"] not in cited_ids
        ],
    }


def source_bytes(database, cycle, issuer, evidence_id):
    with _database(database) as db:
        row = db.execute(
            """SELECT content FROM research_evidence JOIN research_documents
               ON document_sha256 = sha256 WHERE cycle = ? AND issuer_id = ? AND evidence_id = ?""",
            (cycle, issuer, evidence_id),
        ).fetchone()
    if row is None:
        raise ValueError("evidence source could not be found")
    return row[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for verb, help_text in (
        ("add", "attach a source and an evidence observation"),
        ("assess", "record a dated human conclusion"),
        ("show", "show a research dossier with evidence and assessment history"),
        ("source", "write the archived source bytes to stdout"),
    ):
        command = commands.add_parser(verb, help=help_text)
        command.add_argument("cycle")
        command.add_argument("issuer")
        command.add_argument("--db", type=Path, required=True)
        if verb in {"add", "assess"}:
            command.add_argument("--record", type=Path, required=True, help="JSON metadata")
        if verb == "add":
            command.add_argument("--file", type=Path, required=True, help="local source document")
        if verb == "source":
            command.add_argument("evidence_id")
    args = parser.parse_args()
    key = (args.db, args.cycle, args.issuer)
    try:
        if args.command == "source":
            sys.stdout.buffer.write(source_bytes(*key, args.evidence_id))
            return
        if args.command == "show":
            result = dossier(*key)
        else:
            record = json.loads(args.record.read_text(encoding="utf-8"))
            if args.command == "add":
                result = add_evidence(*key, record, args.file)
            else:
                result = record_assessment(*key, record)
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        parser.exit(2, f"evidence: {error}\n")


if __name__ == "__main__":
    main()
