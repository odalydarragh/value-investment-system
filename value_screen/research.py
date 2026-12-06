"""Allocate and inspect a monthly research queue using only local inputs."""

import argparse
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from .inputs import named, timestamp
from .screen import MARKET, ROUTES


QUESTIONS = {
    "cash_shortfall": (
        "What caused the cash shortfall after capex, and can the company fund its obligations?",
        "Quantify temporary working-capital uses, discretionary capex, and available liquidity.",
        "Check for recurring cash burn, unavoidable capex, or debt maturities with inadequate coverage.",
        "Cash flow statement, capex disclosures, and debt maturity footnote",
    ),
    "consumer_brand": (
        "Do customers keep choosing the product at profitable prices?",
        "Look for repeat purchases, full-price sales, or share retention after a price increase.",
        "Look for deeper discounting, weaker margins, or attention driven by a one-off campaign.",
        "Operating disclosures first, followed by matched peer search trends if relevant",
    ),
    "enterprise_software": (
        "Do customers renew when they have a chance to switch?",
        "Seek renewal cohorts, customer retention, and gross revenue retention.",
        "Check whether expansion revenue from existing customers masks departures.",
        "Customer metrics in filings and dated operating disclosures",
    ),
    "industrial_supplier": (
        "Does the supplier win competitively awarded follow-on work?",
        "Seek documented rebids, design wins, and awards for the next product generation.",
        "Check for contracts expiring without renewal and exposure to concentrated customers.",
        "Customer concentration, contract maturities, and dated program announcements",
    ),
    "multi_brand": (
        "Which segments generate cash, and what protects their economics?",
        "Identify durable advantages in the segments contributing most to profit.",
        "Check whether evidence about the best-known brand applies to the material segments.",
        "Segment footnote and segment-level operating disclosures",
    ),
    "value": (
        "Can the company sustain its cash generation without jeopardizing the balance sheet?",
        "Check cash conversion through a cycle and the cushion against upcoming obligations.",
        "Look for one-off working-capital releases, underinvestment, or approaching maturities.",
        "Income and cash flow statements, capex disclosures, and debt maturity footnote",
    ),
    "compounder": (
        "Can the company reinvest at attractive returns as it grows?",
        "Compare reinvestment with incremental operating profit and per-share cash generation.",
        "Look for declining incremental returns, acquisition dependence, or persistent dilution.",
        "Cash flow, segment disclosures, and share-count history",
    ),
}
BUSINESS_MODELS = {"consumer_brand", "enterprise_software", "industrial_supplier", "multi_brand"}
STATUSES = {"scored", "excluded", "specialist_review", "missing_data", "insufficient_peers"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS research_cycles (
    cycle TEXT PRIMARY KEY,
    input_sha256 TEXT NOT NULL,
    details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_jobs (
    cycle TEXT NOT NULL REFERENCES research_cycles(cycle),
    issuer_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    details TEXT NOT NULL,
    PRIMARY KEY (cycle, issuer_id),
    UNIQUE (cycle, position)
);
"""


def _json(value):
    return json.dumps(value, sort_keys=True, allow_nan=False)


def _screen_rows(report):
    if report["screen_version"] != 1:
        raise ValueError("unsupported screen report version")
    rows = report["issuers"]
    coverage = dict(Counter(row["status"] for row in rows))
    if (set(coverage) - STATUSES or coverage != report["coverage"]
            or len(rows) != report["universe"]["members"]):
        raise ValueError("screen coverage does not reconcile")
    issuers = {}
    for row in rows:
        issuer = named(row["member"], "issuer_id")
        if issuer in issuers:
            raise ValueError(f"duplicate issuer in screen report: {issuer}")
        if row["status"] == "scored":
            if set(row["routes"]) != ROUTES.keys():
                raise ValueError(f"missing or unexpected research route for {issuer}")
            for result in row["routes"].values():
                score = result["score"]
                if (type(score) not in (int, float) or not 0 <= score <= 1 + 1e-9
                        or not isinstance(result["eligible"], bool)):
                    raise ValueError(f"invalid route score or eligibility for {issuer}")
        issuers[issuer] = row
    return issuers


def _policy(policy, issuers, budget):
    if set(policy) - {"outside_competence", "current_dossiers", "business_models", "nominations"}:
        raise ValueError("unknown research policy setting")
    blocked = {}
    for key in ("current_dossiers", "outside_competence"):
        ids = policy.get(key, [])
        if not isinstance(ids, list):
            raise ValueError(f"{key} must be a list of issuer IDs")
        blocked.update(dict.fromkeys(ids, key))
    models = policy.get("business_models", {})
    if set(models.values()) - BUSINESS_MODELS:
        raise ValueError("unsupported business model")
    nominations = {}
    for nomination in policy.get("nominations", []):
        issuer = named(nomination, "issuer_id")
        if issuer in nominations:
            raise ValueError(f"duplicate nomination: {issuer}")
        nominations[issuer] = {
            "reason": named(nomination, "reason"),
            "question": named(nomination, "question"),
        }
    unknown = (blocked.keys() | models.keys() | nominations.keys()) - issuers.keys()
    if unknown:
        raise ValueError(f"policy refers to unknown issuers: {', '.join(sorted(unknown))}")
    for issuer in nominations:
        if issuer in blocked or issuers[issuer]["status"] == "excluded":
            raise ValueError(f"nominated issuer is blocked: {issuer}")
    if len(nominations) > budget:
        raise ValueError("nominations exceed the cycle budget")
    return blocked, models, nominations


def _make_job(row, route, model=None, nomination=None):
    if nomination:
        reason = nomination["reason"]
        question = {"kind": "manual", "prompt": nomination["question"]}
    else:
        cash_flow = row.get("diagnostics", {}).get("fcf_to_debt", {}).get("free_cash_flow")
        kind = "cash_shortfall" if cash_flow is not None and cash_flow < 0 else model or route
        prompt, supporting, challenging, sources = QUESTIONS[kind]
        question = {
            "kind": kind, "prompt": prompt, "supporting_evidence": supporting,
            "challenging_evidence": challenging, "suggested_sources": sources,
        }
        reason = f"Qualified through the {route} screen"
    return {
        "issuer_id": row["member"]["issuer_id"],
        "ticker": row["member"]["ticker"],
        "company_kind": row["member"]["kind"],
        "route": route,
        "route_score": row["routes"][route]["score"] if route in row["routes"] else None,
        "reason": reason,
        "question": question,
        "status": "queued",
    }


def _draft_plan(report, policy, budget):
    issuers = _screen_rows(report)
    blocked, models, nominations = _policy(policy, issuers, budget)
    jobs = [_make_job(issuers[issuer], "manual", nomination=entry)
            for issuer, entry in nominations.items()]
    selected = set(nominations)
    eligible = {
        issuer: [route for route in ROUTES if row["routes"][route]["eligible"]]
        for issuer, row in issuers.items() if row["status"] == "scored"
    }
    by_route = {
        route: iter(sorted(
            (issuer for issuer, routes in eligible.items() if route in routes and issuer not in blocked),
            key=lambda issuer: (-issuers[issuer]["routes"][route]["score"], issuer),
        ))
        for route in ROUTES
    }
    while len(jobs) < budget:
        start = len(jobs)
        for route, candidates in by_route.items():
            issuer = next((candidate for candidate in candidates if candidate not in selected), None)
            if issuer is not None:
                jobs.append(_make_job(issuers[issuer], route, models.get(issuer)))
                selected.add(issuer)
            if len(jobs) == budget:
                break
        if start == len(jobs):
            break

    deferred = []
    for issuer in sorted(eligible.keys() - selected):
        if eligible[issuer]:
            deferred.append({
                "issuer_id": issuer,
                "ticker": issuers[issuer]["member"]["ticker"],
                "eligible_routes": eligible[issuer],
                "reason": blocked.get(issuer, "budget_exhausted"),
            })
    return jobs, deferred


def _load_plan(db, cycle, details):
    plan = json.loads(details)
    plan["jobs"] = [
        json.loads(row[0]) for row in
        db.execute("SELECT details FROM research_jobs WHERE cycle = ? ORDER BY position", (cycle,))
    ]
    return plan


def plan_cycle(database, report, *, budget=10, policy=None):
    """Atomically publish a single immutable admission plan per calendar month."""
    if type(budget) is not int or budget < 0:
        raise ValueError("budget must be a nonnegative integer")
    policy = {} if policy is None else policy
    cutoff = timestamp(report["cutoff"]).astimezone(MARKET)
    cycle = cutoff.strftime("%Y-%m")
    fingerprint = sha256(_json([report, policy, budget]).encode("utf-8")).hexdigest()
    jobs, deferred = _draft_plan(report, policy, budget)
    plan = {
        "queue_version": 1,
        "cycle": cycle,
        "screen_cutoff": report["cutoff"],
        "source_universe": report["universe"],
        "budget": budget,
        "reserved": len(jobs),
        "remaining": budget - len(jobs),
        "deferred": deferred,
    }
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        stored = db.execute(
            "SELECT input_sha256, details FROM research_cycles WHERE cycle = ?", (cycle,)
        ).fetchone()
        if stored:
            if stored[0] != fingerprint:
                raise ValueError(f"research cycle {cycle} is already planned with different inputs")
            return _load_plan(db, cycle, stored[1])
        db.execute("INSERT INTO research_cycles VALUES (?, ?, ?)", (cycle, fingerprint, _json(plan)))
        db.executemany("INSERT INTO research_jobs VALUES (?, ?, ?, ?)", [
            (cycle, job["issuer_id"], position, _json(job))
            for position, job in enumerate(jobs, 1)
        ])
    return {**plan, "jobs": jobs}


def show_cycle(database, cycle):
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT details FROM research_cycles WHERE cycle = ?", (cycle,)).fetchone()
        if row is None:
            raise ValueError(f"no research cycle found for {cycle}")
        return _load_plan(db, cycle, row[0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="reserve this month's research slots")
    plan.add_argument("screen", type=Path)
    plan.add_argument("--db", type=Path, required=True)
    plan.add_argument("--budget", type=int, default=10)
    plan.add_argument("--policy", type=Path)
    show = commands.add_parser("show", help="read a saved monthly queue")
    show.add_argument("cycle", help="market calendar month, YYYY-MM")
    show.add_argument("--db", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "plan":
            report = json.loads(args.screen.read_text(encoding="utf-8"))
            policy = json.loads(args.policy.read_text(encoding="utf-8")) if args.policy else None
            result = plan_cycle(args.db, report, budget=args.budget, policy=policy)
        else:
            result = show_cycle(args.db, args.cycle)
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        parser.exit(2, f"research: {error}\n")


if __name__ == "__main__":
    main()
