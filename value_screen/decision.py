"""Evaluate and save a dated valuation decision for a shortlisted issuer."""

import argparse
from contextlib import closing
from datetime import timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from .evidence import dossier
from .inputs import named, timestamp
from .research import _json
from .valuation import amount, value_company


MAX_QUOTE_AGE = timedelta(days=7)
APPROVALS = {"competence": {"understood", "uncertain", "outside_scope"},
             "risk": {"resolved", "unresolved", "unacceptable"},
             "thesis": {"intact", "unresolved", "broken"}}
BASES = ("downside", "base", "earnings_power")


def _review_context(review, record, as_of):
    if review is None:
        return None, None
    named(review, "reviewer")
    reviewed = timestamp(named(review, "reviewed_at"))
    expires = timestamp(named(review, "valid_until"))
    if reviewed < timestamp(record["screen_cutoff"]) or expires <= reviewed:
        raise ValueError("review requires a timestamp at or after screening and a later expiry")
    for field, options in APPROVALS.items():
        if review[field] not in options:
            raise ValueError(f"invalid {field} status")
    if reviewed > as_of:
        return None, None
    return reviewed, expires


def _has_notes(review, *fields):
    return all(isinstance(review.get(field), str) and review[field].strip() for field in fields)


def _blocker(record, review, reviewed, expires, valuation, quote, as_of, company_kind):
    if reviewed is None:
        return "needs_research", "Record a dated investor review of the business and downside."
    for field, state, reason in (
        ("competence", "outside_scope", "The investor marked the business outside their competence."),
        ("risk", "unacceptable", "The investor judged the permanent-loss mechanism unacceptable."),
        ("thesis", "broken", "The investor recorded a broken investment thesis."),
    ):
        if review[field] == state:
            return "pass", reason
    if company_kind != "operating":
        return "needs_research", "Use a specialist valuation for this company type."
    if expires <= as_of:
        return "needs_research", "Refresh the expired thesis and valuation review."
    if review["competence"] != "understood" or not _has_notes(
        review, "who_pays", "why_customers_choose_it", "what_could_disrupt_it"
    ):
        return "needs_research", "Confirm who pays, why customers choose the business, and what could disrupt it."
    if review["risk"] != "resolved" or not _has_notes(review, "loss_mechanism", "risk_cushion"):
        return "needs_research", "Resolve the material path to permanent loss and document the cushion."
    if review["thesis"] != "intact" or not _has_notes(review, "thesis_summary"):
        return "needs_research", "Reassess the thesis and refresh the affected valuation assumptions."
    if not _has_notes(review, "countercase", "review_trigger"):
        return "needs_research", "Document the strongest countercase and what would reopen the decision."

    latest = record["assessment"]
    if (latest is None or latest["conclusion"] != "supported"
            or latest["assessment_id"] != review.get("assessment_id")
            or timestamp(latest["reviewed_at"]) > reviewed):
        return "needs_research", "Resolve the research question and approve the current evidence assessment."
    cited = set(latest["evidence_ids"])
    if any(
        item["direction"] == "challenges" and item["evidence_id"] not in cited
        for item in record["evidence"]
    ):
        return "needs_research", "Review the uncited evidence challenging the investment case."
    if valuation is None or timestamp(valuation["as_of"]) > reviewed or review.get("valuation_basis") is None:
        return "needs_research", "Provide a valuation available at the review time and approve its basis."
    if quote is None or timestamp(quote["available_at"]) > as_of:
        return "needs_research", "Provide a quote available at the decision time."
    if as_of - timestamp(quote["available_at"]) > MAX_QUOTE_AGE:
        return "needs_research", "Refresh the stale quote."
    return None, None


def evaluate(record, case, as_of):
    """Evaluate the latest applicable evidence and a manually signed investment review."""
    return _evaluate(record, case, as_of)


def recheck(record, saved_decision, quote, as_of):
    """Apply current evidence and price gates to an already calculated valuation."""
    case = {
        "issuer_id": saved_decision["issuer_id"],
        "company_kind": saved_decision.get("company_kind", "operating"),
        "review": saved_decision["review"],
        "valuation": saved_decision["assumptions"],
        "quote": quote,
    }
    return _evaluate(record, case, as_of, saved_valuation=saved_decision["valuation"])


def _evaluate(record, case, as_of, *, saved_valuation=None):
    if as_of.utcoffset() is None or as_of < timestamp(record["screen_cutoff"]):
        raise ValueError("decision requires a zoned timestamp at or after screening")
    if named(case, "issuer_id") != record["job"]["issuer_id"]:
        raise ValueError("case issuer does not match the research job")
    company_kind = record["job"].get("company_kind") or case.get("company_kind")
    if company_kind not in {"operating", "bank", "insurer", "reit"}:
        raise ValueError("specify company_kind for a job created before company types were saved")
    model, review, quote = (case.get(key) for key in ("valuation", "review", "quote"))
    reviewed, expires = _review_context(review, record, as_of)
    valuation = None
    if (model is not None and company_kind == "operating"
            and timestamp(named(model, "as_of")) <= as_of):
        valuation = saved_valuation if saved_valuation is not None else value_company(model)
    if quote is not None:
        if quote["currency"] != "USD" or amount(quote, "price", minimum=0) == 0:
            raise ValueError("quote must be a positive USD price")
        timestamp(named(quote, "available_at"))
        named(quote, "source")

    available = [item for item in record["assessments"] if timestamp(item["reviewed_at"]) <= as_of]
    evidence = [item for item in record["evidence"] if timestamp(item["retrieved_at"]) <= as_of]
    current = {"assessment": available[-1] if available else None, "evidence": evidence}
    action, reason = _blocker(
        current, review, reviewed, expires, valuation, quote, as_of, company_kind
    )
    conservative = review_price = None
    if action is None:
        basis = review["valuation_basis"]
        if basis not in BASES:
            raise ValueError("valuation_basis must be downside, base, or earnings_power")
        margin = amount(review, "margin_of_safety", minimum=0)
        if margin >= 1:
            raise ValueError("margin_of_safety must be less than one")
        estimate = valuation["earnings_power"] if basis == "earnings_power" else valuation["scenarios"][basis]
        conservative = estimate["per_share"]
        if conservative <= 0 or conservative > valuation["scenarios"]["base"]["per_share"]:
            action, reason = "needs_research", "Approve a positive conservative value at or below base DCF."
        else:
            review_price = float(
                (Decimal(str(conservative)) * (1 - Decimal(str(margin))))
                .quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            )
            if quote["price"] > review_price:
                action, reason = "wait_for_price", "Price exceeds the approved review price."
            else:
                action, reason = "consider", "Price meets the approved review price and review gates."

    return {
        "cycle": record["cycle"], "issuer_id": case["issuer_id"],
        "as_of": as_of.astimezone(timezone.utc).isoformat(timespec="microseconds"),
        "company_kind": company_kind,
        "action": action, "reason": reason, "review_price": review_price,
        "assessment_id": current["assessment"]["assessment_id"] if current["assessment"] else None,
        "evidence_ids": sorted(item["evidence_id"] for item in evidence),
        "conservative_value_per_share": conservative, "valuation": valuation,
        "assumptions": model if valuation is not None else None,
        "review": review if reviewed is not None else None,
        "quote": quote if quote and timestamp(quote["available_at"]) <= as_of else None,
    }


def save_decision(database, result):
    details = _json(result)
    decision_id = sha256(details.encode("utf-8")).hexdigest()
    uri = f"{Path(database).resolve().as_uri()}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("""
            CREATE TABLE IF NOT EXISTS investment_decisions (
                decision_id TEXT PRIMARY KEY, cycle TEXT NOT NULL, issuer_id TEXT NOT NULL,
                decision_at TEXT NOT NULL, details TEXT NOT NULL,
                FOREIGN KEY (cycle, issuer_id) REFERENCES research_jobs(cycle, issuer_id)
            )
        """)
        db.execute("INSERT INTO investment_decisions VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                   (decision_id, result["cycle"], result["issuer_id"], result["as_of"], details))
    return decision_id


def decision_history(database, cycle, issuer):
    uri = f"{Path(database).resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        initialized = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'investment_decisions'"
        ).fetchone()
        if not initialized:
            return []
        rows = db.execute(
            """SELECT decision_id, details FROM investment_decisions
               WHERE cycle = ? AND issuer_id = ? ORDER BY decision_at, rowid""",
            (cycle, issuer),
        )
        return [dict(json.loads(details), decision_id=key) for key, details in rows]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cycle")
    parser.add_argument("issuer")
    parser.add_argument("--db", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--case", type=Path)
    mode.add_argument("--history", action="store_true", help="show saved decisions")
    parser.add_argument("--as-of", help="ISO timestamp with UTC offset")
    args = parser.parse_args()
    if args.history == bool(args.as_of):
        parser.error("--as-of is required with --case and unavailable with --history")
    try:
        record = dossier(args.db, args.cycle, args.issuer)
        if args.history:
            result = decision_history(args.db, args.cycle, args.issuer)
        else:
            case = json.loads(args.case.read_text(encoding="utf-8"))
            result = evaluate(record, case, timestamp(args.as_of))
            result["decision_id"] = save_decision(args.db, result)
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, sqlite3.Error) as error:
        parser.exit(2, f"decision: {error}\n")


if __name__ == "__main__":
    main()
