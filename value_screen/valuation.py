"""Value an operating company with earnings power and five-year FCFF scenarios."""

from math import fsum, isfinite

from .inputs import named, timestamp


SCENARIOS = ("downside", "base", "upside")


def amount(record, key, *, minimum=None, maximum=None):
    value = record[key]
    if (type(value) not in (int, float) or not isfinite(value)
            or (minimum is not None and value < minimum)
            or (maximum is not None and value > maximum)):
        raise ValueError(f"{key} must be a finite number within its allowed range")
    return value


def _positive(record, key, maximum=None):
    value = amount(record, key, minimum=0, maximum=maximum)
    if value == 0:
        raise ValueError(f"{key} must be positive")
    return value


def _equity_value(enterprise, bridge):
    equity = fsum((enterprise, bridge["cash"], -bridge["debt"],
                   -bridge["preferred_equity"], -bridge["minority_interest"]))
    return {"enterprise_value": enterprise, "equity_value": equity,
            "per_share": equity / bridge["diluted_shares"]}


def _operating_cash_flow(ebit, tax_rate, depreciation, capex, working_capital_change):
    # A loss receives no immediate tax shield in this version.
    tax = max(ebit, 0) * tax_rate
    return ebit - tax + depreciation - capex - working_capital_change


def _scenario(inputs, bridge):
    rate = _positive(inputs, "discount_rate", maximum=1)
    growth = amount(inputs, "terminal_growth", minimum=0, maximum=1)
    roic = _positive(inputs, "terminal_roic", maximum=1)
    tax = amount(inputs, "tax_rate", minimum=0, maximum=1)
    if growth >= rate or growth > roic:
        raise ValueError("terminal growth must be below the discount rate and at most terminal ROIC")
    named(inputs, "rationale")

    years = inputs["years"]
    if len(years) != 5:
        raise ValueError("each DCF scenario requires five forecast years")
    forecasts = []
    for period, year in enumerate(years, 1):
        revenue = _positive(year, "revenue")
        margin = amount(year, "operating_margin", maximum=1)
        ebit = revenue * margin
        cash_flow = _operating_cash_flow(
            ebit, tax, amount(year, "depreciation", minimum=0),
            amount(year, "capex", minimum=0), amount(year, "working_capital_change"),
        )
        forecasts.append({
            "year": period, "operating_income": ebit, "fcff": cash_flow,
            "discounted_fcff": cash_flow / (1 + rate) ** period,
        })

    terminal_margin = amount(inputs, "terminal_operating_margin", minimum=0, maximum=1)
    reinvestment = growth / roic
    terminal_ebit = years[-1]["revenue"] * (1 + growth) * terminal_margin
    terminal_fcff = terminal_ebit * (1 - tax) * (1 - reinvestment)
    terminal_value = terminal_fcff / (rate - growth)
    discounted_terminal = terminal_value / (1 + rate) ** 5
    enterprise = fsum([discounted_terminal, *(row["discounted_fcff"] for row in forecasts)])
    return {
        **_equity_value(enterprise, bridge), "forecast": forecasts,
        "terminal_fcff": terminal_fcff, "terminal_reinvestment_rate": reinvestment,
        "terminal_value": terminal_value, "discounted_terminal_value": discounted_terminal,
        "terminal_value_share_of_enterprise": discounted_terminal / enterprise if enterprise > 0 else None,
    }


def _earnings_power(inputs, bridge):
    named(inputs, "rationale")
    rate = _positive(inputs, "discount_rate", maximum=1)
    cash_flow = _operating_cash_flow(
        amount(inputs, "normalized_ebit"), amount(inputs, "tax_rate", minimum=0, maximum=1),
        amount(inputs, "depreciation", minimum=0), amount(inputs, "maintenance_capex", minimum=0), 0,
    )
    return {**_equity_value(cash_flow / rate, bridge), "normalized_no_growth_fcff": cash_flow}


def _sensitivity(base, bridge):
    rows = []
    for field in ("discount_rate", "terminal_growth", "terminal_operating_margin"):
        for delta in (-0.01, 0.01):
            alternative = {**base, field: base[field] + delta}
            try:
                value = _scenario(alternative, bridge)["per_share"]
            except ValueError:
                value = None
            rows.append({"assumption": field, "change": delta, "per_share": value})
    return rows


def value_company(model):
    """Return no-growth earnings power, scenario DCFs and the equity bridge."""
    if model["currency"] != "USD":
        raise ValueError("valuation currency must be USD")
    timestamp(named(model, "as_of"))
    bridge = model["bridge"]
    for field in ("cash", "debt", "preferred_equity", "minority_interest"):
        amount(bridge, field, minimum=0)
    _positive(bridge, "diluted_shares")
    named(bridge, "source")
    cases = model["scenarios"]
    if set(cases) != set(SCENARIOS):
        raise ValueError("valuation requires downside, base and upside scenarios")
    dcf = {scenario: _scenario(cases[scenario], bridge) for scenario in SCENARIOS}
    values = [dcf[scenario]["per_share"] for scenario in SCENARIOS]
    if values != sorted(values):
        raise ValueError("scenario values must be ordered from downside to upside")
    return {
        "as_of": model["as_of"], "currency": model["currency"], "bridge": bridge,
        "earnings_power": _earnings_power(model["earnings_power"], bridge),
        "scenarios": dcf, "range_per_share": [values[0], values[-1]],
        "base_sensitivity": _sensitivity(cases["base"], bridge),
    }
