from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from value_screen.inputs import timestamp
from value_screen.research import plan_cycle, show_cycle
from value_screen.screen import run_screen

from .fixture import CUTOFF, snapshot


def screen_report():
    return run_screen(snapshot(), timestamp(CUTOFF))


def full_universe_report():
    """Build 499 operating issuers with distinct identifiers and one specialist."""
    data = snapshot()
    data["universe"]["members"] = data["universe"]["members"][:1]
    quote = data["prices"][0]
    trailing = data["trailing"][-1]
    annual = data["annual"][-5:]
    data.update(prices=[], trailing=[], annual=[])
    for index in range(499):
        issuer = f"ISSUER-{index:03}"
        security = f"{issuer}-A"
        data["universe"]["members"].append({
            "issuer_id": issuer, "security_id": security, "ticker": issuer,
            "kind": "operating", "sector": "Industrials",
        })
        data["prices"].append(dict(quote, security_id=security, market_cap=1000 + index))
        data["trailing"].append(dict(
            trailing, issuer_id=issuer, debt=25 + index, operating_income=200 - index / 4
        ))
        data["annual"].extend(dict(
            row, issuer_id=issuer, operating_income=200 - index / 4
        ) for row in annual)
    return run_screen(data, timestamp(CUTOFF))


class ResearchQueueTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "research.sqlite"
        self.report = screen_report()

    def test_capacity_on_full_universe_and_idempotent_replay(self):
        report = full_universe_report()
        self.assertEqual(report["universe"]["members"], 500)
        plan = plan_cycle(self.db, report)
        self.assertEqual((plan["reserved"], plan["remaining"]), (10, 0))
        self.assertEqual(len({job["issuer_id"] for job in plan["jobs"]}), 10)
        self.assertEqual([job["route"] for job in plan["jobs"]], ["value", "compounder"] * 5)
        self.assertEqual(plan_cycle(self.db, report), plan)
        self.assertEqual(show_cycle(self.db, "2024-06"), plan)
        self.assertTrue(all(row["reason"] == "budget_exhausted" for row in plan["deferred"]))

    def test_dual_qualifier_and_policy_skips(self):
        policy = {"outside_competence": ["CO15"], "current_dossiers": ["CO14"]}
        plan = plan_cycle(self.db, self.report, budget=3, policy=policy)
        jobs = plan["jobs"]
        self.assertEqual([job["issuer_id"] for job in jobs], ["CO13", "CO12", "CO11"])
        self.assertEqual([job["route"] for job in jobs], ["value", "compounder", "value"])
        skipped = {row["issuer_id"]: row["reason"] for row in plan["deferred"]}
        self.assertEqual(skipped["CO15"], "outside_competence")
        self.assertEqual(skipped["CO14"], "current_dossiers")

    def test_unused_route_capacity_and_stable_tie_break(self):
        for row in self.report["issuers"]:
            if row["status"] == "scored":
                row["routes"]["compounder"]["eligible"] = False
                row["routes"]["value"]["score"] = 0.75
        jobs = plan_cycle(self.db, self.report, budget=3)["jobs"]
        self.assertEqual([job["issuer_id"] for job in jobs], ["CO09", "CO10", "CO11"])
        self.assertTrue(all(job["route"] == "value" for job in jobs))

    def test_manual_nomination_reserves_a_slot(self):
        nomination = {"issuer_id": "BANK", "reason": "Specialist review",
                      "question": "How does the capital buffer behave under stress?"}
        plan = plan_cycle(self.db, self.report, budget=2, policy={"nominations": [nomination]})
        self.assertEqual(plan["reserved"], 2)
        job = plan["jobs"][0]
        self.assertEqual(job["issuer_id"], "BANK")
        self.assertEqual(job["route"], "manual")
        self.assertEqual(job["question"]["prompt"], nomination["question"])

    def test_model_specific_questions_and_cash_shortfall_priority(self):
        data = snapshot()
        data["trailing"][-1]["capex"] = 250
        report = run_screen(data, timestamp(CUTOFF))
        policy = {"business_models": {"CO14": "consumer_brand", "CO15": "consumer_brand"}}
        jobs = plan_cycle(self.db, report, policy=policy)["jobs"]
        questions = {job["issuer_id"]: job["question"]["kind"] for job in jobs}
        self.assertEqual(questions["CO14"], "consumer_brand")
        self.assertEqual(questions["CO15"], "cash_shortfall")

    def test_conflicting_inputs_do_not_change_saved_cycle(self):
        saved = plan_cycle(self.db, self.report, budget=2)
        changed = deepcopy(self.report)
        changed["cutoff"] = "2024-06-29T16:05:00-04:00"
        for report, budget in [(self.report, 3), (changed, 2)]:
            with self.assertRaisesRegex(ValueError, "already planned with different inputs"):
                plan_cycle(self.db, report, budget=budget)
        self.assertEqual(show_cycle(self.db, "2024-06"), saved)
        changed["cutoff"] = "2024-07-01T16:05:00-04:00"
        self.assertEqual(plan_cycle(self.db, changed)["cycle"], "2024-07")

    def test_concurrent_replays_reserve_slots_once(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = list(pool.map(lambda _: plan_cycle(self.db, self.report, budget=3), range(2)))
        self.assertEqual(jobs[0], jobs[1])
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM research_jobs").fetchone()[0], 3)

    def test_policy_error_leaves_no_cycle_and_empty_plan_is_valid(self):
        with self.assertRaisesRegex(ValueError, "unknown issuers"):
            plan_cycle(self.db, self.report, policy={"outside_competence": ["UNKNOWN"]})
        self.assertFalse(self.db.exists())
        plan = plan_cycle(self.db, self.report, budget=0)
        self.assertEqual(plan["jobs"], [])
        self.assertTrue(all(row["reason"] == "budget_exhausted" for row in plan["deferred"]))

    def test_cli_pipeline_and_saved_queue(self):
        input_file = self.root / "snapshot.json"
        report_file = self.root / "report.json"
        input_file.write_text(json.dumps(snapshot()), encoding="utf-8")
        report_file.write_bytes(subprocess.check_output(
            [sys.executable, "-m", "value_screen", str(input_file), "--as-of", CUTOFF]
        ))
        command = [sys.executable, "-m", "value_screen.research"]
        plan = subprocess.check_output(
            [*command, "plan", str(report_file), "--db", str(self.db), "--budget", "2"]
        )
        saved = subprocess.check_output(
            [*command, "show", "2024-06", "--db", str(self.db)]
        )
        self.assertEqual(json.loads(plan), json.loads(saved))
        self.assertEqual(json.loads(saved)["reserved"], 2)
