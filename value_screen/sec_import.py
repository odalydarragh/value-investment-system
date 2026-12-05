"""Build a screen snapshot from cached SEC annual filings and local close prices."""

import argparse
import csv
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import sleep
from urllib.request import Request, urlopen

from .inputs import named, timestamp
from .screen import MARKET


FLOW_TAGS = {
    "operating_income": ("OperatingIncomeLoss",),
    "operating_cash_flow": ("NetCashProvidedByUsedInOperatingActivities",),
    "capex": ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"),
    "depreciation": ("DepreciationDepletionAndAmortization",
                     "DepreciationDepletionAndAmortizationPropertyPlantAndEquipment"),
    "interest_expense": ("InterestExpense", "InterestExpenseDebt"),
}
BALANCE_TAGS = {
    "cash": ("CashAndCashEquivalentsAtCarryingValue",),
    "equity": ("StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
               "StockholdersEquity"),
    "preferred_equity": ("PreferredStockValue", "PreferredStockValueOutstanding"),
    "minority_interest": ("MinorityInterest",),
}
FORMS = {"10-K", "10-K/A"}
ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")


def _cache(path):
    raw = path.read_bytes()
    return json.loads(raw), sha256(raw).hexdigest()


def _filings(submissions):
    recent = submissions["filings"]["recent"]
    fields = ("form", "reportDate", "accessionNumber", "acceptanceDateTime")
    filings = {}
    for form, end, accession, accepted in zip(*(recent[k] for k in fields), strict=True):
        if not ACCESSION.fullmatch(accession):
            raise ValueError(f"invalid SEC accession: {accession}")
        if accepted:
            filings[accession] = (form, end, timestamp(accepted))
    return filings


def _index(facts, taxonomy, unit, accessions):
    indexed = {}
    for tag, concept in facts.get(taxonomy, {}).items():
        for fact in concept["units"].get(unit, []):
            if fact["accn"] not in accessions:
                continue
            key = (fact["accn"], fact["end"], tag)
            indexed.setdefault(key, []).append(fact)
    return indexed


def _lookup(index, accession, end, tags, *, duration):
    for tag in tags:
        matches = {}
        for fact in index.get((accession, end.isoformat(), tag), ()):
            start = date.fromisoformat(fact["start"]) if "start" in fact else None
            if duration and (start is None or not 348 <= (end - start).days <= 380):
                continue
            if not duration and start is not None:
                continue
            matches[(start, fact["val"])] = tag
        if matches:
            if len(matches) != 1:
                return None, None, None
            (start, value), concept = next(iter(matches.items()))
            return value, concept, start
    return None, None, None


def _issuer_rows(company, submissions, member, overrides):
    issuer = member["issuer_id"]
    filings = _filings(submissions)
    annual_filings = {accn for accn, (form, end, _) in filings.items() if form in FORMS and end}
    index = _index(company["facts"], "us-gaap", "USD", annual_filings)
    recipes = member["debt_tags"]
    if not recipes or not isinstance(recipes, list) or len(set(recipes)) != len(recipes):
        raise ValueError(f"{issuer}: specify distinct, non-overlapping debt tags")
    tax = member.get("normalized_tax_rate", 0.25)
    if type(tax) not in (float, int) or not 0 <= tax <= 1:
        raise ValueError(f"{issuer}: invalid normalized tax rate")

    annual, trailing = [], []
    for accession in sorted(annual_filings, key=lambda key: filings[key][2]):
        _, end_text, accepted = filings[accession]
        end = date.fromisoformat(end_text)
        source = f"https://www.sec.gov/Archives/edgar/data/{int(issuer)}/{accession.replace('-', '')}/{accession}-index.htm"
        adjustments = overrides.get(accession, {})
        lineage = {}

        def read(field, tags, at=end, duration=False):
            value, tag, start = _lookup(index, accession, at, tags, duration=duration)
            if tag:
                lineage[f"{field}:{at}"] = {"tag": tag, "start": str(start) if start else None}
            return value, start

        def balance(field, at=end):
            if field == "debt":
                parts = [read("debt", (tag,), at)[0] for tag in recipes]
                if all(value is not None for value in parts):
                    lineage[f"debt:{at}"] = {"sum_of_tags": recipes}
                    return sum(parts)
                return None
            return read(field, BALANCE_TAGS[field], at)[0]

        flows = {}
        starts = set()
        for field, tags in FLOW_TAGS.items():
            value, start = read(field, tags, duration=True)
            flows[field] = value
            if start is not None:
                starts.add(start)
        balance_end = {field: balance(field) for field in ("debt", *BALANCE_TAGS)}

        def adjust(field, value):
            if field not in adjustments:
                return value
            override = adjustments[field]
            reference = named(override, "reference")
            value = override["value"]
            if type(value) not in (int, float) or not isfinite(value):
                raise ValueError(f"{issuer} {field}: override needs a finite value")
            lineage[f"override:{field}"] = {"reference": reference}
            return value

        for field in balance_end:
            balance_end[field] = adjust(field, balance_end[field])
        for field in flows:
            flows[field] = adjust(field, flows[field])
        if len(starts) > 1:
            raise ValueError(f"{issuer} {accession}: inconsistent annual fiscal periods")
        if not starts:
            # Publication records with no annual figures cannot replace a full filing.
            continue
        opening = next(iter(starts)) - timedelta(days=1)

        def invested(debt, equity, cash):
            return debt + equity - cash if None not in (debt, equity, cash) else None

        start_capital = invested(*(balance(field, opening) for field in ("debt", "equity", "cash")))
        end_capital = invested(*(balance_end[field] for field in ("debt", "equity", "cash")))
        core = {field: flows[field] for field in ("operating_income", "operating_cash_flow", "capex")}
        common = {
            "issuer_id": issuer, "period": end_text, "available_at": accepted.isoformat(),
            "currency": "USD", "source": source, "accession": accession, "lineage": lineage,
        }
        annual.append({
            **common, **core, "tax_rate": tax,
            "invested_capital_start": adjust("invested_capital_start", start_capital),
            "invested_capital_end": adjust("invested_capital_end", end_capital),
        })
        ebit, depreciation = flows["operating_income"], flows["depreciation"]
        trailing.append({
            **common, **core, "debt": balance_end["debt"], "cash": balance_end["cash"],
            "preferred_equity": balance_end["preferred_equity"],
            "minority_interest": balance_end["minority_interest"],
            "interest_expense": flows["interest_expense"],
            "ebitda": ebit + depreciation if None not in (ebit, depreciation) else None,
        })
    return annual, trailing, filings


def _read_prices(csv_file, members, sec_data):
    prices = []
    with Path(csv_file).open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            security = named(row, "security_id")
            member = members[security]
            instant = timestamp(row["available_at"])
            session = date.fromisoformat(row["period"])
            local = instant.astimezone(MARKET)
            cutoff = row.get("session_close")
            session_close = (timestamp(cutoff).astimezone(MARKET) if cutoff
                             else datetime.combine(session, time(16), MARKET))
            if session_close.date() != session or local < session_close:
                raise ValueError(f"{security}: closing price timestamp precedes market close")
            close = float(row["close"])
            if not isfinite(close) or close <= 0:
                raise ValueError(f"{security}: close must be finite and positive")
            source = named(row, "source")
            market_cap = None
            lineage = {"close": source}
            explicit_cap = row.get("market_cap")
            if explicit_cap:
                market_cap = float(explicit_cap)
                if not isfinite(market_cap) or market_cap <= 0:
                    raise ValueError(f"{security}: market cap must be finite and positive")
                lineage["market_cap"] = named(row, "market_cap_source")
            elif member.get("single_common_class") and member["issuer_id"] in sec_data:
                facts, filings = sec_data[member["issuer_id"]]
                tag = "EntityCommonStockSharesOutstanding"
                candidates = [
                    fact for fact in facts.get("dei", {}).get(tag, {}).get("units", {}).get("shares", ())
                    if fact["accn"] in filings and filings[fact["accn"]][0] in FORMS | {"10-Q", "10-Q/A"}
                    and filings[fact["accn"]][2] <= instant
                    and 0 <= (session - date.fromisoformat(fact["end"])).days <= 185
                ]
                if candidates:
                    ordering = lambda fact: (fact["end"], filings[fact["accn"]][2])
                    latest = max(candidates, key=ordering)
                    tied_values = {fact["val"] for fact in candidates if ordering(fact) == ordering(latest)}
                    if len(tied_values) == 1 and latest["val"] > 0:
                        market_cap = close * latest["val"]
                        lineage["market_cap"] = {
                            "shares": latest["val"], "share_count_date": latest["end"],
                            "accession": latest["accn"], "tag": tag,
                        }
            prices.append({
                "security_id": security, "period": session.isoformat(),
                "available_at": instant.isoformat(), "currency": "USD", "close": close,
                "market_cap": market_cap, "source": source, "lineage": lineage,
            })
    return prices


def build_snapshot(manifest, cache_dir, price_file):
    directory = Path(cache_dir)
    universe = manifest["universe"]
    members = {member["security_id"]: member for member in universe["members"]}
    if len(members) != len(universe["members"]):
        raise ValueError("security IDs must be unique")
    annual, trailing, sec_data, fingerprints = [], [], {}, {}
    for member in members.values():
        if member["kind"] != "operating":
            continue
        issuer = named(member, "issuer_id")
        if not re.fullmatch(r"[0-9]{10}", issuer):
            raise ValueError(f"issuer ID must be a ten-digit SEC CIK: {issuer}")
        company, company_hash = _cache(directory / f"CIK{issuer}-companyfacts.json")
        submissions, submissions_hash = _cache(directory / f"CIK{issuer}-submissions.json")
        if int(company["cik"]) != int(issuer) or int(submissions["cik"]) != int(issuer):
            raise ValueError(f"SEC files do not match {issuer}")
        rows, trailing_rows, filings = _issuer_rows(company, submissions, member, member.get("overrides", {}))
        annual.extend(rows)
        trailing.extend(trailing_rows)
        sec_data[issuer] = (company["facts"], filings)
        fingerprints[issuer] = {"companyfacts": company_hash, "submissions": submissions_hash}
    result = {
        "universe": universe, "annual": annual, "trailing": trailing,
        "prices": _read_prices(price_file, members, sec_data), "sec_file_sha256": fingerprints,
    }
    return result


def fetch_cache(manifest, cache_dir, user_agent):
    """Populate missing files from the SEC's public data API at up to five requests per second."""
    directory = Path(cache_dir)
    directory.mkdir(parents=True, exist_ok=True)
    for member in manifest["universe"]["members"]:
        if member["kind"] != "operating":
            continue
        issuer = named(member, "issuer_id")
        if not re.fullmatch(r"[0-9]{10}", issuer):
            raise ValueError(f"issuer ID must be a ten-digit SEC CIK: {issuer}")
        for suffix, endpoint in (
            ("companyfacts", f"api/xbrl/companyfacts/CIK{issuer}.json"),
            ("submissions", f"submissions/CIK{issuer}.json"),
        ):
            destination = directory / f"CIK{issuer}-{suffix}.json"
            if destination.exists():
                continue
            request = Request(f"https://data.sec.gov/{endpoint}", headers={"User-Agent": user_agent})
            with urlopen(request, timeout=30) as response:
                raw = response.read()
            if int(json.loads(raw)["cik"]) != int(issuer):
                raise ValueError(f"SEC response does not match {issuer}")
            with NamedTemporaryFile(dir=directory, delete=False) as temp:
                temp.write(raw)
            temporary = Path(temp.name)
            try:
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
            sleep(0.2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--prices", type=Path, required=True)
    parser.add_argument("--sec-user-agent", help="organization and email for downloading missing SEC files")
    args = parser.parse_args()
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        if args.sec_user_agent:
            fetch_cache(manifest, args.cache, args.sec_user_agent)
        print(json.dumps(build_snapshot(manifest, args.cache, args.prices),
                         sort_keys=True, indent=2, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f"SEC import: {error}\n")


if __name__ == "__main__":
    main()
