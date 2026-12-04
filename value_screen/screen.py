"""Compute raw financial metrics, sector ranks, and research eligibility."""

from collections import Counter, defaultdict
from datetime import date
from itertools import groupby
from math import isfinite
from statistics import mean, median
from zoneinfo import ZoneInfo

from .inputs import named, timestamp, visible_observations


METRICS = {
    "ebit_ev": True,
    "fcf_yield": True,
    "median_roic": True,
    "net_debt_ebitda": False,
    "interest_coverage": True,
    "profitable_year_fraction": True,
}
PILLARS = {
    "value": ("ebit_ev", "fcf_yield"),
    "quality": ("median_roic",),
    "safety": ("net_debt_ebitda", "interest_coverage"),
    "consistency": ("profitable_year_fraction",),
}
TRAILING_FIELDS = (
    "operating_income", "operating_cash_flow", "capex", "debt", "cash",
    "preferred_equity", "minority_interest", "ebitda", "interest_expense",
)
ANNUAL_FIELDS = (
    "operating_income", "operating_cash_flow", "capex", "tax_rate",
    "invested_capital_start", "invested_capital_end",
)
ROUTES = {
    "value": (
        {"value": 0.5, "quality": 0.2, "safety": 0.2, "consistency": 0.1},
        {"value": 0.6, "safety": 0.3},
    ),
    "compounder": (
        {"value": 0.2, "quality": 0.4, "safety": 0.2, "consistency": 0.2},
        {"quality": 0.75, "safety": 0.4, "value": 0.3},
    ),
}
MARKET = ZoneInfo("America/New_York")


def _market_date(instant):
    return instant.astimezone(MARKET).date()


def _members(snapshot, cutoff):
    effective = date.fromisoformat(snapshot["effective_date"])
    published = timestamp(snapshot["available_at"])
    if effective > _market_date(cutoff) or published > cutoff:
        raise ValueError("membership snapshot was not available at the cutoff")

    issuers = set()
    securities = set()
    for row in snapshot["members"]:
        for field in ("issuer_id", "security_id", "ticker", "sector", "kind"):
            named(row, field)
        if row["kind"] not in {"operating", "bank", "insurer", "reit", "excluded"}:
            raise ValueError(f"unsupported member kind: {row['kind']!r}")
        if row["kind"] == "excluded":
            named(row, "exclusion_reason")
        if row["issuer_id"] in issuers or row["security_id"] in securities:
            raise ValueError("membership requires one representative security per issuer")
        issuers.add(row["issuer_id"])
        securities.add(row["security_id"])
    return sorted(snapshot["members"], key=lambda row: row["issuer_id"])


def _annual_metrics(rows, result, as_of):
    roics = []
    profitable_years = []
    complete_years = 0
    for row in rows:
        # Keep the latest five fiscal observations and guard against stale annual history.
        if (as_of - row.period).days > 6 * 366:
            continue
        values = row.values
        result["sources"]["annual"].append(row.provenance())
        if values["currency"] != "USD":
            result["flags"].append("annual_currency_mismatch")
            continue
        ebit, ocf, capex, tax, start, end = (values[field] for field in ANNUAL_FIELDS)
        if None not in (ebit, ocf, capex):
            profitable_years.append(ebit > 0 and ocf > capex)
        if None not in (ebit, tax, start, end) and 0 <= tax <= 1:
            capital = start / 2 + end / 2
            if capital > 0:
                roic = ebit * (1 - tax) / capital
                if isfinite(roic):
                    roics.append(roic)
                    complete_years += int(None not in (ocf, capex))

    result["annual_counts"] = {
        "median_roic": len(roics),
        "profitable_year_fraction": len(profitable_years),
        "complete_years": complete_years,
    }
    if complete_years < 3:
        result["flags"].append("insufficient_complete_annual_history")
        return
    result["metrics"]["median_roic"] = median(roics)
    result["metrics"]["profitable_year_fraction"] = mean(profitable_years)


def _cash_flow_to_debt(free_cash_flow, debt):
    diagnostic = {
        "ratio": None,
        "free_cash_flow": free_cash_flow,
        "total_debt": debt,
        "status": "missing_inputs",
    }
    if debt == 0:
        diagnostic["status"] = "debt_free"
    elif debt is not None and debt < 0:
        diagnostic["status"] = "invalid_debt"
    elif free_cash_flow is not None and debt is not None:
        ratio = free_cash_flow / debt
        if isfinite(ratio):
            diagnostic["ratio"] = ratio
            diagnostic["status"] = "available"
        else:
            diagnostic["status"] = "out_of_range"
    return diagnostic


def _trailing_metrics(values, market_cap, result):
    ebit, ocf, capex, debt, cash, preferred, minority, ebitda, interest = (
        values[field] for field in TRAILING_FIELDS
    )
    metrics = result["metrics"]
    adverse = result["rank_overrides"]
    free_cash_flow = ocf - capex if None not in (ocf, capex) else None
    if free_cash_flow is not None and not isfinite(free_cash_flow):
        free_cash_flow = None
    result["diagnostics"]["fcf_to_debt"] = _cash_flow_to_debt(free_cash_flow, debt)
    net_debt = None
    if None not in (debt, cash) and debt >= 0 and cash >= 0:
        net_debt = debt - cash
        result["capital"]["net_debt"] = net_debt
    if market_cap is not None:
        if free_cash_flow is not None:
            metrics["fcf_yield"] = free_cash_flow / market_cap
        if None not in (net_debt, preferred, minority) and min(preferred, minority) >= 0:
            ev = market_cap + net_debt + preferred + minority
            if isfinite(ev):
                result["capital"]["enterprise_value"] = ev
            if ebit is not None and ev > 0 and isfinite(ev):
                metrics["ebit_ev"] = ebit / ev

    if net_debt is not None and ebitda is not None:
        if ebitda > 0:
            metrics["net_debt_ebitda"] = net_debt / ebitda
        elif net_debt > 0:
            adverse["net_debt_ebitda"] = 0.0
            result["flags"].append("positive_net_debt_nonpositive_ebitda")

    if interest == 0 and debt == 0:
        adverse["interest_coverage"] = 1.0
        result["flags"].append("debt_free_with_zero_interest")
    elif ebit is not None and interest is not None and interest > 0:
        metrics["interest_coverage"] = ebit / interest


def _evaluate(member, prices, trailing, annual, as_of, quote_age, trailing_age):
    result = {
        "member": member,
        "status": "missing_data",
        "flags": [],
        "metrics": {},
        "diagnostics": {},
        "rank_overrides": {},
        "metric_ranks": {},
        "metric_peer_counts": {},
        "capital": {},
        "annual_counts": {},
        "pillars": {},
        "routes": {},
        "sources": {"price": None, "trailing": None, "annual": []},
    }
    kind = member["kind"]
    if kind != "operating":
        result["status"] = "excluded" if kind == "excluded" else "specialist_review"
        return result

    market_cap = None
    if prices:
        price = prices[0]
        result["sources"]["price"] = price.provenance()
        result["capital"].update(price.values)
        cap, close = price.values["market_cap"], price.values["close"]
        if (as_of - price.period).days > quote_age:
            result["flags"].append("stale_price")
        elif price.values["currency"] != "USD":
            result["flags"].append("price_currency_mismatch")
        elif cap is None or close is None or min(cap, close) <= 0:
            result["flags"].append("invalid_price_or_market_cap")
        else:
            market_cap = cap
    else:
        result["flags"].append("missing_price")

    if trailing:
        latest = trailing[0]
        result["sources"]["trailing"] = latest.provenance()
        if (as_of - latest.period).days > trailing_age:
            result["flags"].append("stale_trailing_financials")
        elif latest.values["currency"] != "USD":
            result["flags"].append("trailing_currency_mismatch")
        else:
            _trailing_metrics(latest.values, market_cap, result)
    else:
        result["flags"].append("missing_trailing_financials")

    if "fcf_to_debt" not in result["diagnostics"]:
        # The existing trailing-data flag identifies why the diagnostic is unavailable.
        result["diagnostics"]["fcf_to_debt"] = {
            "ratio": None,
            "free_cash_flow": None,
            "total_debt": None,
            "status": "unavailable_financials",
        }

    _annual_metrics(annual[:5], result, as_of)
    for metric, value in list(result["metrics"].items()):
        if not isfinite(value):
            del result["metrics"][metric]
    for metric in METRICS.keys() - result["metrics"].keys() - result["rank_overrides"].keys():
        result["flags"].append(f"undefined:{metric}")
    result["flags"] = sorted(set(result["flags"]))
    return result


def percentile_ranks(items):
    """Rank ascending (worst first) using average ties on the closed interval [0, 1]."""
    ordered = sorted(items, key=lambda item: item[1])
    if len(ordered) == 1:
        return {ordered[0][0]: 0.5}
    ranks = {}
    position = 0
    for _, tied in groupby(ordered, key=lambda item: item[1]):
        group = list(tied)
        average = (position + (len(group) - 1) / 2) / (len(ordered) - 1)
        ranks.update((issuer, average) for issuer, _ in group)
        position += len(group)
    return ranks


def _rank_sector(rows, min_peers):
    for metric, higher_is_better in METRICS.items():
        direction = 1 if higher_is_better else -1
        observations = [
            (row["member"]["issuer_id"], (1, direction * row["metrics"][metric]))
            for row in rows if metric in row["metrics"]
        ]
        observations.extend(
            (row["member"]["issuer_id"], (2 * row["rank_overrides"][metric], 0))
            for row in rows if metric in row["rank_overrides"]
        )
        peer_count = len(observations)
        ranks = percentile_ranks(observations) if peer_count >= min_peers else {}
        for row in rows:
            row["metric_peer_counts"][metric] = peer_count
            if peer_count < min_peers:
                continue
            rank = row["rank_overrides"].get(metric, ranks.get(row["member"]["issuer_id"]))
            if rank is not None:
                row["metric_ranks"][metric] = rank

    for row in rows:
        for pillar, components in PILLARS.items():
            ranks = row["metric_ranks"]
            if all(component in ranks for component in components):
                row["pillars"][pillar] = mean(ranks[component] for component in components)
        if len(row["pillars"]) == len(PILLARS):
            row["status"] = "scored"
        elif not any(flag.startswith("undefined:") for flag in row["flags"]):
            row["status"] = "insufficient_peers"


def _route_scores(scored, route_config):
    for route, (weights, thresholds) in route_config.items():
        for row in scored:
            pillars = row["pillars"]
            score = sum(weights[pillar] * pillars[pillar] for pillar in PILLARS)
            failed = [pillar for pillar, floor in thresholds.items() if pillars[pillar] < floor]
            row["routes"][route] = {
                "score": score,
                "eligible": not failed,
                "failed_pillars": failed,
            }
        ranks = percentile_ranks(
            (row["member"]["issuer_id"], row["routes"][route]["score"]) for row in scored
        )
        for row in scored:
            row["routes"][route].update(
                universe_percentile=ranks[row["member"]["issuer_id"]],
                percentile_denominator=len(scored),
            )


def _route_config(overrides):
    if set(overrides) - ROUTES.keys():
        raise ValueError("unknown research route")
    config = {}
    for route, (defaults, floors) in ROUTES.items():
        override = overrides.get(route, {})
        if set(override) - {"weights", "minimums"}:
            raise ValueError(f"unknown configuration key for {route}")
        weights = override.get("weights", defaults)
        thresholds = override.get("minimums", floors)
        if set(weights) != PILLARS.keys() or set(thresholds) - PILLARS.keys():
            raise ValueError(f"invalid pillar keys for {route}")
        if any(
            type(value) not in (int, float) or not 0 <= value <= 1
            for value in [*weights.values(), *thresholds.values()]
        ) or abs(sum(weights.values()) - 1) > 1e-9:
            raise ValueError(f"invalid weights or minimums for {route}")
        config[route] = (weights, thresholds)
    return config


def run_screen(dataset, cutoff, *, min_peers=15, max_quote_age=7, max_trailing_age=185, routes=None):
    if cutoff.utcoffset() is None:
        raise ValueError("cutoff needs a UTC offset")
    if min_peers < 2 or max_quote_age < 0 or max_trailing_age < 0:
        raise ValueError("require at least two peers and nonnegative maximum ages")
    as_of = _market_date(cutoff)
    route_config = _route_config(routes or {})
    snapshot = dataset["universe"]
    members = _members(snapshot, cutoff)
    window = {"cutoff": cutoff, "as_of": as_of}
    prices = visible_observations(
        dataset["prices"], key="security_id", fields=("close", "market_cap"), **window
    )
    trailing = visible_observations(
        dataset["trailing"], key="issuer_id", fields=TRAILING_FIELDS, **window
    )
    annual = visible_observations(
        dataset["annual"], key="issuer_id", fields=ANNUAL_FIELDS, **window
    )
    rows = [
        _evaluate(
            member,
            prices.get(member["security_id"], []),
            trailing.get(member["issuer_id"], []),
            annual.get(member["issuer_id"], []),
            as_of,
            max_quote_age,
            max_trailing_age,
        )
        for member in members
    ]
    sectors = defaultdict(list)
    for row in rows:
        if row["member"]["kind"] == "operating":
            sectors[row["member"]["sector"]].append(row)
    for sector_rows in sectors.values():
        _rank_sector(sector_rows, min_peers)

    scored = [row for row in rows if row["status"] == "scored"]
    _route_scores(scored, route_config)
    return {
        "screen_version": 1,
        "cutoff": cutoff.isoformat(),
        "universe": {
            "name": named(snapshot, "name"),
            "source": named(snapshot, "source"),
            "effective_date": snapshot["effective_date"],
            "available_at": snapshot["available_at"],
            "members": len(members),
        },
        "settings": {
            "min_peers": min_peers,
            "max_quote_age": max_quote_age,
            "max_trailing_age": max_trailing_age,
            "routes": {
                route: {"weights": weights, "minimums": thresholds}
                for route, (weights, thresholds) in route_config.items()
            },
        },
        "coverage": dict(Counter(row["status"] for row in rows)),
        "issuers": rows,
    }
