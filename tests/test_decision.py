from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from value_screen.decision import evaluate
from value_screen.evidence import add_evidence, dossier, record_assessment
from value_screen.inputs import timestamp
from value_screen.research import plan_cycle
from value_screen.valuation import value_company

from .test_research import screen_report


DECISION_AT = "2024-06-30T15:00:00Z"


def model():
    cases = {}
    for name, margin in (("downside", 0.1), ("base", 0.12), ("upside", 0.15)):
        years = [{
            "revenue": 1000, "operating_margin": margin, "depreciation": 10,
            "capex": 10, "working_capital_change": 0,
        } for _ in range(5)]
        cases[name] = {
            "discount_rate": 0.1, "terminal_growth": 0, "terminal_roic": 0.15,
            "terminal_operating_margin": margin, "tax_rate": 0.2,
            "rationale": f"Illustrative {name} case", "years": years,
        }
    return {
        "as_of": "2024-06-29T13:00:00Z", "currency": "USD",
        "bridge": {"cash": 10, "debt": 5, "preferred_equity": 2, "minority_interest": 3,
                   "diluted_shares": 10, "source": "synthetic balance sheet"},
        "earnings_power": {"normalized_ebit": 95, "discount_rate": 0.1, "tax_rate": 0.2,
                           "depreciation": 10, "maintenance_capex": 11,
                           "rationale": "Normalize a full business cycle"},
        "scenarios": cases,
    }


class ValuationTest(unittest.TestCase):
    def test_enterprise_to_equity_bridge_and_normalized_cash_flow(self):
        inputs = model()
        inputs["bridge"]["cash"] = 20
        result = value_company(inputs)
        power = result["earnings_power"]
        self.assertEqual(power["normalized_no_growth_fcff"], 75)
        self.assertEqual(power["enterprise_value"], 750)
        self.assertEqual(power["per_share"], 76)
        downside = result["scenarios"]["downside"]
        self.assertAlmostEqual(downside["per_share"], 81)
        self.assertAlmostEqual(downside["terminal_value_share_of_enterprise"], 1 / 1.1**5)
        discount = [x["per_share"] for x in result["base_sensitivity"]
                    if x["assumption"] == "discount_rate"]
        self.assertGreater(discount[0], discount[1])

    def test_terminal_cash_flow_requires_reinvestment(self):
        inputs = model()
        inputs["scenarios"]["base"]["terminal_growth"] = 0.03
        base = value_company(inputs)["scenarios"]["base"]
        self.assertAlmostEqual(base["terminal_reinvestment_rate"], 0.2)
        self.assertAlmostEqual(base["terminal_fcff"], 1000 * 1.03 * 0.12 * 0.8 * 0.8)
        inputs["scenarios"]["base"]["terminal_growth"] = 0.1
        with self.assertRaisesRegex(ValueError, "terminal growth"):
            value_company(inputs)


class DecisionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "research.sqlite"
        job = plan_cycle(self.db, screen_report(), budget=1)["jobs"][0]
        self.key = (self.db, "2024-06", job["issuer_id"])
        self.source = self.root / "filing.txt"
        self.source.write_text("Synthetic operating results.", encoding="utf-8")
        self.evidence = {
            "source_url": "https://example.com/filing", "published_at": "2024-05-01T10:00:00Z",
            "retrieved_at": "2024-06-29T10:00:00Z", "locator": "Management discussion",
            "claim": "Cash generation is resilient", "observation": "The quarter met plan",
            "direction": "supports", "limitations": "One quarter", "reviewer": "Investor",
        }
        entry = add_evidence(*self.key, self.evidence, self.source)
        assessment = record_assessment(*self.key, {
            "conclusion": "supported", "rationale": "Operating history supports the economics",
            "reviewer": "Investor", "reviewed_at": "2024-06-29T12:00:00Z",
            "evidence_ids": [entry["evidence_id"]],
        })
        self.case = {
            "issuer_id": job["issuer_id"], "valuation": model(),
            "quote": {"price": 76, "currency": "USD", "available_at": "2024-06-28T20:05:00Z",
                      "source": "fixture close"},
            "review": {
                "reviewed_at": "2024-06-29T14:00:00Z", "valid_until": "2024-09-29T14:00:00Z",
                "reviewer": "Investor", "competence": "understood", "risk": "resolved",
                "thesis": "intact", "assessment_id": assessment["assessment_id"],
                "who_pays": "Manufacturers", "why_customers_choose_it": "Lower installation cost",
                "what_could_disrupt_it": "A competing retrofit product", "loss_mechanism": "Lost contract",
                "risk_cushion": "Cash covers the stressed shortfall", "thesis_summary": "Stable renewals",
                "countercase": "A competitor undercuts the offer", "review_trigger": "A customer rebid",
                "valuation_basis": "downside", "margin_of_safety": 0.25,
            },
        }

    def result(self, cutoff=DECISION_AT):
        return evaluate(dossier(*self.key), self.case, timestamp(cutoff))

    def test_worked_example_wait_consider_and_reassess(self):
        wait = self.result()
        self.assertAlmostEqual(wait["conservative_value_per_share"], 80)
        self.assertEqual(wait["review_price"], 60)
        self.assertEqual(wait["action"], "wait_for_price")
        self.case["quote"]["price"] = 60
        self.assertEqual(self.result()["action"], "consider")
        self.case["quote"]["price"] = 58
        self.assertEqual(self.result()["action"], "consider")
        challenge = add_evidence(*self.key, dict(
            self.evidence, direction="challenges", observation="Largest customer left",
            retrieved_at="2024-07-01T10:00:00Z",
        ), self.source)
        self.assertEqual(self.result()["action"], "consider")
        invalidated = self.result("2024-07-01T11:00:00Z")
        self.assertEqual(invalidated["action"], "needs_research")
        self.assertIsNone(invalidated["review_price"])
        self.assertIn(challenge["evidence_id"], invalidated["evidence_ids"])

    def test_pass_precedes_missing_quote_and_valuation(self):
        del self.case["valuation"], self.case["quote"]
        self.case["review"]["competence"] = "outside_scope"
        self.assertEqual(self.result()["action"], "pass")

    def test_future_or_expired_inputs_need_review(self):
        self.assertEqual(self.result("2024-06-29T13:30:00Z")["action"], "needs_research")
        self.assertIn("expired", self.result("2024-10-01T13:30:00Z")["reason"])
        self.case["quote"]["available_at"] = "2024-07-01T10:00:00Z"
        self.assertIn("quote", self.result()["reason"])
        self.assertIsNone(self.result()["quote"])

    def test_specialist_gate_and_legacy_queue(self):
        record = dossier(*self.key)
        record["job"]["company_kind"] = "bank"
        result = evaluate(record, self.case, timestamp(DECISION_AT))
        self.assertEqual(result["action"], "needs_research")
        self.assertIsNone(result["valuation"])
        del record["job"]["company_kind"]
        legacy_case = deepcopy(self.case)
        legacy_case["company_kind"] = "operating"
        self.assertEqual(evaluate(record, legacy_case, timestamp(DECISION_AT))["action"], "wait_for_price")

    def test_cli_saves_decisions_idempotently(self):
        path = self.root / "case.json"
        path.write_text(json.dumps(self.case), encoding="utf-8")
        _, cycle, issuer = self.key
        args = [sys.executable, "-m", "value_screen.decision", cycle, issuer,
                "--case", str(path), "--db", str(self.db), "--as-of", DECISION_AT]
        first = json.loads(subprocess.check_output(args))
        self.assertEqual(first, json.loads(subprocess.check_output(args)))
        with sqlite3.connect(self.db) as db:
            ids = db.execute("SELECT decision_id FROM investment_decisions").fetchall()
        self.assertEqual(ids, [(first["decision_id"],)])
        history = json.loads(subprocess.check_output([
            sys.executable, "-m", "value_screen.decision", cycle, issuer,
            "--db", str(self.db), "--history",
        ]))
        self.assertEqual(history, [first])
