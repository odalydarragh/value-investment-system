import json
from pathlib import Path
import tempfile
import unittest

from value_screen.inputs import timestamp
from value_screen.screen import run_screen
from value_screen.sec_import import build_snapshot


CIK = "0000000001"
ORIGINAL = "0000000001-25-000001"
AMENDED = "0000000001-26-000001"
END = "2025-09-30"
START = "2024-10-01"


class SecImportTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.member = {
            "issuer_id": CIK, "security_id": "TEST", "ticker": "TEST",
            "sector": "Industrials", "kind": "operating", "single_common_class": True,
            "debt_tags": ["DebtCurrent", "LongTermDebtNoncurrent"],
        }
        self.manifest = {"universe": {
            "name": "Import test", "effective_date": "2025-12-01",
            "available_at": "2025-12-01T10:00:00Z", "source": "fixture",
            "members": [self.member],
        }}
        self.submissions = {"cik": CIK, "filings": {"recent": {
            "form": ["10-K", "10-K/A"],
            "reportDate": [END, END],
            "accessionNumber": [ORIGINAL, AMENDED],
            "acceptanceDateTime": ["2025-11-30T22:00:00Z", "2026-01-15T13:00:00Z"],
        }}}
        self.company = {"cik": 1, "facts": {"us-gaap": {}, "dei": {}}}
        for tag, value in {
            "OperatingIncomeLoss": 120,
            "NetCashProvidedByUsedInOperatingActivities": 100,
            "PaymentsToAcquireProductiveAssets": 25,
            "DepreciationDepletionAndAmortization": 10,
            "InterestExpense": 12,
        }.items():
            self.add_fact(tag, value, start=START)
            self.add_fact(tag, value + 1, start=START, accession=AMENDED)
        self.add_fact("OperatingIncomeLoss", 999, start="2025-07-01")
        for tag, value in {
            "DebtCurrent": 20,
            "LongTermDebtNoncurrent": 50,
            "CashAndCashEquivalentsAtCarryingValue": 10,
            "StockholdersEquity": 90,
            "PreferredStockValue": 0,
            "MinorityInterest": 0,
        }.items():
            self.add_fact(tag, value)
            self.add_fact(tag, value, end="2024-09-30")
        self.add_fact("EntityCommonStockSharesOutstanding", 100, end="2025-11-15",
                      taxonomy="dei", unit="shares")
        self.add_fact("EntityCommonStockSharesOutstanding", 200, end="2025-11-16",
                      taxonomy="dei", unit="shares", accession=AMENDED)
        self.prices = self.root / "prices.csv"
        self.prices.write_text(
            "security_id,period,available_at,close,source\n"
            "TEST,2025-12-01,2025-12-01T16:05:00-05:00,10,fixture:close\n",
            encoding="utf-8",
        )

    def add_fact(self, tag, value, *, end=END, accession=ORIGINAL, taxonomy="us-gaap",
                 unit="USD", **fields):
        concept = self.company["facts"][taxonomy].setdefault(tag, {"units": {}})
        rows = concept["units"].setdefault(unit, [])
        rows.append({"end": end, "accn": accession, "val": value, **fields})

    def build(self):
        for name, blob in (("submissions", self.submissions), ("companyfacts", self.company)):
            (self.root / f"CIK{CIK}-{name}.json").write_text(json.dumps(blob), encoding="utf-8")
        return build_snapshot(self.manifest, self.root, self.prices)

    def test_import_uses_annual_periods_and_filing_acceptance(self):
        snapshot = self.build()
        first, amended = snapshot["trailing"]
        self.assertEqual((first["operating_income"], first["capex"], first["ebitda"]), (120, 25, 130))
        self.assertEqual(first["debt"], 70)
        self.assertEqual(snapshot["annual"][0]["invested_capital_start"], 150)
        self.assertEqual(amended["available_at"], "2026-01-15T13:00:00+00:00")
        earlier = run_screen(snapshot, timestamp("2025-12-01T16:05:00-05:00"))
        self.assertEqual(earlier["issuers"][0]["metrics"]["interest_coverage"], 10)
        earlier_recipe = first["lineage"]["debt:" + END]
        self.assertEqual(earlier_recipe["sum_of_tags"], self.member["debt_tags"])

    def test_market_cap_uses_only_visible_share_counts(self):
        data = self.build()
        quote = data["prices"][0]
        self.assertEqual(quote["market_cap"], 1000)
        self.assertEqual(quote["lineage"]["market_cap"]["accession"], ORIGINAL)
        self.member["single_common_class"] = False
        self.assertIsNone(self.build()["prices"][0]["market_cap"])

    def test_duplicate_conflicting_facts_stay_undefined(self):
        self.add_fact("OperatingIncomeLoss", 122, start=START)
        self.assertIsNone(self.build()["trailing"][0]["operating_income"])

    def test_price_timestamp_must_follow_close(self):
        self.prices.write_text(self.prices.read_text().replace("16:05:00", "15:59:59"))
        with self.assertRaisesRegex(ValueError, "precedes market close"):
            self.build()
