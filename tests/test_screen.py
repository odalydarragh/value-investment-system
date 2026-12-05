import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from value_screen.inputs import timestamp
from value_screen.screen import percentile_ranks, run_screen

from .fixture import CUTOFF, snapshot


def issuer(report, issuer_id):
    return next(row for row in report["issuers"] if row["member"]["issuer_id"] == issuer_id)


class ScreenTest(unittest.TestCase):
    def setUp(self):
        self.dataset = snapshot()
        self.cutoff = timestamp(CUTOFF)

    def test_scoring_and_specialist_coverage(self):
        report = run_screen(self.dataset, self.cutoff)
        self.assertEqual(report["coverage"], {"scored": 16, "specialist_review": 1})
        self.assertEqual(sum(report["coverage"].values()), report["universe"]["members"])
        self.assertEqual(issuer(report, "BANK")["routes"], {})
        weak = issuer(report, "CO00")
        self.assertEqual(weak["metric_ranks"]["net_debt_ebitda"], 0)
        self.assertNotIn("net_debt_ebitda", weak["metrics"])
        self.assertAlmostEqual(weak["metrics"]["ebit_ev"], 50 / 1090)
        strong = issuer(report, "CO15")
        self.assertEqual(strong["metric_peer_counts"]["ebit_ev"], 16)
        self.assertAlmostEqual(strong["metrics"]["median_roic"], 0.30)
        for route in strong["routes"].values():
            self.assertTrue(route["eligible"])
            self.assertEqual(route["universe_percentile"], 1)

    def test_amendment_enters_only_after_acceptance(self):
        original = run_screen(self.dataset, self.cutoff)
        amendment = dict(self.dataset["trailing"][-1], operating_income=1,
                         available_at="2024-06-28T16:30:00-04:00", source="fixture:amendment")
        self.dataset["trailing"].append(amendment)
        self.assertEqual(run_screen(self.dataset, self.cutoff), original)
        updated = run_screen(self.dataset, timestamp("2024-07-01T09:30:00-04:00"))
        self.assertEqual(issuer(updated, "CO15")["sources"]["trailing"]["source"], "fixture:amendment")

    def test_annual_amendment_does_not_add_a_year(self):
        self.dataset["annual"].append(dict(
            self.dataset["annual"][-1], operating_income=-1,
            available_at="2024-06-01T12:00:00Z", source="fixture:annual-amendment",
        ))
        row = issuer(run_screen(self.dataset, self.cutoff), "CO15")
        self.assertEqual(row["annual_counts"]["complete_years"], 5)
        self.assertEqual(row["metrics"]["profitable_year_fraction"], 0.8)

    def test_price_is_not_visible_before_its_publication(self):
        report = run_screen(self.dataset, timestamp("2024-06-28T15:59:59-04:00"))
        self.assertEqual(report["coverage"]["missing_data"], 16)
        self.assertIn("missing_price", issuer(report, "CO15")["flags"])

    def test_missing_and_stale_observations(self):
        self.dataset["prices"][-1]["period"] = "2024-06-01"
        self.dataset["trailing"][-2]["currency"] = "EUR"
        report = run_screen(self.dataset, self.cutoff)
        self.assertIn("stale_price", issuer(report, "CO15")["flags"])
        self.assertIn("trailing_currency_mismatch", issuer(report, "CO14")["flags"])
        self.assertEqual(report["coverage"]["missing_data"], 2)

    def test_small_sectors_and_ties(self):
        report = run_screen(self.dataset, self.cutoff, min_peers=17)
        self.assertEqual(report["coverage"]["insufficient_peers"], 16)
        self.assertEqual(percentile_ranks([("A", 0), ("B", 0), ("C", 1)]),
                         {"A": 0.25, "B": 0.25, "C": 1})

    def test_debt_free_override_reserves_top_coverage_rank(self):
        self.dataset["trailing"][-1].update(debt=0, interest_expense=0)
        report = run_screen(self.dataset, self.cutoff)
        self.assertEqual(issuer(report, "CO15")["metric_ranks"]["interest_coverage"], 1)
        self.assertAlmostEqual(issuer(report, "CO14")["metric_ranks"]["interest_coverage"], 14 / 15)

    def test_cash_flow_to_debt_flags_a_candidate_with_strong_leverage_and_coverage(self):
        trailing = self.dataset["trailing"][-1]
        trailing["capex"] = 250
        row = issuer(run_screen(self.dataset, self.cutoff), "CO15")

        self.assertEqual(row["metric_ranks"]["interest_coverage"], 1)
        self.assertEqual(row["metric_ranks"]["net_debt_ebitda"], 1)
        self.assertTrue(row["routes"]["compounder"]["eligible"])
        self.assertEqual(row["diagnostics"]["fcf_to_debt"], {
            "ratio": -1.2,
            "free_cash_flow": -30,
            "total_debt": 25,
            "status": "available",
        })

    def test_cash_flow_to_debt_does_not_require_a_quote(self):
        self.dataset["prices"].pop()
        row = issuer(run_screen(self.dataset, self.cutoff), "CO15")
        self.assertEqual(row["status"], "missing_data")
        self.assertEqual(row["diagnostics"]["fcf_to_debt"]["ratio"], 8.0)

    def test_cash_flow_to_debt_reports_undefined_inputs(self):
        trailing = self.dataset["trailing"][-1]
        trailing["debt"] = 0
        trailing["capex"] = None
        row = issuer(run_screen(self.dataset, self.cutoff), "CO15")
        self.assertEqual(row["diagnostics"]["fcf_to_debt"]["status"], "debt_free")
        self.assertIsNone(row["diagnostics"]["fcf_to_debt"]["ratio"])

        for debt, status in [(None, "missing_inputs"), (-1, "invalid_debt"), (25, "missing_inputs")]:
            with self.subTest(debt=debt):
                trailing["debt"] = debt
                row = issuer(run_screen(self.dataset, self.cutoff), "CO15")
                self.assertEqual(row["diagnostics"]["fcf_to_debt"]["status"], status)
                self.assertIsNone(row["diagnostics"]["fcf_to_debt"]["ratio"])

    def test_cash_flow_to_debt_respects_trailing_data_guards(self):
        trailing = self.dataset["trailing"][-1]
        for field, value in [("currency", "EUR"), ("period", "2023-03-31")]:
            with self.subTest(field=field):
                original = trailing[field]
                trailing[field] = value
                report = run_screen(self.dataset, self.cutoff)
                diagnostic = issuer(report, "CO15")["diagnostics"]["fcf_to_debt"]
                self.assertEqual(diagnostic["status"], "unavailable_financials")
                self.assertIsNone(diagnostic["ratio"])
                self.assertEqual(issuer(report, "BANK")["diagnostics"], {})
                trailing[field] = original

    def test_future_membership_rejected(self):
        self.dataset["universe"]["effective_date"] = "2024-06-29"
        with self.assertRaisesRegex(ValueError, "membership snapshot"):
            run_screen(self.dataset, self.cutoff)

    def test_cli_writes_replayable_report(self):
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "snapshot.json"
            input_path.write_text(json.dumps(self.dataset), encoding="utf-8")
            output = subprocess.check_output(
                [sys.executable, "-m", "value_screen", str(input_path), "--as-of", CUTOFF],
                text=True,
            )
        self.assertEqual(json.loads(output), run_screen(self.dataset, self.cutoff))


if __name__ == "__main__":
    unittest.main()
