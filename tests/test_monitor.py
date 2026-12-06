from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from value_screen.decision import evaluate, save_decision
from value_screen.evidence import add_evidence, dossier, record_assessment
from value_screen.inputs import timestamp
from value_screen.monitor import record_event, run_monitor, track
from value_screen.research import plan_cycle

from .test_decision import model
from .test_research import screen_report


DECISION_AT = "2024-06-30T15:00:00Z"
EVENT_AT = "2024-07-01T10:00:00Z"
CURRENT = "2024-07-01T14:00:00Z"
CIK = "0000047217"


class MonitorTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "research.sqlite"
        report = screen_report()
        report["issuers"][-1]["member"]["issuer_id"] = CIK
        self.jobs = plan_cycle(self.db, report, budget=2)["jobs"]
        self.issuer = self.jobs[0]["issuer_id"]
        self.case = self.make_case(self.issuer)
        self.decision = self.save(self.case)
        track(self.db, self.decision, "holding", timestamp(DECISION_AT))
        self.quote = {
            "price": 58, "currency": "USD", "available_at": "2024-07-01T13:00:00Z",
            "source": "synthetic quote",
        }

    def make_case(self, issuer):
        source = self.root / "filing.txt"
        source.write_text("Synthetic quarterly filing.", encoding="utf-8")
        entry = add_evidence(self.db, "2024-06", issuer, {
            "source_url": "https://example.com/filing", "published_at": "2024-05-01T10:00:00Z",
            "retrieved_at": "2024-06-29T10:00:00Z", "locator": "Management discussion",
            "claim": "Renewals remain healthy", "observation": "The quarter met plan",
            "direction": "supports", "limitations": "One quarter", "reviewer": "Investor",
        }, source)
        assessment = record_assessment(self.db, "2024-06", issuer, {
            "conclusion": "supported", "rationale": "Renewals support the thesis",
            "reviewer": "Investor", "reviewed_at": "2024-06-29T12:00:00Z",
            "evidence_ids": [entry["evidence_id"]],
        })
        return {
            "issuer_id": issuer, "valuation": model(),
            "quote": {"price": 76, "currency": "USD", "available_at": "2024-06-28T20:05:00Z",
                      "source": "synthetic close"},
            "review": {
                "reviewed_at": "2024-06-29T14:00:00Z", "valid_until": "2026-06-29T14:00:00Z",
                "reviewer": "Investor", "competence": "understood", "risk": "resolved", "thesis": "intact",
                "assessment_id": assessment["assessment_id"], "who_pays": "Manufacturers",
                "why_customers_choose_it": "Installation costs", "what_could_disrupt_it": "New product",
                "loss_mechanism": "Lost contract", "risk_cushion": "Cash covers the shortfall",
                "thesis_summary": "Stable renewals", "countercase": "A competitor undercuts the offer",
                "review_trigger": "A customer rebid", "valuation_basis": "downside", "margin_of_safety": 0.25,
            },
        }

    def save(self, case, at=DECISION_AT):
        record = dossier(self.db, "2024-06", case["issuer_id"])
        return save_decision(self.db, evaluate(record, case, timestamp(at)))

    def event(self, issuer=None):
        return record_event(self.db, issuer or self.issuer, {
            "kind": "material_change", "summary": "The largest customer left.",
            "source": "https://example.com/customer-loss", "available_at": EVENT_AT,
        })

    def test_price_change_reuses_saved_valuation_and_persists_quote(self):
        with patch("value_screen.decision.value_company", side_effect=AssertionError("recomputed")):
            monitor = run_monitor(self.db, timestamp(CURRENT), quotes={self.issuer: self.quote})
            result = monitor["positions"][0]
            self.assertEqual(result["prior_action"], "wait_for_price")
            self.assertEqual(result["action"], "consider")
            self.assertEqual(result["review_price"], 60)
            self.assertIsNone(result["review_task"])
            self.assertEqual(monitor["review_reserve"]["reserved"], 0)
            self.assertEqual(run_monitor(self.db, timestamp(CURRENT)), monitor)

    def test_material_change_remains_visible_with_no_review_slots(self):
        event = self.event()
        before = run_monitor(self.db, timestamp("2024-07-01T09:00:00Z"), review_budget=0)
        self.assertFalse(before["positions"][0]["valuation_stale"])
        current = run_monitor(self.db, timestamp(CURRENT), review_budget=0,
                              quotes={self.issuer: self.quote})
        result = current["positions"][0]
        self.assertEqual(result["action"], "needs_research")
        self.assertTrue(result["valuation_stale"])
        self.assertIsNone(result["review_price"])
        self.assertEqual(result["open_events"], [event])
        self.assertEqual(result["review_task"]["status"], "deferred")

    def test_review_reserve_prioritizes_holdings_and_deduplicates(self):
        watcher = self.jobs[1]["issuer_id"]
        track(self.db, self.save(self.make_case(watcher)), "watchlist", timestamp(DECISION_AT))
        self.event(watcher)
        self.event()
        result = run_monitor(self.db, timestamp(CURRENT), review_budget=1)
        statuses = {row["kind"]: row["review_task"]["status"] for row in result["positions"]}
        self.assertEqual(statuses, {"holding": "reserved", "watchlist": "deferred"})
        self.assertEqual(run_monitor(self.db, timestamp(CURRENT), review_budget=1), result)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM research_jobs").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reserved_reviews").fetchone()[0], 1)

    def test_reviewed_event_can_be_closed_without_erasing_history(self):
        event = self.event()
        with self.assertRaisesRegex(ValueError, "at or after the event"):
            track(self.db, self.decision, "holding", timestamp(CURRENT), resolve=[event["event_id"]])
        fresh_case = deepcopy(self.case)
        fresh_case["review"]["reviewed_at"] = "2024-07-01T11:00:00Z"
        fresh_case["valuation"]["as_of"] = "2024-07-01T10:30:00Z"
        fresh_case["quote"] = self.quote
        fresh_decision = self.save(fresh_case, CURRENT)
        track(self.db, fresh_decision, "holding", timestamp(CURRENT), resolve=[event["event_id"]])
        current = run_monitor(self.db, timestamp(CURRENT))["positions"][0]
        self.assertEqual(current["action"], "consider")
        self.assertEqual(current["open_events"], [])
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM thesis_events").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM investment_decisions").fetchone()[0], 2)

    def test_next_year_review_works_without_a_new_screen_or_queue(self):
        result = run_monitor(self.db, timestamp("2025-06-30T16:00:00Z"))
        position = result["positions"][0]
        self.assertEqual(position["research_cycle"], "2024-06")
        self.assertEqual(position["action"], "needs_research")
        self.assertEqual(position["review_trigger"], "review_due")
        self.assertEqual(position["review_task"]["status"], "reserved")

    def test_submissions_cache_marks_new_quarterly_filing_for_review(self):
        recent = {
            "form": ["10-Q", "10-K", "8-K"], "reportDate": ["2024-06-28"] * 3,
            "acceptanceDateTime": [EVENT_AT, "2024-07-10T10:00:00Z", EVENT_AT],
            "accessionNumber": ["0000047217-24-000010", "0000047217-24-000011", "0000047217-24-000012"],
        }
        cache = self.root / f"CIK{CIK}-submissions.json"
        cache.write_text(json.dumps({"cik": CIK, "filings": {"recent": recent}}), encoding="utf-8")
        status = run_monitor(self.db, timestamp(CURRENT), cache=self.root)["positions"][0]
        self.assertEqual(status["review_trigger"], "filing_release")
        self.assertEqual(len(status["open_events"]), 1)
        self.assertIn("10-Q", status["open_events"][0]["summary"])

    def test_cli_and_deactivation(self):
        process = subprocess.check_output([
            sys.executable, "-m", "value_screen.monitor", "run", "--db", str(self.db),
            "--as-of", CURRENT,
        ])
        self.assertEqual(json.loads(process)["positions"][0]["kind"], "holding")
        track(self.db, self.decision, "inactive", timestamp(CURRENT))
        self.assertEqual(run_monitor(self.db, timestamp(CURRENT))["positions"], [])
