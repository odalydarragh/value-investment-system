from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from value_screen.evidence import add_evidence, dossier, record_assessment, source_bytes
from value_screen.research import plan_cycle

from .test_research import screen_report


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "research.sqlite"
        jobs = plan_cycle(self.db, screen_report(), budget=2)["jobs"]
        self.key = (self.db, "2024-06", jobs[0]["issuer_id"])
        self.other_key = (self.db, "2024-06", jobs[1]["issuer_id"])
        self.content = self.root / "filing.txt"
        self.content.write_bytes(b"Illustrative quarterly filing")
        self.record = {
            "source_url": "https://example.com/filing#financials",
            "published_at": "2024-05-01T10:00:00-04:00",
            "retrieved_at": "2024-06-28T15:00:00-04:00",
            "locator": "Management discussion, working capital",
            "claim": "Quarterly cash consumption is temporary",
            "observation": "The quarter included a seasonal inventory build",
            "direction": "supports",
            "limitations": "The full-year cash outcome is still unknown",
            "reviewer": "Analyst",
        }
        self.assessment = {
            "conclusion": "supported",
            "reviewed_at": "2024-06-28T17:00:00-04:00",
            "rationale": "Inventory movement explains the quarterly variance",
            "reviewer": "Analyst",
        }

    def add(self, **overrides):
        return add_evidence(*self.key, dict(self.record, **overrides), self.content)

    def test_archive_replay_and_source_sharing(self):
        self.assertEqual(dossier(*self.key)["evidence"], [])
        entry = self.add()
        self.assertEqual(self.add(), entry)
        self.assertEqual(entry["source_url"], "https://example.com/filing")
        add_evidence(*self.other_key, self.record, self.content)
        second = self.add(locator="Cash flow footnote", observation="Cash balances fell")
        report = dossier(*self.key)
        self.assertEqual(report["source_budget"], {"limit": 4, "used": 1})
        self.assertEqual(len(report["evidence"]), 2)
        self.assertEqual(source_bytes(*self.key, second["evidence_id"]), self.content.read_bytes())
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM research_documents").fetchone()[0], 1)

    def test_dates_preserve_relationship_to_screen_cutoff(self):
        self.add()
        self.add(retrieved_at="2024-07-01T09:00:00Z")
        self.add(published_at="2024-07-01T08:00:00Z", retrieved_at="2024-07-01T09:00:00Z",
                 source_url="https://example.com/later-release")
        states = {entry["screen_relation"] for entry in dossier(*self.key)["evidence"]}
        self.assertEqual(states, {"available_at_screen", "collected_after_screen", "published_after_screen"})
        with self.assertRaisesRegex(ValueError, "publication must precede"):
            self.add(published_at="2024-07-01T08:00:00Z")

    def test_concurrent_imports_respect_source_budget(self):
        def attempt(index):
            try:
                self.add(source_url=f"https://example.com/filing/{index}")
                return True
            except ValueError as error:
                self.assertIn("source budget exhausted", str(error))
                return False

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(attempt, range(6)))
        self.assertEqual(sum(outcomes), 4)
        self.assertEqual(dossier(*self.key)["source_budget"], {"limit": 4, "used": 4})
        with self.assertRaisesRegex(ValueError, "no research job"):
            add_evidence(self.db, "2024-06", "BANK", self.record, self.content)

    def test_assessments_are_dated_replayable_and_keep_conflicting_evidence(self):
        first = self.add()
        cited = dict(self.assessment, evidence_ids=[first["evidence_id"]])
        assessed = record_assessment(*self.key, cited)
        self.assertEqual(record_assessment(*self.key, cited), assessed)
        conflicting = self.add(direction="challenges", locator="Debt schedule")
        report = dossier(*self.key)
        self.assertEqual(report["latest_assessment"], assessed)
        self.assertEqual(report["uncited_evidence_ids"], [conflicting["evidence_id"]])
        self.assertEqual({entry["direction"] for entry in report["evidence"]},
                         {"supports", "challenges"})
        record_assessment(*self.key, dict(
            cited, conclusion="mixed", reviewed_at="2024-06-29T13:00:00Z",
            evidence_ids=[first["evidence_id"], conflicting["evidence_id"]],
        ))
        report = dossier(*self.key)
        self.assertEqual([x["conclusion"] for x in report["assessments"]], ["supported", "mixed"])
        self.assertEqual(report["uncited_evidence_ids"], [])

    def test_assessment_rejects_missing_future_and_other_job_evidence(self):
        with self.assertRaisesRegex(ValueError, "requires evidence"):
            record_assessment(*self.key, self.assessment)
        future = self.add(retrieved_at="2024-07-01T12:00:00Z")
        other = add_evidence(*self.other_key, self.record, self.content)
        for entry in (future, other):
            with self.assertRaisesRegex(ValueError, "unavailable for this job"):
                record_assessment(*self.key, dict(self.assessment, evidence_ids=[entry["evidence_id"]]))
        result = record_assessment(*self.key, dict(self.assessment, conclusion="unknown"))
        self.assertEqual(result["evidence_ids"], [])

    def test_cli_import_and_export(self):
        metadata = self.root / "evidence.json"
        metadata.write_text(json.dumps(self.record), encoding="utf-8")
        command = [sys.executable, "-m", "value_screen.evidence"]
        database, cycle, issuer = self.key
        args = [cycle, issuer, "--db", str(database)]
        entry = json.loads(subprocess.check_output([
            *command, "add", *args, "--record", str(metadata), "--file", str(self.content),
        ]))
        report = json.loads(subprocess.check_output([*command, "show", *args]))
        self.assertEqual(report["evidence"][0]["evidence_id"], entry["evidence_id"])
        document = subprocess.check_output([
            *command, "source", cycle, issuer, entry["evidence_id"], "--db", str(database),
        ])
        self.assertEqual(document, self.content.read_bytes())
