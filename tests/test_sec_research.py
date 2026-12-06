from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest

from value_screen.inputs import timestamp
from value_screen.research import plan_cycle
from value_screen.sec_research import FetchFailure, archived_bytes, collect

from .test_research import screen_report


CIK = "0000047217"
OTHER = "0000320193"
CUTOFF = "2024-06-30T12:00:00Z"


class SecResearchTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "research.sqlite"
        self.report = screen_report()
        self.report["issuers"][-1]["member"]["issuer_id"] = CIK
        self.report["issuers"][-2]["member"]["issuer_id"] = OTHER
        self.filing_rows = [
            ("10-K", "0000047217-23-000055", "2023-12-01T22:00:00Z", "annual.htm", ""),
            ("10-Q", "0000047217-24-000012", "2024-05-30T20:30:00Z", "quarter.htm", ""),
            ("10-Q", "0000047217-24-000013", "2024-07-01T20:30:00Z", "future.htm", ""),
            ("8-K", "0000047217-24-000014", "2024-06-27T14:00:00Z", "earnings.htm", "2.02,9.01"),
            ("8-K", "0000047217-24-000015", "2024-06-28T14:00:00Z", "unrelated.htm", "5.02"),
        ]
        self.calls = []

    def cache(self, issuer=CIK, rows=None):
        keys = ("form", "accessionNumber", "acceptanceDateTime", "primaryDocument", "items")
        columns = dict(zip(keys, zip(*(rows or self.filing_rows))))
        data = {"cik": issuer, "filings": {"recent": columns}}
        (self.root / f"CIK{issuer}-submissions.json").write_text(json.dumps(data), encoding="utf-8")

    def download(self, url, _agent, timeout):
        self.calls.append(url)
        self.assertTrue(0 < timeout <= 20)
        return ("Archived " + url).encode()

    def run_collection(self, download=None, cycle="2024-06", as_of=CUTOFF):
        return collect(self.db, cycle, self.root, timestamp(as_of), "Test case",
                       seconds=3, download=download or self.download)

    def test_selects_only_queued_issuer_and_cutoff_visible_filings(self):
        plan_cycle(self.db, self.report, budget=1)
        self.cache()
        self.cache(OTHER)
        result = self.run_collection()
        self.assertEqual(len(result["sources"]), 3)
        self.assertTrue(all(source["issuer_id"] == CIK for source in result["sources"]))
        expected = ["quarter.htm", "annual.htm", "earnings.htm"]
        self.assertEqual([url.split("/")[-1] for url in self.calls], expected)
        for source in result["sources"]:
            self.assertEqual(source["state"], "archived")
            self.assertEqual(source["attempts"], 1)
            raw = archived_bytes(self.db, "2024-06", CIK, source["accession"])
            self.assertEqual(raw, ("Archived " + source["url"]).encode())
        self.assertEqual(self.run_collection(), result)
        self.assertEqual(len(self.calls), 3)
        with self.assertRaisesRegex(ValueError, "another cutoff"):
            self.run_collection(as_of="2024-06-30T13:00:00Z")

    def test_preserves_request_budget_through_failed_retries(self):
        plan_cycle(self.db, self.report, budget=1)
        self.cache()

        def unavailable(url, agent, timeout):
            self.download(url, agent, timeout)
            raise FetchFailure("temporary failure", retry=True)

        first = self.run_collection(unavailable)
        self.assertEqual([source["attempts"] for source in first["sources"]], [1, 1, 1])
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE sec_collection_sources SET retry_at = 0")
        second = self.run_collection(unavailable)
        self.assertEqual(len(self.calls), 4)
        self.assertTrue(all(source["state"] == "budget_exhausted" for source in second["sources"]))
        self.assertEqual(self.run_collection(unavailable), second)

    def test_provider_backoff_survives_rerun(self):
        plan_cycle(self.db, self.report, budget=1)
        self.cache()

        def throttled(url, agent, timeout):
            self.download(url, agent, timeout)
            raise FetchFailure("SEC HTTP 429", retry=True, provider_delay=60)

        first = self.run_collection(throttled)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.run_collection(throttled), first)
        self.assertEqual(len(self.calls), 1)

    def test_interrupted_reservation_is_charged_and_recovered(self):
        plan_cycle(self.db, self.report, budget=1)
        self.cache()

        def stopped(url, agent, timeout):
            self.download(url, agent, timeout)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.run_collection(stopped)
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE sec_collection_sources SET lease_until = ?", (time.time() - 1,))
        result = self.run_collection()
        self.assertEqual(sum(row["attempts"] for row in result["sources"]), 4)
        self.assertTrue(all(row["state"] == "archived" for row in result["sources"]))

    def test_concurrent_worker_does_not_duplicate_active_request(self):
        plan_cycle(self.db, self.report, budget=1)
        self.cache()
        started = threading.Event()
        release = threading.Event()

        def slow(url, agent, timeout):
            started.set()
            self.assertTrue(release.wait(2))
            return self.download(url, agent, timeout)

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.run_collection, slow)
            try:
                self.assertTrue(started.wait(2))
                concurrent = self.run_collection()
                self.assertEqual(sum(row["attempts"] for row in concurrent["sources"]), 1)
            finally:
                release.set()
            pending.result()
        self.assertEqual(len(self.calls), 3)

    def test_reuses_archives_across_cycles_without_new_fetches(self):
        plan_cycle(self.db, self.report, budget=1)
        self.cache()
        self.run_collection()
        july = deepcopy(self.report)
        july["cutoff"] = "2024-07-01T12:00:00Z"
        plan_cycle(self.db, july, budget=1)
        result = self.run_collection(cycle="2024-07", as_of="2024-07-01T12:00:00Z")
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(all(row["state"] == "archived" and row["attempts"] == 0
                            for row in result["sources"]))

    def test_empty_queue_and_missing_cache_make_no_requests(self):
        plan_cycle(self.db, self.report, budget=1)
        result = self.run_collection()
        self.assertEqual(result["gaps"], [{"issuer_id": CIK, "reason": "missing_cached_submissions"}])
        self.assertEqual(self.calls, [])
        self.report["cutoff"] = "2024-07-01T12:00:00Z"
        plan_cycle(self.db, self.report, budget=0)
        empty = self.run_collection(cycle="2024-07", as_of="2024-07-01T12:00:00Z")
        self.assertEqual(empty["sources"], [])
        self.assertEqual(self.calls, [])
